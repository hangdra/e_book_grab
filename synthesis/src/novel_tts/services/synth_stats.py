"""最近真实合成记录：给页面计算滚动实时率（RTF）。

RTF 口径：
- 分子只用**纯合成耗时**（synth_ms），不含 Opus 等落盘编码（encode_ms 与下一批
  合成在写手线程里重叠，算进去会重复计时）；编码耗时单独返回。
- 每个任务的第一块默认单独成批（为了几秒内能试听），它不是稳态吞吐，
  带 ``standalone`` 标记的记录不进入滚动 RTF。
- 模型加载 / 预热是进程级一次性的（引擎会缓存模型，``_WARMED`` 只预热一次），
  不属于逐块合成开销，因此不计入 RTF；耗时在 /api/v1/system/info 单独展示。
"""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

from ..platform import paths

_LOCK = threading.RLock()
_MAX_ITEMS = 50
_DEFAULT_LIMIT = 5
_CHUNK_FILE_RE = re.compile(r"^\d+-\d+\.json$")


def _item_synth_ms(item: dict) -> int:
    """纯合成耗时；旧记录没有 synth_ms 时退回 elapsed_ms。"""
    value = item.get("synth_ms")
    if value is None:
        value = item.get("elapsed_ms")
    return max(0, int(value or 0))


def _item_encode_ms(item: dict) -> int:
    value = item.get("encode_ms")
    if value is None:
        elapsed = int(item.get("elapsed_ms") or 0)
        value = max(0, elapsed - _item_synth_ms(item))
    return max(0, int(value or 0))


def _store_path() -> Path:
    return paths.data_dir() / "synth-recent.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_items() -> list[dict]:
    path = _store_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("items") if isinstance(data, dict) else None
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _write_items(items: list[dict]) -> None:
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps({"version": 1, "items": items}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _backfill_locked(limit: int) -> list[dict]:
    """首次启用统计时，从已有块 manifest 里补最近几条真实合成。"""
    try:
        from . import storage  # noqa: PLC0415

        books = storage.book_dirs()
    except Exception:  # noqa: BLE001
        return []
    candidates: list[tuple[float, Path]] = []
    for book_dir in books:
        try:
            chapter_dirs = storage.chapter_dirs(book_dir)
        except Exception:  # noqa: BLE001
            continue
        for chapter_dir in chapter_dirs:
            try:
                entries = list(chapter_dir.iterdir())
            except OSError:
                continue
            for fp in entries:
                if not fp.is_file() or not _CHUNK_FILE_RE.match(fp.name):
                    continue
                try:
                    candidates.append((fp.stat().st_mtime, fp))
                except OSError:
                    continue
    if not candidates:
        return []
    candidates.sort(key=lambda item: item[0], reverse=True)
    items: list[dict] = []
    for mtime, fp in candidates:
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("cached"):
            continue
        elapsed = int(data.get("elapsed_ms") or data.get("synth_ms") or 0)
        synth = int(data.get("synth_ms") or 0) or elapsed
        encode = int(data.get("encode_ms") or 0)
        if encode <= 0 and elapsed > synth:
            encode = elapsed - synth
        audio = int(data.get("duration_ms") or 0)
        if synth <= 0 or audio <= 0:
            continue
        items.append(
            {
                "ts": datetime.fromtimestamp(mtime, timezone.utc).isoformat(
                    timespec="seconds"
                ),
                "elapsed_ms": elapsed,
                "synth_ms": synth,
                "encode_ms": encode,
                "audio_ms": audio,
                "voice_id": str(data.get("voice_id") or ""),
                "engine": str(data.get("engine") or ""),
                "speed": float(data.get("speed") or 1.0),
                "chars": int(data.get("chars") or 0),
                "standalone": bool(data.get("standalone")),
            }
        )
        if len(items) >= limit:
            break
    items.reverse()
    return items


def record(
    *,
    elapsed_ms: int | None = None,
    synth_ms: int | None = None,
    encode_ms: int | None = None,
    audio_ms: int,
    voice_id: str = "",
    engine: str = "",
    speed: float = 1.0,
    chars: int = 0,
    standalone: bool = False,
) -> dict | None:
    """记一条真实合成（缓存命中、耗时 0 或没有音频时长的不计入）。

    ``synth_ms`` 缺省时兼容旧调用（用 elapsed_ms 代替）；新调用应传纯合成耗时，
    并可用 ``standalone`` 标记“任务首块单独合成”。
    """
    elapsed = int(elapsed_ms or 0)
    synth = int(synth_ms if synth_ms is not None else (elapsed_ms or 0))
    encode = int(
        encode_ms if encode_ms is not None else max(0, elapsed - synth)
    )
    audio = int(audio_ms or 0)
    if synth <= 0 or audio <= 0:
        return None
    elapsed = elapsed or (synth + encode)
    item = {
        "ts": _now_iso(),
        "elapsed_ms": elapsed,
        "synth_ms": synth,
        "encode_ms": max(0, encode),
        "audio_ms": audio,
        "voice_id": str(voice_id or ""),
        "engine": str(engine or ""),
        "speed": float(speed or 1.0),
        "chars": int(chars or 0),
        "standalone": bool(standalone),
    }
    with _LOCK:
        items = _read_items()
        items.append(item)
        if len(items) > _MAX_ITEMS:
            items = items[-_MAX_ITEMS:]
        _write_items(items)
    return item


def recent(limit: int = _DEFAULT_LIMIT, *, backfill: bool = False) -> dict:
    """最近 N 条稳态合成：纯合成耗时总和 ÷ 音频时长总和（RTF）。"""
    try:
        want = max(1, min(_MAX_ITEMS, int(limit)))
    except (TypeError, ValueError):
        want = _DEFAULT_LIMIT
    with _LOCK:
        items = _read_items()
        if backfill and not items:
            items = _backfill_locked(want)
            if items:
                _write_items(items)
        excluded = sum(1 for item in items if item.get("standalone"))
        steady = [item for item in items if not item.get("standalone")]
        items = steady[-want:]
    synth_ms = sum(_item_synth_ms(item) for item in items)
    encode_ms = sum(_item_encode_ms(item) for item in items)
    elapsed_ms = sum(max(0, int(item.get("elapsed_ms") or 0)) for item in items)
    audio_ms = sum(max(0, int(item.get("audio_ms") or 0)) for item in items)
    return {
        "limit": want,
        "samples": len(items),
        "excluded": excluded,
        "synth_ms": synth_ms,
        "encode_ms": encode_ms,
        "elapsed_ms": elapsed_ms,
        "audio_ms": audio_ms,
        "rtf": round(synth_ms / audio_ms, 4) if audio_ms > 0 else None,
        "rtf_with_encode": round((synth_ms + encode_ms) / audio_ms, 4)
        if audio_ms > 0
        else None,
        "items": items,
    }
