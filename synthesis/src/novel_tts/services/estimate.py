"""朗读语料预估：按音色做一次简单合成评估，随后用真实合成数据修正。

预估的三个核心系数：
- 每个字能合成多长音频（秒/字，受音色、语速影响）；
- 合成墙钟耗时 / 音频时长（RTF，受引擎、音色、语速影响）；
- 输出文件的体积 / 音频时长（字节/秒，受生成类型格式/码率影响）。

数据来源按优先级：
1. 每次真实块合成后写入的样本（`record_manifest`）；
2. 历史朗读数据（扫描块 manifest）；
3. 第一次遇到某个音色时执行一次很短的合成评估（`probe_voice`）；
4. 没有任何样本时用内置默认值。

校准结果保存在 `data/reader-estimates.json`，不会修改任何朗读语料文件。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import settings
from ..platform import audio, paths
from . import synth_stats

_STORE_NAME = "reader-estimates.json"
_STORE_VERSION = 1
_LOCK = threading.RLock()
_CACHE: dict[str, Any] | None = None
_PROBE_LOCK = threading.Lock()
_PROBE_INFLIGHT_LOCK = threading.Lock()
_PROBE_INFLIGHT: set[str] = set()
_PROBE_RETRY_SEC = 120.0
_HISTORY_SAMPLE_LIMIT = 300
_CHUNK_FILE_RE = re.compile(r"^\d+-\d+\.json$")

#: 一次评估用的短文本（约 140 字、10 句）：与阅读器一块（默认 10 句）的批量形态一致，
#: 避免单句/小批固定开销把 RTF 高估太多。
PROBE_TEXT = (
    "天色渐渐暗了下来。"
    "山风穿过树林，带着潮湿的气息。"
    "远处传来一声悠长的钟响。"
    "他停下脚步，抬头望了望天边的云。"
    "雨点落在青石板上，发出细碎的声响。"
    "不一会儿，风停了，林间安静下来。"
    "他低声念了一句什么，又继续向前走去。"
    "脚下的泥土被雨水打湿，有些滑。"
    "远处的灯火一盏一盏亮起。"
    "夜色终于彻底落了下来。"
)

#: 没有历史样本时的默认估算（按 qwen3tts 0.6B、24kHz 实测附近取值）。
_DEFAULT_AUDIO_SEC_PER_CHAR = 0.49
_DEFAULT_RTF = {"qwen3tts": 0.085, "qwen3tts_graph": 0.085, "mlx": 0.50, "mock": 0.01}
_DEFAULT_RTF_FALLBACK = 0.085


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _store_path() -> Path:
    return paths.data_dir() / _STORE_NAME


def _empty_store() -> dict[str, Any]:
    return {
        "version": _STORE_VERSION,
        "updated_at": "",
        "voices": {},
        "global": {},
        "formats": {},
        "probe_status": {},
    }


def _load_store() -> dict[str, Any]:
    global _CACHE
    with _LOCK:
        if _CACHE is None:
            data: Any = None
            fp = _store_path()
            if fp.is_file():
                try:
                    data = json.loads(fp.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    data = None
            if not isinstance(data, dict):
                data = _empty_store()
            for key, default in (
                ("voices", {}),
                ("global", {}),
                ("formats", {}),
                ("probe_status", {}),
            ):
                if not isinstance(data.get(key), dict):
                    data[key] = default
            _CACHE = data
        return _CACHE


def _save_store() -> None:
    store = _load_store()
    store["version"] = _STORE_VERSION
    store["updated_at"] = _now_iso()
    fp = _store_path()
    fp.parent.mkdir(parents=True, exist_ok=True)
    tmp = fp.with_name(fp.name + ".tmp")
    tmp.write_text(json.dumps(store, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, fp)


def _speed(value: float | int | str | None) -> float:
    try:
        num = float(value if value is not None else 1.0)
    except (TypeError, ValueError):
        num = 1.0
    return round(min(4.0, max(0.25, num)), 3)


def voice_key(voice_id: str, engine: str | None, speed: float | None = 1.0) -> str:
    return f"{voice_id}|{(engine or '').strip()}|{_speed(speed):.3f}"


def format_key(fmt: str, bitrate: int | float | None = 0) -> str:
    return f"{audio.normalize_format(fmt)}|{int(bitrate or 0)}"


def _global_key(engine: str | None, speed: float | None) -> str:
    return f"{(engine or '').strip()}|{_speed(speed):.3f}"


def _empty_voice_entry(
    voice_id: str, voice_name: str, engine: str, speed: float
) -> dict[str, Any]:
    now = _now_iso()
    return {
        "voice_id": voice_id,
        "voice_name": voice_name or "",
        "engine": engine or "",
        "speed": _speed(speed),
        "samples": 0,
        "chars": 0,
        "sentences": 0,
        "audio_ms": 0,
        "timing_samples": 0,
        "timing_chars": 0,
        "timing_ms": 0,
        "timing_audio_ms": 0,
        "sizes": {},
        "sources": {"history": 0, "probe": 0, "real": 0},
        "source": "",
        "probe": None,
        "history_scanned_at": "",
        "history_samples": 0,
        "created_at": now,
        "updated_at": now,
    }


def _empty_global_entry() -> dict[str, Any]:
    return {
        "samples": 0,
        "chars": 0,
        "audio_ms": 0,
        "timing_samples": 0,
        "timing_chars": 0,
        "timing_ms": 0,
        "timing_audio_ms": 0,
        "updated_at": _now_iso(),
    }


def _add_size(bucket: dict[str, Any], fmtkey: str, audio_ms: int, bytes_: int) -> None:
    item = bucket.setdefault(fmtkey, {"samples": 0, "audio_ms": 0, "bytes": 0})
    item["samples"] = int(item.get("samples") or 0) + 1
    item["audio_ms"] = int(item.get("audio_ms") or 0) + max(0, int(audio_ms))
    item["bytes"] = int(item.get("bytes") or 0) + max(0, int(bytes_))


def _add_voice_stats(
    entry: dict[str, Any],
    *,
    chars: int,
    sentences: int,
    audio_ms: int,
    elapsed_ms: int,
    sizes: dict[str, int] | None = None,
    source: str = "",
) -> None:
    entry["samples"] = int(entry.get("samples") or 0) + 1
    entry["chars"] = int(entry.get("chars") or 0) + max(0, int(chars))
    entry["sentences"] = int(entry.get("sentences") or 0) + max(0, int(sentences))
    entry["audio_ms"] = int(entry.get("audio_ms") or 0) + max(0, int(audio_ms))
    if elapsed_ms and int(elapsed_ms) > 0:
        entry["timing_samples"] = int(entry.get("timing_samples") or 0) + 1
        entry["timing_chars"] = int(entry.get("timing_chars") or 0) + max(0, int(chars))
        entry["timing_ms"] = int(entry.get("timing_ms") or 0) + int(elapsed_ms)
        entry["timing_audio_ms"] = int(entry.get("timing_audio_ms") or 0) + max(0, int(audio_ms))
    for fmtkey, bytes_ in (sizes or {}).items():
        if int(bytes_ or 0) > 0:
            _add_size(entry.setdefault("sizes", {}), fmtkey, audio_ms, int(bytes_))
    if source:
        sources = entry.setdefault("sources", {})
        sources[source] = int(sources.get(source) or 0) + 1
        entry["source"] = source
    entry["updated_at"] = _now_iso()


def _add_global_stats(
    store: dict[str, Any],
    engine: str | None,
    speed: float,
    *,
    chars: int,
    audio_ms: int,
    elapsed_ms: int,
) -> None:
    key = _global_key(engine, speed)
    item = store.setdefault("global", {}).get(key)
    if not isinstance(item, dict):
        item = _empty_global_entry()
        store["global"][key] = item
    item["samples"] = int(item.get("samples") or 0) + 1
    item["chars"] = int(item.get("chars") or 0) + max(0, int(chars))
    item["audio_ms"] = int(item.get("audio_ms") or 0) + max(0, int(audio_ms))
    if elapsed_ms and int(elapsed_ms) > 0:
        item["timing_samples"] = int(item.get("timing_samples") or 0) + 1
        item["timing_chars"] = int(item.get("timing_chars") or 0) + max(0, int(chars))
        item["timing_ms"] = int(item.get("timing_ms") or 0) + int(elapsed_ms)
        item["timing_audio_ms"] = int(item.get("timing_audio_ms") or 0) + max(0, int(audio_ms))
    item["updated_at"] = _now_iso()


def _add_format_globals(
    store: dict[str, Any], sizes: dict[str, int] | None, audio_ms: int
) -> None:
    for fmtkey, bytes_ in (sizes or {}).items():
        if int(bytes_ or 0) <= 0:
            continue
        _add_size(store.setdefault("formats", {}), fmtkey, audio_ms, int(bytes_))


def _record_locked(
    store: dict[str, Any],
    *,
    voice_id: str,
    voice_name: str,
    engine: str,
    speed: float,
    chars: int,
    sentences: int,
    audio_ms: int,
    elapsed_ms: int,
    sizes: dict[str, int] | None = None,
    source: str = "real",
) -> dict[str, Any]:
    key = voice_key(voice_id, engine, speed)
    entry = store.setdefault("voices", {}).get(key)
    if not isinstance(entry, dict):
        entry = _empty_voice_entry(voice_id, voice_name, engine, speed)
        store["voices"][key] = entry
    elif voice_name:
        entry["voice_name"] = voice_name
    _add_voice_stats(
        entry,
        chars=chars,
        sentences=sentences,
        audio_ms=audio_ms,
        elapsed_ms=elapsed_ms,
        sizes=sizes,
        source=source,
    )
    _add_global_stats(
        store, engine, speed, chars=chars, audio_ms=audio_ms, elapsed_ms=elapsed_ms
    )
    _add_format_globals(store, sizes, audio_ms)
    return entry


def _find_entry(
    store: dict[str, Any], voice_id: str, engine: str | None, speed: float
) -> dict[str, Any] | None:
    voices = store.get("voices") or {}
    entry = voices.get(voice_key(voice_id, engine, speed))
    if isinstance(entry, dict):
        return entry
    # 老数据 manifest 没写 engine：允许退回 engine 为空的同版本记录。
    if engine:
        entry = voices.get(voice_key(voice_id, "", speed))
        if isinstance(entry, dict):
            return entry
    return None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _chars_from_segments(manifest: dict[str, Any]) -> int:
    total = 0
    for seg in manifest.get("segments") or []:
        if isinstance(seg, dict):
            total += len(str(seg.get("text") or ""))
    return total


def _sentences_from_manifest(manifest: dict[str, Any]) -> int:
    try:
        count = int(manifest.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    if count > 0:
        return count
    segments = manifest.get("segments") or []
    if segments:
        return len(segments)
    try:
        return int(manifest.get("count") or 0)
    except (TypeError, ValueError):
        return 0


def _manifest_format(manifest: dict[str, Any]) -> tuple[str, int, str] | None:
    raw = manifest.get("format")
    if not raw:
        ext = str(manifest.get("ext") or "").lower().lstrip(".")
        raw = audio.EXT_FORMAT.get(ext)
    if not raw:
        return None
    try:
        fmt = audio.normalize_format(raw)
    except ValueError:
        return None
    bitrate = int(manifest.get("bitrate") or audio.DEFAULT_BITRATE.get(fmt, 0) or 0)
    return fmt, bitrate, format_key(fmt, bitrate)


def _history_samples(
    voice_id: str, engine: str | None, speed: float
) -> list[dict[str, Any]]:
    """扫描已登记书的历史块 manifest，挑出同音色/引擎/语速的样本。

    只读取 manifest 小 JSON，不读取音频文件；每个音色最多取前 300 个样本。
    """
    try:
        from . import storage  # noqa: PLC0415

        directories = storage.book_dirs()
    except Exception:  # noqa: BLE001
        return []
    want_engine = (engine or "").strip()
    want_speed = _speed(speed)
    samples: list[dict[str, Any]] = []
    for directory in directories:
        if len(samples) >= _HISTORY_SAMPLE_LIMIT:
            break
        candidates: list[Path] = []
        found_voice = False
        voices_doc = _read_json(directory / "voices.json")
        voices = _dict(voices_doc.get("voices")) if voices_doc else {}
        if voices:
            for variant, meta in voices.items():
                if not isinstance(meta, dict):
                    continue
                if str(meta.get("voice_id") or "") != voice_id:
                    continue
                found_voice = True
                if abs(_speed(meta.get("speed") or 1.0) - want_speed) > 0.02:
                    continue
                m_engine = str(meta.get("engine") or "").strip()
                if want_engine and m_engine and m_engine != want_engine:
                    continue
                chapters = directory / "voices" / str(variant) / "chapters"
                if chapters.is_dir():
                    candidates.append(chapters)
        if not found_voice:
            book = _read_json(directory / "book.json") or {}
            if str(book.get("voice_id") or "") != voice_id:
                continue
            if abs(_speed(book.get("speed") or 1.0) - want_speed) > 0.02:
                continue
            b_engine = str(book.get("engine") or "").strip()
            if want_engine and b_engine and b_engine != want_engine:
                continue
            chapters = directory / "chapters"
            if chapters.is_dir():
                candidates.append(chapters)

        for chapters_dir in candidates:
            if len(samples) >= _HISTORY_SAMPLE_LIMIT:
                break
            try:
                files = sorted(chapters_dir.glob("*.json"))
            except OSError:
                continue
            for fp in files:
                if len(samples) >= _HISTORY_SAMPLE_LIMIT:
                    break
                if not _CHUNK_FILE_RE.match(fp.name):
                    continue
                data = _read_json(fp)
                if not data:
                    continue
                m_voice = str(data.get("voice_id") or "")
                if m_voice and m_voice != voice_id:
                    continue
                m_engine = str(data.get("engine") or "").strip()
                if want_engine and m_engine and m_engine != want_engine:
                    continue
                if abs(_speed(data.get("speed") or 1.0) - want_speed) > 0.02:
                    continue
                audio_ms = int(data.get("duration_ms") or 0)
                chars = int(data.get("chars") or 0) or _chars_from_segments(data)
                if audio_ms <= 0 or chars <= 0:
                    continue
                fmt_info = _manifest_format(data)
                bytes_ = int(data.get("bytes") or 0)
                fmtkey = fmt_info[2] if fmt_info else ""
                cached = bool(data.get("cached"))
                elapsed = 0
                if not cached:
                    elapsed = int(data.get("elapsed_ms") or data.get("synth_ms") or 0)
                    if elapsed < 0:
                        elapsed = 0
                samples.append(
                    {
                        "chars": chars,
                        "sentences": _sentences_from_manifest(data),
                        "audio_ms": audio_ms,
                        "elapsed_ms": elapsed,
                        "fmtkey": fmtkey,
                        "bytes": bytes_,
                    }
                )
    return samples


def _apply_history_sample(entry: dict[str, Any], sample: dict[str, Any]) -> None:
    sizes = None
    fmtkey = str(sample.get("fmtkey") or "")
    bytes_ = int(sample.get("bytes") or 0)
    if fmtkey and bytes_ > 0:
        sizes = {fmtkey: bytes_}
    _add_voice_stats(
        entry,
        chars=int(sample.get("chars") or 0),
        sentences=int(sample.get("sentences") or 0),
        audio_ms=int(sample.get("audio_ms") or 0),
        elapsed_ms=int(sample.get("elapsed_ms") or 0),
        sizes=sizes,
        source="history",
    )


def _scan_into_entry(
    store: dict[str, Any],
    voice,
    engine: str,
    speed: float,
) -> dict[str, Any]:
    key = voice_key(voice.voice_id, engine, speed)
    samples = _history_samples(voice.voice_id, engine, speed)
    entry = store.get("voices", {}).get(key)
    if not isinstance(entry, dict):
        entry = _empty_voice_entry(voice.voice_id, voice.name, engine, speed)
        store["voices"][key] = entry
    elif voice.name:
        entry["voice_name"] = voice.name
    if not entry.get("history_scanned_at"):
        for sample in samples:
            _apply_history_sample(entry, sample)
        entry["history_scanned_at"] = _now_iso()
        entry["history_samples"] = len(samples)
        entry["updated_at"] = _now_iso()
        _save_store()
    return entry


def effective_engine_name(voice, engine_name: str | None = None) -> str:
    """按引擎可用性和 NOVEL_TTS_ENGINE 解析真正会用的引擎名。"""
    from . import synth as synth_service  # noqa: PLC0415

    return synth_service.engine_name_for(voice, engine_name)


def _resolve_profile(
    profile_id: str | None = None,
    fmt: str | None = None,
    bitrate: int | None = None,
) -> dict[str, Any]:
    if profile_id or fmt or bitrate is not None:
        return audio.resolve_profile(fmt, bitrate, profile_id)
    return audio.resolve_profile(profile_id=audio.DEFAULT_READER_PROFILE)


def ensure_calibration(
    voice,
    engine_name: str | None = None,
    speed: float = 1.0,
    profile_id: str | None = None,
    *,
    allow_probe: bool = False,
    force_probe: bool = False,
) -> dict[str, Any] | None:
    """确保有可用校准：先查历史，必要时再执行一次简单合成评估。"""
    engine = effective_engine_name(voice, engine_name)
    speed = _speed(speed)
    key = voice_key(voice.voice_id, engine, speed)

    with _LOCK:
        store = _load_store()
        entry = _find_entry(store, voice.voice_id, engine, speed)
        if (
            not force_probe
            and isinstance(entry, dict)
            and int(entry.get("timing_samples") or 0) > 0
        ):
            return entry
        need_scan = entry is None or not entry.get("history_scanned_at")

    if need_scan:
        with _LOCK:
            store = _load_store()
            entry = _find_entry(store, voice.voice_id, engine, speed)
            if entry is None or not entry.get("history_scanned_at"):
                _scan_into_entry(store, voice, engine, speed)

    with _LOCK:
        store = _load_store()
        entry = _find_entry(store, voice.voice_id, engine, speed)
        if (
            not force_probe
            and isinstance(entry, dict)
            and int(entry.get("timing_samples") or 0) > 0
        ):
            return entry

    if allow_probe and (force_probe or not entry or int(entry.get("timing_samples") or 0) <= 0):
        return probe_voice(
            voice,
            engine_name=engine_name,
            speed=speed,
            profile_id=profile_id,
            force=force_probe,
            actual_engine=engine,
        )
    return entry


def _do_probe(
    voice, engine: str, speed: float, profile_id: str | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    from . import synth as synth_service  # noqa: PLC0415

    profile = _resolve_profile(profile_id)
    result = synth_service.synthesize(
        PROBE_TEXT,
        voice,
        speed=speed,
        engine_name=engine,
        sample_rate=settings.sample_rate,
        use_cache=False,
    )
    actual_engine = str(result.engine or engine)
    audio_ms = (
        int(round(len(result.audio) / result.sample_rate * 1000))
        if result.sample_rate
        else 0
    )
    if audio_ms <= 0:
        raise RuntimeError("评估合成没有返回音频")
    chars = sum(len(seg.text) for seg in result.segments) or len(PROBE_TEXT)
    sentences = len(result.segments) or 1
    synth_ms = max(0, int(result.elapsed_ms or 0))
    target_key = format_key(profile["format"], profile.get("bitrate") or 0)
    sizes: dict[str, int] = {}
    target_encode_ms = 0
    for item in audio.reader_profiles():
        try:
            t0 = time.perf_counter()
            blob, _media = audio.encode_bytes(
                result.audio,
                result.sample_rate,
                item["format"],
                int(item.get("bitrate") or 0),
            )
            took_ms = int(round((time.perf_counter() - t0) * 1000))
        except Exception:  # noqa: BLE001  某个编码器不可用不影响其它类型
            continue
        if not blob:
            continue
        fk = format_key(item["format"], item.get("bitrate") or 0)
        sizes[fk] = len(blob)
        if fk == target_key:
            target_encode_ms = took_ms
    elapsed_ms = synth_ms + target_encode_ms
    info = {
        "measured_at": _now_iso(),
        "text": PROBE_TEXT,
        "chars": chars,
        "sentences": sentences,
        "audio_ms": audio_ms,
        "synth_ms": synth_ms,
        "encode_ms": target_encode_ms,
        "elapsed_ms": elapsed_ms,
        "profile": profile["id"],
        "sizes": {k: v for k, v in sizes.items()},
    }
    return (
        {
            "engine": actual_engine,
            "chars": chars,
            "sentences": sentences,
            "audio_ms": audio_ms,
            "elapsed_ms": elapsed_ms,
            "sizes": sizes,
        },
        info,
    )


def probe_voice(
    voice,
    engine_name: str | None = None,
    speed: float = 1.0,
    profile_id: str | None = None,
    *,
    force: bool = False,
    actual_engine: str | None = None,
) -> dict[str, Any]:
    """同步执行一次简单合成评估，并把结果写入校准库。"""
    engine = actual_engine or effective_engine_name(voice, engine_name)
    speed = _speed(speed)
    key = voice_key(voice.voice_id, engine, speed)
    with _PROBE_LOCK:
        if not force:
            with _LOCK:
                store = _load_store()
                entry = _find_entry(store, voice.voice_id, engine, speed)
                if isinstance(entry, dict) and int(entry.get("timing_samples") or 0) > 0:
                    return entry
        try:
            payload, info = _do_probe(voice, engine, speed, profile_id)
        except Exception as exc:  # noqa: BLE001
            with _LOCK:
                store = _load_store()
                store.setdefault("probe_status", {})[key] = {
                    "attempted_at": _now_iso(),
                    "attempted_at_ts": time.time(),
                    "error": f"{type(exc).__name__}: {exc}"[:300],
                }
                _save_store()
            raise
        engine = str(payload.get("engine") or engine)
        key = voice_key(voice.voice_id, engine, speed)
        with _LOCK:
            store = _load_store()
            entry = _record_locked(
                store,
                voice_id=voice.voice_id,
                voice_name=voice.name,
                engine=engine,
                speed=speed,
                chars=int(payload["chars"]),
                sentences=int(payload["sentences"]),
                audio_ms=int(payload["audio_ms"]),
                elapsed_ms=int(payload["elapsed_ms"]),
                sizes=payload.get("sizes") or {},
                source="probe",
            )
            entry["probe"] = info
            store.setdefault("probe_status", {}).pop(key, None)
            _save_store()
            return entry


def start_probe_async(
    voice,
    engine_name: str | None = None,
    speed: float = 1.0,
    profile_id: str | None = None,
) -> str:
    """后台评估（预估接口用，不阻塞消费者）。返回状态字符串。"""
    engine = effective_engine_name(voice, engine_name)
    speed = _speed(speed)
    key = voice_key(voice.voice_id, engine, speed)
    with _LOCK:
        store = _load_store()
        entry = _find_entry(store, voice.voice_id, engine, speed)
        if isinstance(entry, dict) and int(entry.get("timing_samples") or 0) > 0:
            return "ready"
        status = _dict((store.get("probe_status") or {}).get(key))
        if status and time.time() - float(status.get("attempted_at_ts") or 0) < _PROBE_RETRY_SEC:
            return "retry_wait"
    try:
        from . import library  # noqa: PLC0415

        if library.generation_busy():
            return "busy"
    except Exception:  # noqa: BLE001
        pass
    with _PROBE_INFLIGHT_LOCK:
        if key in _PROBE_INFLIGHT:
            return "running"
        _PROBE_INFLIGHT.add(key)

    def runner() -> None:
        try:
            probe_voice(
                voice,
                engine_name=engine_name,
                speed=speed,
                profile_id=profile_id,
                force=False,
                actual_engine=engine,
            )
        except Exception:  # noqa: BLE001  后台评估失败保留默认估算，等下次或真实数据修正
            pass
        finally:
            with _PROBE_INFLIGHT_LOCK:
                _PROBE_INFLIGHT.discard(key)

    threading.Thread(
        target=runner, name=f"estimate-probe-{voice.voice_id}", daemon=True
    ).start()
    return "started"


def record_manifest(manifest: dict[str, Any], *, source: str = "real") -> dict[str, Any] | None:
    """把一次真实块合成结果加入校准（耗时、音频时长、文件体积）。"""
    try:
        voice_id = str(manifest.get("voice_id") or "").strip()
        if not voice_id:
            return None
        audio_ms = int(manifest.get("duration_ms") or 0)
        chars = int(manifest.get("chars") or 0) or _chars_from_segments(manifest)
        if audio_ms <= 0 or chars <= 0:
            return None
        engine = str(manifest.get("engine") or "").strip()
        speed = _speed(manifest.get("speed") or 1.0)
        fmt_info = _manifest_format(manifest)
        sizes: dict[str, int] | None = None
        bytes_ = int(manifest.get("bytes") or 0)
        if fmt_info and bytes_ > 0:
            sizes = {fmt_info[2]: bytes_}
        elapsed = 0
        if not bool(manifest.get("cached")):
            elapsed = int(manifest.get("elapsed_ms") or manifest.get("synth_ms") or 0)
            if elapsed < 0:
                elapsed = 0
        synth_ms = int(manifest.get("synth_ms") or 0) or elapsed
        encode_ms = int(manifest.get("encode_ms") or 0)
        if encode_ms <= 0 and elapsed > synth_ms:
            encode_ms = elapsed - synth_ms
        sentences = _sentences_from_manifest(manifest)
        with _LOCK:
            store = _load_store()
            entry = _record_locked(
                store,
                voice_id=voice_id,
                voice_name=str(manifest.get("voice_name") or ""),
                engine=engine,
                speed=speed,
                chars=chars,
                sentences=sentences,
                audio_ms=audio_ms,
                elapsed_ms=elapsed,
                sizes=sizes,
                source=source,
            )
            _save_store()
            if source == "real" and elapsed > 0:
                synth_stats.record(
                    elapsed_ms=elapsed,
                    synth_ms=synth_ms,
                    encode_ms=encode_ms,
                    audio_ms=audio_ms,
                    voice_id=voice_id,
                    engine=engine,
                    speed=speed,
                    chars=chars,
                    standalone=bool(manifest.get("standalone")),
                )
            return entry
    except Exception:  # noqa: BLE001  预估写入失败绝不能影响真实合成
        return None


def _predict_locked(
    store: dict[str, Any],
    entry: dict[str, Any] | None,
    engine: str,
    speed: float,
    profile: dict[str, Any],
    chars: float,
) -> dict[str, Any]:
    chars = max(0.0, float(chars or 0))
    g = _dict((store.get("global") or {}).get(_global_key(engine, speed)))
    audio_source = "model"
    audio_rate = _DEFAULT_AUDIO_SEC_PER_CHAR / max(0.25, _speed(speed))
    if entry and int(entry.get("samples") or 0) > 0 and int(entry.get("chars") or 0) > 0:
        audio_rate = float(entry.get("audio_ms") or 0) / 1000.0 / float(entry.get("chars") or 1)
        audio_source = "voice"
    elif int(g.get("samples") or 0) > 0 and int(g.get("chars") or 0) > 0:
        audio_rate = float(g.get("audio_ms") or 0) / 1000.0 / float(g.get("chars") or 1)
        audio_source = "engine"

    time_source = "model"
    rtf = _DEFAULT_RTF.get(engine, _DEFAULT_RTF_FALLBACK)
    if (
        entry
        and int(entry.get("timing_samples") or 0) > 0
        and int(entry.get("timing_audio_ms") or 0) > 0
    ):
        rtf = float(entry.get("timing_ms") or 0) / float(entry.get("timing_audio_ms") or 1)
        time_source = "voice"
    elif int(g.get("timing_samples") or 0) > 0 and int(g.get("timing_audio_ms") or 0) > 0:
        rtf = float(g.get("timing_ms") or 0) / float(g.get("timing_audio_ms") or 1)
        time_source = "engine"
    audio_ms = chars * audio_rate * 1000.0
    time_ms = audio_ms * rtf

    fmtkey = format_key(profile["format"], profile.get("bitrate") or 0)
    size_source = "model"
    bytes_rate = float(profile.get("bytes_per_hour") or 0) / 3600.0
    if entry:
        size = _dict((entry.get("sizes") or {}).get(fmtkey))
        if int(size.get("samples") or 0) > 0 and int(size.get("audio_ms") or 0) > 0:
            bytes_rate = float(size.get("bytes") or 0) / (float(size.get("audio_ms") or 1) / 1000.0)
            size_source = "voice"
    if size_source == "model":
        fmt = _dict((store.get("formats") or {}).get(fmtkey))
        if int(fmt.get("samples") or 0) > 0 and int(fmt.get("audio_ms") or 0) > 0:
            bytes_rate = float(fmt.get("bytes") or 0) / (float(fmt.get("audio_ms") or 1) / 1000.0)
            size_source = "format"
    bytes_ = audio_ms / 1000.0 * bytes_rate
    return {
        "chars": int(round(chars)),
        "estimated_audio_ms": int(round(audio_ms)),
        "estimated_ms": int(round(time_ms)),
        "estimated_bytes": int(round(bytes_)),
        "audio_sec_per_char": round(audio_rate, 6),
        "rtf": round(rtf, 6),
        "bytes_per_audio_sec": round(bytes_rate, 2),
        "sources": {"audio": audio_source, "time": time_source, "size": size_source},
    }


def predict(
    voice_id: str,
    engine: str | None,
    speed: float,
    profile: dict[str, Any],
    chars: float,
) -> dict[str, Any]:
    engine = (engine or "").strip()
    speed = _speed(speed)
    with _LOCK:
        store = _load_store()
        entry = _find_entry(store, voice_id, engine, speed)
        return _predict_locked(store, entry, engine, speed, profile, chars)


def calibration_state(
    voice_id: str,
    engine: str | None,
    speed: float,
    profile: dict[str, Any],
) -> dict[str, Any]:
    engine = (engine or "").strip()
    speed = _speed(speed)
    with _LOCK:
        store = _load_store()
        entry = _find_entry(store, voice_id, engine, speed)
        unit = _predict_locked(store, entry, engine, speed, profile, 1.0)
        status = _dict((store.get("probe_status") or {}).get(voice_key(voice_id, engine, speed)))
        sources = _dict((entry or {}).get("sources"))
        active = [name for name, count in sources.items() if int(count or 0) > 0]
        source = "model"
        if entry and int(entry.get("samples") or 0) > 0:
            source = "mixed" if len(active) > 1 else (active[0] if active else "history")
        return {
            "calibrated": bool(entry and int(entry.get("samples") or 0) > 0),
            "timing_calibrated": bool(entry and int(entry.get("timing_samples") or 0) > 0),
            "source": source,
            "samples": int((entry or {}).get("samples") or 0),
            "timing_samples": int((entry or {}).get("timing_samples") or 0),
            "history_samples": int((entry or {}).get("history_samples") or 0),
            "history_scanned_at": str((entry or {}).get("history_scanned_at") or ""),
            "updated_at": str((entry or {}).get("updated_at") or ""),
            "probe_error": str(status.get("error") or ""),
            "audio_sec_per_char": unit["audio_sec_per_char"],
            "rtf": unit["rtf"],
            "bytes_per_audio_sec": unit["bytes_per_audio_sec"],
            "sources": unit["sources"],
        }
