"""合成编排：文本前端 → 分句 → 引擎 → 拼接 → 缓存。

两种入口：
- `synthesize(text)`：给一段任意文本，内部清洗/规范化/分句后合成（朗读台、OpenAI 兼容接口用）。
- `synthesize_sentences(sentences)`：给"已经分好句"的列表，逐句保留时间轴
  （阅读器预生成用；页面按句子高亮要的就是这份时间轴）。

两者共用同一套批量逻辑：0.6B 自回归在 Windows 上的瓶颈是 CPU 逐帧发内核，
一次前向算 6 条和算 1 条墙上时间几乎一样，所以按字数排序后分批是最划算的加速。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable

import numpy as np

from ..assets.model import VoiceAsset
from ..config import settings
from ..engines import TTSEngine, get_engine, performance
from ..frontend import clean, markup, normalize, segment
from ..frontend.speech import (
    SpeechPart, SpeechUnit, _has_speakable, _unit_from_parts,
    _prepared_sentences, _unit_from_marked_sentence,
)
from ..platform import audio, paths
from . import markup_config
from . import pauses as pause_service
from . import partials
from . import quality, tts_cache
from .sampling import SamplingParams

logger = logging.getLogger(__name__)

#: 交互式请求（阅读器逐句朗读）计数。后台整书任务在每批开始前让路，
#: 避免“点击一句开始朗读”被后台批 32 的长句合成堵住。
_INTERACTIVE_LOCK = threading.Lock()
_INTERACTIVE_COUNT = 0
_INTERACTIVE_EVENT = threading.Event()


# 以一个汉字的发音时长为单位，标点按停顿折算，连续英文按词估算。
_DURATION_TOKEN = re.compile(r"[A-Za-z]+|[^\s]")


def _duration_score(text: str) -> float:
    score = 0.0
    for match in _DURATION_TOKEN.finditer(text):
        token = match.group()
        if token in "，、,：:；;":
            score += 0.7
        elif token in "。！？!?….":
            score += 1.5
        elif token in "“”‘’「」『』（）()《》—":
            continue
        elif token.isascii() and token.isalpha():
            score += max(1.5, len(token) * 0.45)
        else:
            score += 1
    return score


def _batch_order(texts):
    key = _duration_score if performance.enabled("duration_sort") else len
    return sorted(range(len(texts)), key=lambda i: key(texts[i]))


def interactive_begin() -> None:
    """标记一个交互式合成请求开始（/api/v1/tts 等）。"""
    global _INTERACTIVE_COUNT
    with _INTERACTIVE_LOCK:
        _INTERACTIVE_COUNT += 1
        _INTERACTIVE_EVENT.set()


def interactive_end() -> None:
    """标记一个交互式合成请求结束。"""
    global _INTERACTIVE_COUNT
    with _INTERACTIVE_LOCK:
        _INTERACTIVE_COUNT = max(0, _INTERACTIVE_COUNT - 1)
        if _INTERACTIVE_COUNT == 0:
            _INTERACTIVE_EVENT.clear()


def interactive_pending() -> bool:
    return _INTERACTIVE_EVENT.is_set()


#: 文本前端 / 缓存键规则变化时递增，旧条目会自然失配而不是返回过期音频
CACHE_PIPELINE_VERSION = 5
PART_SPLIT_VERSION = 2
MARKUP_PIPELINE_VERSION = markup.MARKUP_VERSION
MARKUP_PART_PAUSE_MS = 60


@dataclass
class SegmentPartInfo:
    """一个句子内部真正送引擎的片段及其在句子音频里的时间。"""

    text: str
    start_ms: int
    duration_ms: int
    pause_after_ms: int = 0
    kind: str | None = None


@dataclass
class SegmentInfo:
    text: str
    start_ms: int
    duration_ms: int
    pause_after_ms: int
    # 在调用方给定的句子列表里的下标（便于阅读器把时间轴映射回页面句子）
    index: int = -1
    #: 句子内部的引擎片段；manifest 里的 segments[] 按这些片段展开。
    parts: list[SegmentPartInfo] = field(default_factory=list)


@dataclass
class SynthResult:
    audio: np.ndarray
    sample_rate: int
    cache_key: str
    cached: bool
    engine: str
    elapsed_ms: int = 0
    segments: list[SegmentInfo] = field(default_factory=list)
    #: 分阶段耗时（毫秒）。接口会原样放进 `x-tts-timing`，方便定位"慢在哪一段"。
    timing: dict[str, int] = field(default_factory=dict)
    #: 本次合成实际使用的采样参数快照（API 通过 `x-tts-sampling` 返回并记录日志）
    sampling: dict = field(default_factory=dict)
    sentence_md5: str = ""
    #: 内联情绪标记的使用摘要（API 通过 `x-tts-inline-markup` 返回）
    markup: dict = field(default_factory=dict)
    reusable_parts: list[dict] = field(default_factory=list)
    reused_parts: int = 0

    @property
    def duration_sec(self) -> float:
        return round(len(self.audio) / self.sample_rate, 3)


def _engine_for(voice: VoiceAsset, engine_name: str | None):
    """显式 NOVEL_TTS_ENGINE 优先于音色自带的 engine_hint。

    Mac 上把引擎切到 mlx 时，音色资产里的 `engine_hint=qwen3tts` 不应该把它拽回去。
    """
    forced = (os.environ.get("NOVEL_TTS_ENGINE") or "auto").strip().lower()
    if forced not in {"", "auto"}:
        return get_engine(forced)
    return get_engine(engine_name or voice.engine_hint)


def _uses_inline_markup(engine: Any) -> bool:
    """引擎是否启用内联标记（情绪 instruct / 按标记切分）。"""
    return markup_config.enabled(getattr(engine, "name", ""))


def _uses_quote_dialogue(engine: Any) -> bool:
    """引擎是否能识别双引号内是一段连续对白，从而按对白/旁白切分。"""
    return markup_config.quote_aware(getattr(engine, "name", ""))


def engine_name_for(voice: VoiceAsset, engine_name: str | None = None) -> str:
    """返回实际会用的引擎名（考虑 NOVEL_TTS_ENGINE 与不可用回退）。"""
    return _engine_for(voice, engine_name).name


def _prepare(text: str) -> list[str]:
    cleaned = clean.clean_text(text)
    if not cleaned:
        raise ValueError("文本为空")
    normalized = normalize.normalize_for_speech(cleaned)
    return segment.split_sentences(normalized)


def _units_from_marked_sentences(
    sentences: list[str],
    *,
    split_markup: bool = True,
    split_dialogue: bool = False,
) -> list[SpeechUnit]:
    units: list[SpeechUnit] = []
    for raw in sentences:
        unit = _unit_from_marked_sentence(
            raw,
            split_markup=split_markup,
            split_dialogue=split_dialogue,
        )
        if unit is not None:
            units.append(unit)
    return units


def raw_part_texts(
    raw_sentence: str, parts: list[SegmentPartInfo]
) -> list[str]:
    """把引擎片段还原成原句里的连续原文片段，供消费端逐片段高亮。

    片段切分基于归一化后的朗读文本（数字转汉字、引号对白切分等），直接拿
    ``part.text`` 可能在原句里找不到。这里用同一套切分规则重新处理原句，
    得到长度/顺序一一对应的原文片段；实在对不上时退回片段自身的文本。
    """
    raw = str(raw_sentence or "")
    if not parts:
        return []
    if len(parts) == 1:
        return [raw]
    for split_markup in (True, False):
        for split_dialogue in (True, False):
            unit = _unit_from_marked_sentence(
                raw, split_markup=split_markup, split_dialogue=split_dialogue
            )
            if unit is not None and len(unit.parts) == len(parts):
                return [str(part.text or "") for part in unit.parts]
    return [str(part.text or "") for part in parts]


def _units_from_marked_text(
    marked_text: str,
    *,
    split_markup: bool = True,
    split_dialogue: bool = False,
) -> list[SpeechUnit]:
    """保留全文标签作用域，再切成 TTS 片段。"""
    if not split_markup:
        plain = markup.strip_inline_markup(marked_text)
        units: list[SpeechUnit] = []
        for sentence in segment.split_sentences(plain):
            items = (
                markup.split_dialogue_parts(sentence)
                if split_dialogue
                else [markup.MarkupPart(text=sentence, emotion=None)]
            )
            unit = _unit_from_parts(items)
            if unit is not None:
                units.append(unit)
        return units
    units: list[SpeechUnit] = []
    for marked_segment in markup.split_marked_segments(marked_text):
        if split_dialogue and not any(part.emotion for part in marked_segment.parts):
            items = markup.split_dialogue_parts(marked_segment.text)
        else:
            items = marked_segment.parts
        unit = _unit_from_parts(items)
        if unit is not None:
            units.append(unit)
    return units


def _plan_units(
    text: str,
    *,
    auto_markup: bool = True,
    use_markup: bool = True,
    split_dialogue: bool = False,
) -> list[SpeechUnit]:
    cleaned = clean.clean_text(text)
    if not cleaned:
        raise ValueError("文本为空")
    normalized = normalize.normalize_for_speech(cleaned)
    if not use_markup:
        return _units_from_marked_text(
            normalized,
            split_markup=False,
            split_dialogue=split_dialogue,
        )
    marked = normalized
    if auto_markup:
        # annotate_inline_markup 会保留原布局，并只往双引号对白里插入标记。
        marked = markup.annotate_inline_markup(normalized, auto=True).annotated_text
    return _units_from_marked_text(marked, split_dialogue=split_dialogue)


def _voice_with_emotion(voice: VoiceAsset, emotion: str | None) -> VoiceAsset:
    """复制音色并叠加内联情绪指令；不修改磁盘资产，也不改动原对象。"""
    spec = markup.get_emotion(emotion)
    if spec is None:
        return voice
    design = dict(voice.design or {})
    base = str(design.get("instruct") or "").strip()
    instruction = spec.instruction
    if base and instruction.lower() not in base.lower():
        design["instruct"] = f"{base}\n{instruction}"
    else:
        design["instruct"] = instruction
    # 供调试 / Mock 引擎读取；真实引擎明确忽略未知键，位置由 instruct 生效。
    design["emotion"] = spec.id
    return replace(voice, design=design)


def _markup_signature(units: list[SpeechUnit]) -> dict | None:
    """内联标记进入缓存键的摘要；没有任何情绪片段时保持旧缓存键不变。"""
    rows: list[list[list[str | None]]] = []
    used: set[str] = set()
    for unit in units:
        row = [[part.text, part.emotion] for part in unit.parts]
        if any(part.emotion for part in unit.parts):
            rows.append(row)
            used.update(part.emotion for part in unit.parts if part.emotion)
    if not used:
        return None
    canonical = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return {
        "version": MARKUP_PIPELINE_VERSION,
        "digest": digest,
        "emotions": sorted(used),
        "styled_parts": sum(1 for unit in units for part in unit.parts if part.emotion),
    }


def _raise_quality_failure(
    sentence: str,
    voice: VoiceAsset,
    engine: Any,
    speed: float,
    sample_rate: int,
    params: SamplingParams,
    *,
    reports: list[quality.QualityReport],
    seeds: list[int | None],
    first_piece: np.ndarray,
    last_piece: np.ndarray,
    last_report: quality.QualityReport,
) -> None:
    metadata = {
        "voice_id": voice.voice_id,
        "engine": engine.name,
        "sampling": params.canonical(),
        "attempts": [report.to_dict() for report in reports],
        "attempt_seeds": list(seeds),
        "speed": speed,
        "sample_rate": sample_rate,
    }
    # 首次与最后一次原始输出都保留，方便判断是参数问题还是模型/后端问题
    raw_error = ""
    retry_path = None
    try:
        first_path = quality.record_failed_audio(
            first_piece,
            sample_rate,
            sentence,
            reason=",".join((reports[0].issues if reports else [])),
            metadata={**metadata, "attempt": 1},
        )
        retry_path = quality.record_failed_audio(
            last_piece,
            sample_rate,
            sentence,
            reason=",".join(last_report.issues),
            metadata={**metadata, "attempt": len(reports)},
        )
        raw_error = f"；原始音频: {first_path} / {retry_path}"
    except Exception as exc:  # noqa: BLE001
        raw_error = f"；原始音频留存失败: {exc}"
    raise quality.QualityError(
        f"合成质检失败（{','.join(last_report.issues)}）: {sentence[:40]!r}"
        + raw_error,
        last_report,
        text=sentence,
        failed_path=str(retry_path) if retry_path is not None else "",
    )


def _slow_rate(piece: np.ndarray, text: str, sample_rate: int) -> float | None:
    """返回大于慢速阈值的“秒/字”速率；不慢时返回 None。"""
    rate = quality.speech_rate_sec_per_char(piece, sample_rate, text)
    if rate is not None and rate > quality.slow_sec_per_char():
        return rate
    return None


def _retry_text(text: str) -> str:
    # 单字角引号在旧断点中仍可能独立成段。仅重试时去掉装饰引号，保留原文时间轴。
    return re.sub(r"『([\u3400-\u9fff])』", r"\1", text)


def _retry_failed_pieces(
    failures: list[dict[str, Any]],
    engine: TTSEngine,
    *,
    speed: float,
    sample_rate: int,
    params: SamplingParams,
    batch_size: int,
    wait_interactive: bool = False,
    should_stop: Callable[[], bool] | None = None,
    on_qc_failure: Callable[[int], None] | None = None,
    on_attempt: Callable | None = None,
    deferred: list | None = None,
) -> tuple[dict[int, np.ndarray], int, bool]:
    """按批重试质检失败的片段，流式任务可延后报告最终失败。

    每个 ``failure`` 含 index / text / voice / piece / report / mode；
    ``mode`` 为 ``hard``（硬质检失败）或 ``slow``（语速偏慢，音频仍可用）。
    重试不再重复同一组参数，直接从 ``seed+1`` 开始整批换种子。
    返回 (已恢复的 {index: 音频}, 额外尝试次数, 是否被停止)。
    """
    if not failures:
        return {}, 0, False

    def report_qc_failure() -> None:
        if on_qc_failure is None:
            return
        try:
            on_qc_failure(1)
        except Exception:  # noqa: BLE001  回调失败不能中断合成
            logger.debug("synth QC failure callback failed", exc_info=True)

    logger.warning(
        "首轮质检未通过 %d 个片段，按批换种子重试", len(failures)
    )
    active: list[dict[str, Any]] = []
    resolved: dict[int, np.ndarray] = {}
    unrecoverable: list[dict[str, Any]] = []
    for raw in failures:
        mode = str(raw.get("mode") or "hard")
        piece = np.asarray(raw["piece"], dtype=np.float32)
        report = raw["report"]
        rec: dict[str, Any] = {
            "index": int(raw["index"]),
            "text": str(raw["text"]),
            "voice": raw["voice"],
            "mode": mode,
            "first_piece": piece,
            "last_piece": piece,
            "last_report": report,
            "reports": [report],
            "seeds": [raw.get("seed", params.seed)],
            "best_piece": None,
            "best_rate": None,
            "budget": (
                quality.slow_retries()
                if mode == "slow"
                else quality.seed_retries()
            ),
        }
        if mode == "slow":
            rec["best_piece"] = piece
            rec["best_rate"] = raw.get("rate")
        if rec["budget"] <= 0:
            if mode == "slow":
                resolved[rec["index"]] = piece
            else:
                unrecoverable.append(rec)
            continue
        active.append(rec)

    retries = 0
    stopped = False
    max_rounds = max((rec["budget"] for rec in active), default=0)
    for round_no in range(1, max_rounds + 1):
        if not active:
            break
        if should_stop is not None and should_stop():
            stopped = True
            break
        round_params = (
            params
            if params.seed is None
            else replace(params, seed=int(params.seed) + round_no)
        )
        eligible = [rec for rec in active if rec["budget"] >= round_no]
        for start in range(0, len(eligible), batch_size):
            if should_stop is not None and should_stop():
                stopped = True
                break
            if wait_interactive:
                while interactive_pending():
                    time.sleep(0.02)
            chunk = eligible[start : start + batch_size]
            if round_no == 1:
                performance.count(retried=len(chunk))
            jobs = [(_retry_text(rec["text"]), rec["voice"]) for rec in chunk]
            retry_started = time.perf_counter()
            try:
                pieces = engine.synthesize_batch(
                    jobs,
                    speed=speed,
                    sample_rate=sample_rate,
                    sampling=round_params,
                )
            except MemoryError:
                raise
            except Exception:
                pieces = [
                    engine.synthesize(
                        text,
                        voice,
                        speed=speed,
                        sample_rate=sample_rate,
                        sampling=round_params,
                    )
                    for text, voice in jobs
                ]
            if on_attempt:
                elapsed_ms = (time.perf_counter() - retry_started) * 1000
                on_attempt([rec["index"] for rec in chunk], round_params.seed, elapsed_ms)
            for rec, piece in zip(chunk, pieces):
                piece = np.asarray(piece, dtype=np.float32)
                report = quality.check_audio(piece, sample_rate, rec["text"])
                rec["last_piece"] = piece
                rec["last_report"] = report
                rec["reports"].append(report)
                rec["seeds"].append(round_params.seed)
                retries += 1
                if not report.ok:
                    report_qc_failure()
                    continue
                slow_rate = _slow_rate(piece, rec["text"], sample_rate)
                if slow_rate is None:
                    resolved[rec["index"]] = piece
                    continue
                report_qc_failure()
                if rec["best_rate"] is None or slow_rate < rec["best_rate"]:
                    rec["best_piece"] = piece
                    rec["best_rate"] = slow_rate
        if stopped:
            break
        next_active: list[dict[str, Any]] = []
        for rec in active:
            if rec["index"] in resolved:
                continue
            if rec["budget"] <= round_no:
                if rec["mode"] == "slow" or rec["best_piece"] is not None:
                    resolved[rec["index"]] = rec["best_piece"]
                else:
                    unrecoverable.append(rec)
            else:
                next_active.append(rec)
        active = next_active

    if not stopped:
        for rec in active:
            if rec["mode"] == "slow" or rec["best_piece"] is not None:
                resolved[rec["index"]] = rec["best_piece"]
            else:
                unrecoverable.append(rec)
    if unrecoverable and not stopped:
        performance.count(abnormal=len(unrecoverable))
        if deferred is not None:
            if not deferred:
                deferred.append(unrecoverable[0])
            return resolved, retries, stopped
        rec = unrecoverable[0]
        _raise_quality_failure(
            rec["text"],
            rec["voice"],
            engine,
            speed,
            sample_rate,
            params,
            reports=rec["reports"],
            seeds=rec["seeds"],
            first_piece=rec["first_piece"],
            last_piece=rec["last_piece"],
            last_report=rec["last_report"],
        )
    return resolved, retries, stopped


def _synth_pieces(
    sentences: list[str],
    engine: TTSEngine,
    voice: VoiceAsset,
    speed: float,
    sample_rate: int,
    sampling: SamplingParams | None = None,
    stats: dict[str, int] | None = None,
    voices: list[VoiceAsset] | None = None,
    kinds: list[str | None] | None = None,
    progress: Callable[[int, int], None] | None = None,
    background: bool = False,
    on_qc_failure: Callable[[int], None] | None = None,
) -> list[np.ndarray]:
    """按批合成，返回与 sentences 同序的音频片段。

    `stats` 用于回收"引擎里到底花了多久 / 分了几批"，写进 `x-tts-timing`。
    每个片段在返回前都要过输出质检；首轮不通过的片段（含语速偏慢）先攒起来，
    等这一池正常片段全部跑完后按批从 seed+1 开始重试，仍不通过则抛出 QualityError，
    绝不让退化音频进入拼接结果或缓存。
    `progress(done, total)` 在每个引擎批完成后回调一次，供预生成任务显示
    长批次的合成进度（跨块合并后一批可达几百句，一次引擎调用要几十秒）。
    """
    if not sentences:
        return []
    if voices is not None and len(voices) != len(sentences):
        raise ValueError("voices 与 sentences 数量不一致")
    if kinds is not None and len(kinds) != len(sentences):
        raise ValueError("kinds 与 sentences 数量不一致")
    job_voices = voices if voices is not None else [voice] * len(sentences)
    params = SamplingParams.coerce(sampling, base=SamplingParams.defaults())
    batch_size = max(1, settings.batch_size)

    def _report_qc_failure() -> None:
        if on_qc_failure is None:
            return
        try:
            on_qc_failure(1)
        except Exception:  # noqa: BLE001  回调失败不能中断合成
            logger.debug("synth QC failure callback failed", exc_info=True)

    # 不能先按对白/旁白分组：没有对白的书会被其它书的所有
    # 对白片段永久排在后面，进度长时间为 0。
    order = _batch_order(sentences)
    pieces_by_index: dict[int, np.ndarray] = {}
    engine_ms = 0.0
    quality_ms = 0.0
    retries = 0
    calls = 0
    batch_sizes: list[int] = []
    failures: list[dict[str, Any]] = []
    # 先按预计时长排序，再按批大小切：长句自然聚到末尾的小尾批，短句仍能吃满批。
    # 实测跨 200 句的大池子排序 + 批 32，比逐块 10 句快约 2 倍。
    for start in range(0, len(order), batch_size):
        if background:
            # 后台整书任务每批开始前检查交互式请求：先让逐句朗读拿到引擎，
            # 再继续吃满 GPU 的批合成（当前正在跑的批不打断）。
            while interactive_pending():
                time.sleep(0.02)
        slot = order[start : start + batch_size]
        group = [sentences[i] for i in slot]
        group_jobs = [(sentences[i], job_voices[i]) for i in slot]
        t0 = time.perf_counter()
        try:
            group_pieces = engine.synthesize_batch(
                group_jobs,
                speed=speed,
                sample_rate=sample_rate,
                sampling=params,
            )
        except MemoryError:
            # 显存保护主动中止：不要退化成逐句重试（那样只会继续往显存里塞）
            raise
        except Exception:
            group_pieces = [
                engine.synthesize(
                    sentence,
                    job_voice,
                    speed=speed,
                    sample_rate=sample_rate,
                    sampling=params,
                )
                for sentence, job_voice in group_jobs
            ]
        engine_ms += (time.perf_counter() - t0) * 1000
        calls += 1
        batch_sizes.append(len(group))
        for i, piece in zip(slot, group_pieces):
            t_qc = time.perf_counter()
            performance.count(parts=1)
            report = quality.check_audio(piece, sample_rate, sentences[i])
            slow_rate = None
            if report.ok:
                slow_rate = _slow_rate(piece, sentences[i], sample_rate)
            if report.ok and slow_rate is None:
                pieces_by_index[i] = piece
            else:
                _report_qc_failure()
                failures.append(
                    {
                        "index": i,
                        "text": sentences[i],
                        "voice": job_voices[i],
                        "piece": piece,
                        "report": report,
                        "mode": "slow" if report.ok else "hard",
                        "rate": slow_rate,
                    }
                )
            quality_ms += (time.perf_counter() - t_qc) * 1000
        done_units = min(start + len(slot), len(order))
        if progress is not None:
            try:
                progress(done_units, len(order))
            except Exception:  # noqa: BLE001  进度回调失败不能中断合成
                logger.debug("synth progress callback failed", exc_info=True)
    if failures:
        t_retry = time.perf_counter()
        resolved, retry_attempts, _stopped = _retry_failed_pieces(
            failures,
            engine,
            speed=speed,
            sample_rate=sample_rate,
            params=params,
            batch_size=batch_size,
            wait_interactive=background,
            on_qc_failure=on_qc_failure,
        )
        retries += retry_attempts
        quality_ms += (time.perf_counter() - t_retry) * 1000
        for index, piece in resolved.items():
            pieces_by_index[index] = piece
    if stats is not None:
        stats["engine_ms"] = int(round(engine_ms))
        stats["engine_calls"] = calls
        stats["max_batch"] = max(batch_sizes) if batch_sizes else 0
        stats["batches"] = len(batch_sizes)
        stats["quality_ms"] = int(round(quality_ms))
        stats["quality_retries"] = retries
    return [pieces_by_index[i] for i in range(len(sentences))]


def _assemble_unit_parts(
    unit: SpeechUnit,
    part_pieces: list[np.ndarray],
    sample_rate: int,
    sentence_pause_ms: int,
) -> tuple[np.ndarray, list[SegmentPartInfo]]:
    """把一句话的各引擎片段拼成整句音频，并记录每个片段在句内的精确时间。"""
    if len(part_pieces) != len(unit.parts):
        raise ValueError("片段音频数量与 SpeechUnit.parts 不一致")
    chunks: list[np.ndarray] = []
    infos: list[SegmentPartInfo] = []
    cursor_samples = 0
    count = len(unit.parts)
    for part_i, (part, raw_piece) in enumerate(zip(unit.parts, part_pieces)):
        start_ms = int(round(cursor_samples * 1000 / sample_rate))
        piece = np.asarray(raw_piece, dtype=np.float32)
        chunks.append(piece)
        cursor_samples += len(piece)
        if part_i < count - 1:
            gap = audio.silence(MARKUP_PART_PAUSE_MS / 1000.0, sample_rate)
            chunks.append(gap)
            cursor_samples += len(gap)
        end_ms = int(round(cursor_samples * 1000 / sample_rate))
        infos.append(
            SegmentPartInfo(
                text=part.text,
                start_ms=start_ms,
                duration_ms=max(0, end_ms - start_ms),
                pause_after_ms=sentence_pause_ms if part_i == count - 1 else 0,
                kind=part.kind,
            )
        )
    return np.asarray(audio.concat(chunks), dtype=np.float32), infos


def _segments_payload(segments: list[SegmentInfo]) -> list[dict]:
    return [
        {
            "text": s.text,
            "start_ms": s.start_ms,
            "duration_ms": s.duration_ms,
            "pause_after_ms": s.pause_after_ms,
            "index": s.index,
            "parts": [
                {
                    "text": p.text,
                    "start_ms": p.start_ms,
                    "duration_ms": p.duration_ms,
                    "pause_after_ms": p.pause_after_ms,
                    "kind": p.kind,
                }
                for p in s.parts
            ],
        }
        for s in segments
    ]


def _segments_from_payload(raw: list | None) -> list[SegmentInfo]:
    if not raw:
        return []
    out: list[SegmentInfo] = []
    try:
        for item in raw:
            part_infos: list[SegmentPartInfo] = []
            for p in item.get("parts") or []:
                if not isinstance(p, dict):
                    continue
                part_infos.append(
                    SegmentPartInfo(
                        text=str(p.get("text", "")),
                        start_ms=int(p.get("start_ms", 0)),
                        duration_ms=int(p.get("duration_ms", 0)),
                        pause_after_ms=int(p.get("pause_after_ms", 0)),
                        kind=(str(p["kind"]) if p.get("kind") else None),
                    )
                )
            out.append(
                SegmentInfo(
                    text=str(item.get("text", "")),
                    start_ms=int(item["start_ms"]),
                    duration_ms=int(item["duration_ms"]),
                    pause_after_ms=int(item.get("pause_after_ms", 0)),
                    index=int(item.get("index", -1)),
                    parts=part_infos,
                )
            )
    except (KeyError, TypeError, ValueError):
        return []
    return out


def _voice_config_for_engine(
    voice: VoiceAsset,
    engine: TTSEngine,
    speed: float,
    sample_rate: int,
    params: SamplingParams,
    markup_info: dict | None = None,
) -> dict:
    """构造 L2 缓存键里的音色配置（包含所有会影响音频内容的字段）。"""
    config = {
        "voice_id": voice.voice_id,
        "model_name": f"{engine.name}:{engine.version}",
        "language": "Chinese",
        "sampling_params": params,
        "extra": {
            "pipeline_version": CACHE_PIPELINE_VERSION,
            "part_split_version": PART_SPLIT_VERSION,
            "voice_content_hash": voice.content_hash or "",
            "ref_text": voice.ref_text or "",
            "design": voice.design or {},
            "attributes": voice.attributes.to_dict(),
            "engine": engine.name,
            "engine_version": engine.version,
            "inline_markup_enabled": markup_config.enabled(engine.name),
            "quote_dialogue": markup_config.quote_aware(engine.name),
            "speed": round(float(speed), 4),
            "sample_rate": int(sample_rate),
        },
    }
    if markup_info:
        # 指令内容会改变音频，必须进入 L2 缓存键；无标记文本保持旧键。
        config["extra"]["inline_markup"] = markup_info
    return config


def voice_cache_config(
    voice: VoiceAsset,
    *,
    engine_name: str | None = None,
    speed: float = 1.0,
    sample_rate: int = 24000,
    sampling: SamplingParams | dict | None = None,
    text: str | None = None,
    auto_markup: bool = True,
    bake_sentence_pauses: bool = True,
) -> dict:
    """给重新生成 / 管理接口复用：与正常合成使用完全相同的 L2 键构造。"""
    engine = _engine_for(voice, engine_name)
    params = SamplingParams.coerce(sampling, base=SamplingParams.defaults())
    markup_info = None
    if text is not None:
        units = _plan_units(
            text,
            auto_markup=auto_markup,
            use_markup=_uses_inline_markup(engine),
            split_dialogue=_uses_quote_dialogue(engine),
        )
        markup_info = _markup_signature(units)
    config = _voice_config_for_engine(
        voice, engine, speed, sample_rate, params, markup_info=markup_info
    )
    # 句末停顿是否已经烘进音频、具体的符号 → 毫秒表，都会改变音频内容，必须进缓存键。
    config["extra"]["sentence_pauses"] = {
        "baked": bool(bake_sentence_pauses),
        "pauses": pause_service.current(),
    }
    return config


def _render(
    units: list[SpeechUnit],
    engine: TTSEngine,
    voice: VoiceAsset,
    speed: float,
    sample_rate: int,
    use_cache: bool,
    timing: dict[str, int] | None = None,
    sampling: SamplingParams | None = None,
    cache_text: str | None = None,
    bake_sentence_pauses: bool = True,
    on_qc_failure: Callable[[int], None] | None = None,
) -> SynthResult:
    started = time.perf_counter()
    params = SamplingParams.coerce(sampling, base=SamplingParams.defaults())
    timing = timing if timing is not None else {}
    sentences = [unit.text for unit in units]
    if not sentences:
        raise ValueError("文本为空")
    cache_text = cache_text if cache_text is not None else "\n".join(sentences)
    markup_info = _markup_signature(units)
    voice_config = _voice_config_for_engine(
        voice, engine, speed, sample_rate, params, markup_info=markup_info
    )
    pause_cfg = pause_service.current()
    voice_config["extra"]["sentence_pauses"] = {
        "baked": bool(bake_sentence_pauses),
        "pauses": pause_cfg,
    }
    store = tts_cache.get_cache()
    key_info = tts_cache.key_for_text(cache_text, voice_config)
    key = key_info["cache_key"]

    t_cache = time.perf_counter()
    if use_cache:
        hit = store.get_by_key(key)
        if hit.hit:
            try:
                data, sr = audio.load_wav(Path(hit.audio_path))
            except Exception as exc:  # noqa: BLE001
                logger.warning("缓存音频读取失败，按未命中处理: %s", exc)
                data = np.zeros(0, dtype=np.float32)
                sr = sample_rate
            segments = _segments_from_payload(hit.segments)
            if data.size and segments:
                timing["cache_ms"] = int(round((time.perf_counter() - t_cache) * 1000))
                timing["total_ms"] = int(round((time.perf_counter() - started) * 1000))
                return SynthResult(
                    audio=data,
                    sample_rate=sr,
                    cache_key=key,
                    cached=True,
                    engine=engine.name,
                    elapsed_ms=timing["total_ms"],
                    segments=segments,
                    timing=timing,
                    sampling=params.canonical(),
                    sentence_md5=key_info["sentence_md5"],
                    markup=markup_info or {},
                )
            # 老条目缺时间轴 / 文件损坏：继续真合成，结果会覆盖该 key
    timing["cache_ms"] = int(round((time.perf_counter() - t_cache) * 1000))

    t_engine = time.perf_counter()
    try:
        part_texts: list[str] = []
        part_kinds: list[str | None] = []
        styled_voices: dict[str | None, VoiceAsset] = {None: voice}
        part_voices: list[VoiceAsset] = []
        for unit in units:
            for part in unit.parts:
                part_texts.append(part.text)
                part_kinds.append(part.kind)
                styled = styled_voices.get(part.emotion)
                if styled is None:
                    styled = _voice_with_emotion(voice, part.emotion)
                    styled_voices[part.emotion] = styled
                part_voices.append(styled)
        pieces = _synth_pieces(
            part_texts,
            engine,
            voice,
            speed,
            sample_rate,
            sampling=params,
            stats=timing,
            voices=part_voices,
            kinds=part_kinds,
            on_qc_failure=on_qc_failure,
        )
    except quality.QualityError as exc:
        try:
            store.record_failure(
                cache_text,
                voice_config,
                ",".join(exc.report.issues),
                metadata={
                    "failed_text": exc.text,
                    "engine": engine.name,
                    "sampling": params.canonical(),
                    "speed": speed,
                    "failed_path": exc.failed_path,
                },
            )
        except Exception:  # noqa: BLE001 失败索引不能掩盖原始 QualityError
            pass
        raise
    timing["engine_ms"] = int(round((time.perf_counter() - t_engine) * 1000))

    t_assemble = time.perf_counter()
    chunks: list[np.ndarray] = []
    infos: list[SegmentInfo] = []
    cursor = 0
    piece_index = 0
    for i, unit in enumerate(units):
        sentence = unit.text
        n_parts = len(unit.parts)
        unit_part_pieces = [
            np.asarray(pieces[piece_index + offset], dtype=np.float32)
            for offset in range(n_parts)
        ]
        piece_index += n_parts
        pause = segment.pause_after_ms(sentence, pause_cfg)
        piece, part_infos = _assemble_unit_parts(
            unit, unit_part_pieces, sample_rate, pause
        )
        dur_ms = int(round(len(piece) / sample_rate * 1000))
        infos.append(
            SegmentInfo(
                text=sentence,
                start_ms=cursor,
                duration_ms=dur_ms,
                pause_after_ms=pause,
                index=i,
                parts=part_infos,
            )
        )
        chunks.append(piece)
        if bake_sentence_pauses:
            chunks.append(audio.silence(pause / 1000.0, sample_rate))
            cursor += dur_ms + pause
        else:
            cursor += dur_ms

    data = audio.normalize_peak(audio.concat(chunks), target_dbfs=-3.0)
    timing["assemble_ms"] = int(round((time.perf_counter() - t_assemble) * 1000))

    t_persist = time.perf_counter()
    if use_cache:
        try:
            store.put(
                cache_text,
                voice_config,
                audio.to_wav_bytes(data, sample_rate),
                metadata={
                    "duration_ms": int(round(len(data) / sample_rate * 1000)),
                    "segments": _segments_payload(infos),
                    "sampling": params.canonical(),
                    "engine": engine.name,
                    **({"inline_markup": markup_info} if markup_info else {}),
                },
            )
        except Exception as exc:  # noqa: BLE001 缓存写失败不能让已经成功的合成变成 500
            logger.warning("写入句子缓存失败（本次音频仍返回）: %s", exc)
    timing["persist_ms"] = int(round((time.perf_counter() - t_persist) * 1000))
    timing["total_ms"] = int(round((time.perf_counter() - started) * 1000))
    return SynthResult(
        audio=data,
        sample_rate=sample_rate,
        cache_key=key,
        cached=False,
        engine=engine.name,
        elapsed_ms=timing["total_ms"],
        segments=infos,
        timing=timing,
        sampling=params.canonical(),
        sentence_md5=key_info["sentence_md5"],
        markup=markup_info or {},
    )


def synthesize(
    text: str,
    voice: VoiceAsset,
    speed: float = 1.0,
    engine_name: str | None = None,
    sample_rate: int = 24000,
    use_cache: bool = True,
    sampling: SamplingParams | dict | None = None,
    auto_markup: bool = True,
    on_qc_failure: Callable[[int], None] | None = None,
) -> SynthResult:
    t_frontend = time.perf_counter()
    engine = _engine_for(voice, engine_name)
    units = _plan_units(
        text,
        auto_markup=auto_markup,
        use_markup=_uses_inline_markup(engine),
        split_dialogue=_uses_quote_dialogue(engine),
    )
    timing = {"frontend_ms": int(round((time.perf_counter() - t_frontend) * 1000))}
    params = SamplingParams.coerce(sampling, base=SamplingParams.defaults())
    return _render(
        units,
        engine,
        voice,
        speed,
        sample_rate,
        use_cache,
        timing,
        sampling=params,
        cache_text=text,
        on_qc_failure=on_qc_failure,
    )


def synthesize_sentences(
    sentences: list[str],
    voice: VoiceAsset,
    speed: float = 1.0,
    engine_name: str | None = None,
    sample_rate: int = 24000,
    use_cache: bool = True,
    sampling: SamplingParams | dict | None = None,
    auto_markup: bool = True,
    bake_sentence_pauses: bool = True,
    on_qc_failure: Callable[[int], None] | None = None,
) -> SynthResult:
    """按调用方给好的句子列表合成，返回 1:1 的时间轴。

    不做分句（只做清洗/规范化），保证 `segments[i]` 对应的就是 `sentences[i]`，
    阅读器据此把音频时间映射回页面上的句子。
    """
    t_frontend = time.perf_counter()
    prepared: list[tuple[int, str]] = []
    for i, raw in enumerate(sentences or []):
        text = (raw or "").strip()
        if not text:
            continue
        cleaned = clean.clean_text(text) or text
        normalized = normalize.normalize_for_speech(cleaned).strip() or cleaned
        prepared.append((i, normalized))
    if not prepared:
        raise ValueError("文本为空")

    engine = _engine_for(voice, engine_name)
    use_markup = _uses_inline_markup(engine)
    quote_dialogue = _uses_quote_dialogue(engine)
    texts = [text for _, text in prepared]
    if auto_markup and use_markup:
        # 传入的是完整句子列表，前后句就是上下文；不重新分句。
        texts, _analyses = markup.annotate_sentences(texts, auto=True)
    units = _units_from_marked_sentences(
        texts,
        split_markup=use_markup,
        split_dialogue=quote_dialogue,
    )
    if not units:
        raise ValueError("文本为空")
    timing = {"frontend_ms": int(round((time.perf_counter() - t_frontend) * 1000))}
    params = SamplingParams.coerce(sampling, base=SamplingParams.defaults())
    cache_text = "\n".join(
        (raw or "").strip() for raw in sentences or [] if (raw or "").strip()
    )
    result = _render(
        units,
        engine,
        voice,
        speed,
        sample_rate,
        use_cache,
        timing,
        sampling=params,
        cache_text=cache_text,
        bake_sentence_pauses=bake_sentence_pauses,
        on_qc_failure=on_qc_failure,
    )
    if len(result.segments) != len(prepared):
        # 缓存里的时间轴条数对不上（旧缓存/文本被前端改写），重算一份
        result = _render(
            units,
            engine,
            voice,
            speed,
            sample_rate,
            False,
            sampling=params,
            cache_text=cache_text,
            bake_sentence_pauses=bake_sentence_pauses,
            on_qc_failure=on_qc_failure,
        )
    for seg, (original_index, _text) in zip(result.segments, prepared):
        seg.index = original_index
    return result


def _annotate_flat_sentences(
    flat: list[str], context_breaks: Iterable[int] | None = None
) -> list[str]:
    """按上下文分段做自动标记；默认整段一个上下文。

    多本书合池合成时，书与书之间不能互相作为上下文（上一句/下一句），
    因此调用方可以传入 flat 中的断点下标，每本书单独跑自动标记。
    """
    if not flat:
        return []
    breaks = {0, len(flat)}
    for raw in context_breaks or []:
        try:
            index = int(raw)
        except (TypeError, ValueError):
            continue
        if 0 < index < len(flat):
            breaks.add(index)
    order = sorted(breaks)
    marked = list(flat)
    for start, end in zip(order, order[1:]):
        if end <= start:
            continue
        segment, _analyses = markup.annotate_sentences(flat[start:end], auto=True)
        marked[start:end] = segment
    return marked


def synthesize_groups(
    groups: list[list[str]],
    voice: VoiceAsset,
    speed: float = 1.0,
    engine_name: str | None = None,
    sample_rate: int = 24000,
    use_cache: bool = True,
    sampling: SamplingParams | dict | None = None,
    auto_markup: bool = True,
    progress: Callable[[int, int], None] | None = None,
    context_breaks: Iterable[int] | None = None,
    on_qc_failure: Callable[[int], None] | None = None,
) -> list[SynthResult]:
    """一次批量合成多个独立句组，返回与 groups 一一对应的结果。

    阅读器预生成按 10 句一块落盘，但逐块合成只能在小池子里排序/分批；这里把
    多块句子合进同一个池子，按长度分桶后再批 32，再按原块切回各自的音频和
    时间轴。块的边界、句子顺序与逐块调用完全一致，只是引擎的批更大、长句
    不再拖慢同批短句。

    `use_cache=True` 时退化为逐块调用 `synthesize_sentences`，保留按块缓存语义。
    `progress(done, total)` 在合成过程中按引擎批回调（单位是该池子里的片段数），
    用于在页面显示"当前批已合成多少句"。
    """
    if not groups:
        return []
    if use_cache:
        cached_results: list[SynthResult] = []
        done_units = 0
        total_units = max(1, sum(len(group) for group in groups))
        for group in groups:
            cached_results.append(
                synthesize_sentences(
                    group,
                    voice,
                    speed=speed,
                    engine_name=engine_name,
                    sample_rate=sample_rate,
                    use_cache=True,
                    sampling=sampling,
                    auto_markup=auto_markup,
                    bake_sentence_pauses=False,
                    on_qc_failure=on_qc_failure,
                )
            )
            done_units += len(group)
            if progress is not None:
                try:
                    progress(min(done_units, total_units), total_units)
                except Exception:  # noqa: BLE001  进度回调失败不能中断合成
                    logger.debug("synth progress callback failed", exc_info=True)
        return cached_results

    started = time.perf_counter()
    prepared_groups = [_prepared_sentences(group) for group in groups]
    flat_meta = [
        (group_index, original_index, text)
        for group_index, prepared in enumerate(prepared_groups)
        for original_index, text in prepared
    ]
    flat = [text for _group_index, _original_index, text in flat_meta]
    if not flat:
        raise ValueError("文本为空")
    engine = _engine_for(voice, engine_name)
    use_markup = _uses_inline_markup(engine)
    quote_dialogue = _uses_quote_dialogue(engine)
    if auto_markup and use_markup:
        # 跨块同一池子分析，让上一块末句也能成为下一块首句的上下文。
        marked_flat = _annotate_flat_sentences(flat, context_breaks)
    else:
        marked_flat = flat

    group_units: list[list[tuple[int, SpeechUnit]]] = [[] for _ in groups]
    flat_units: list[SpeechUnit] = []
    for (group_index, original_index, _text), marked_text in zip(flat_meta, marked_flat):
        unit = _unit_from_marked_sentence(
            marked_text,
            split_markup=use_markup,
            split_dialogue=quote_dialogue,
        )
        if unit is None:
            continue
        group_units[group_index].append((original_index, unit))
        flat_units.append(unit)
    if not flat_units:
        raise ValueError("文本为空")

    params = SamplingParams.coerce(sampling, base=SamplingParams.defaults())
    pause_cfg = pause_service.current()
    frontend_ms = int(round((time.perf_counter() - started) * 1000))

    t_engine = time.perf_counter()
    part_texts: list[str] = []
    part_kinds: list[str | None] = []
    part_voices: list[VoiceAsset] = []
    styled_voices: dict[str | None, VoiceAsset] = {None: voice}
    for unit in flat_units:
        for part in unit.parts:
            part_texts.append(part.text)
            part_kinds.append(part.kind)
            styled = styled_voices.get(part.emotion)
            if styled is None:
                styled = _voice_with_emotion(voice, part.emotion)
                styled_voices[part.emotion] = styled
            part_voices.append(styled)
    pieces = _synth_pieces(
        part_texts,
        engine,
        voice,
        speed,
        sample_rate,
        sampling=params,
        voices=part_voices,
        kinds=part_kinds,
        progress=progress,
        background=True,
        on_qc_failure=on_qc_failure,
    )
    engine_ms = int(round((time.perf_counter() - t_engine) * 1000))

    assembled: list[tuple[np.ndarray, list[SegmentInfo], int]] = []
    piece_index = 0
    for units_in_group in group_units:
        t_assemble = time.perf_counter()
        chunks: list[np.ndarray] = []
        infos: list[SegmentInfo] = []
        cursor_ms = 0
        for orig_i, unit in units_in_group:
            n_parts = len(unit.parts)
            unit_part_pieces = [
                np.asarray(pieces[piece_index + offset], dtype=np.float32)
                for offset in range(n_parts)
            ]
            piece_index += n_parts
            text = unit.text
            pause = segment.pause_after_ms(text, pause_cfg)
            piece, part_infos = _assemble_unit_parts(
                unit, unit_part_pieces, sample_rate, pause
            )
            dur_ms = int(round(len(piece) / sample_rate * 1000))
            infos.append(
                SegmentInfo(
                    text=text,
                    start_ms=cursor_ms,
                    duration_ms=dur_ms,
                    pause_after_ms=pause,
                    index=orig_i,
                    parts=part_infos,
                )
            )
            chunks.append(piece)
            cursor_ms += dur_ms
        data = (
            audio.normalize_peak(audio.concat(chunks), target_dbfs=-3.0)
            if chunks
            else np.zeros(0, dtype=np.float32)
        )
        assemble_ms = int(round((time.perf_counter() - t_assemble) * 1000))
        assembled.append((data, infos, assemble_ms))

    # 引擎一次前向覆盖多个块，块时长未知；按最终音频时长占比分摊引擎耗时，
    # 保证各 manifest 的 synth_ms 总和与真实耗时一致（预估校准不被扭曲）。
    total_audio_ms = sum(int(round(len(data) / sample_rate * 1000)) for data, _, _ in assembled) or 1
    total_chars = sum(len(unit.text) for unit in flat_units) or 1
    results: list[SynthResult] = []
    for (data, infos, assemble_ms), units_in_group in zip(assembled, group_units):
        own_ms = int(round(len(data) / sample_rate * 1000))
        own_chars = sum(len(unit.text) for _, unit in units_in_group)
        engine_share = int(round(engine_ms * own_ms / total_audio_ms))
        frontend_share = int(round(frontend_ms * own_chars / total_chars))
        elapsed = frontend_share + engine_share + assemble_ms
        results.append(
            SynthResult(
                audio=data,
                sample_rate=sample_rate,
                cache_key="",
                cached=False,
                engine=engine.name,
                elapsed_ms=elapsed,
                segments=infos,
                timing={
                    "frontend_ms": frontend_share,
                    "engine_ms": engine_share,
                    "assemble_ms": assemble_ms,
                    "total_ms": elapsed,
                },
                sampling=params.canonical(),
                sentence_md5="",
            )
        )
    return results


def synthesize_groups_streaming(
    groups: list[list[str]],
    voice: VoiceAsset,
    *,
    speed: float = 1.0,
    engine_name: str | None = None,
    sample_rate: int = 24000,
    sampling: SamplingParams | dict | None = None,
    auto_markup: bool = True,
    progress: Callable[[int, int], None] | None = None,
    on_group: Callable[[int, SynthResult], None] | None = None,
    on_stats: Callable[[int, int, int, int], None] | None = None,
    on_batches: Callable[[int, int], None] | None = None,
    on_units: Callable[[list[tuple[int, int, int, int]]], None] | None = None,
    on_parts: Callable[[list[tuple[int, int, int, int]]], None] | None = None,
    on_batch_groups: Callable[[list[int]], None] | None = None,
    on_qc_failure: Callable[[int], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    partial_dir: str | Path | None = None,
    partial_dirs: list[str | Path | None] | None = None,
    group_keys: list[tuple[int, int]] | None = None,
    previous_parts: Callable | None = None,
    index_rows: list[dict] | None = None,
    context_breaks: Iterable[int] | None = None,
) -> dict:
    """任务级按预计时长排序的流式合成：块完成一个就回调一个。

    和 `synthesize_groups` 的区别是：排序/切批范围是传进来的整个 `groups`
    （调用方按字符窗口把任务切成若干大窗口），而不是几十句的小句池；并且
    每凑齐一个块就立即 `on_group(g, result)`，不必等窗口全部合成完，已完成的
    块音频可以马上被写盘线程编码落盘，内存只保留“还没凑齐的块”的片段音频。

    `should_stop()` 在每批开始前检查；被停止时返回 `stopped=True`，已经
    回调过的块保留，尚未凑齐的块丢弃。
    """
    if not groups:
        return {"stopped": False, "parts": 0, "groups": 0}
    started = time.perf_counter()
    prepared_groups = [_prepared_sentences(group) for group in groups]
    flat_meta = [
        (group_index, original_index, text)
        for group_index, prepared in enumerate(prepared_groups)
        for original_index, text in prepared
    ]
    flat = [text for _group_index, _original_index, text in flat_meta]
    if not flat:
        raise ValueError("文本为空")
    engine = _engine_for(voice, engine_name)
    use_markup = _uses_inline_markup(engine)
    quote_dialogue = _uses_quote_dialogue(engine)
    effective_auto_markup = bool(auto_markup and use_markup)
    if effective_auto_markup:
        marked_flat = _annotate_flat_sentences(flat, context_breaks)
    else:
        marked_flat = flat

    group_units: list[list[tuple[int, SpeechUnit]]] = [[] for _ in groups]
    flat_units: list[SpeechUnit] = []
    # 旧断点的句内下标必须沿用当时的切分规则。新文件在头中记录规则版本。
    legacy_groups = set()
    if group_keys is not None and len(group_keys) == len(groups) and quote_dialogue:
        for g, lines in enumerate(groups):
            if not any("『" in line or "「" in line for line in lines):
                continue
            folder = partial_dirs[g] if partial_dirs and len(partial_dirs) == len(groups) else partial_dir
            if folder:
                header = partials.read_header(partials.part_path(folder, *group_keys[g]))
                if header and not (header.get("params") or {}).get("embedded_char_v2"):
                    legacy_groups.add(g)
    for (group_index, original_index, _text), marked_text in zip(flat_meta, marked_flat):
        unit = _unit_from_marked_sentence(
            marked_text,
            split_markup=use_markup,
            split_dialogue=quote_dialogue,
            legacy=group_index in legacy_groups,
        )
        if unit is None:
            continue
        group_units[group_index].append((original_index, unit))
        flat_units.append(unit)
    if not flat_units:
        raise ValueError("文本为空")

    params = SamplingParams.coerce(sampling, base=SamplingParams.defaults())
    pause_cfg = pause_service.current()
    frontend_ms = int(round((time.perf_counter() - started) * 1000))
    total_chars = sum(len(unit.text) for unit in flat_units) or 1
    if partial_dirs is not None and len(partial_dirs) == len(groups):
        resolved_partial_dirs: list[Path | None] = [
            Path(item) if item is not None else None for item in partial_dirs
        ]
    else:
        resolved_partial_dirs = [Path(partial_dir) if partial_dir is not None else None] * len(
            groups
        )
    persistent = (
        group_keys is not None
        and len(group_keys) == len(groups)
        and all(item is not None for item in resolved_partial_dirs)
    )
    config_key = ""
    config_sig: dict[str, Any] = {}
    group_hashes: list[str] = []
    if persistent:
        # 中间片段只在同一套语音/采样/自动标注规则下复用；任何一项变化就重来。
        config_sig = {
            "v": 1,
            "engine": engine.name,
            "engine_version": str(getattr(engine, "version", "")),
            "voice_id": voice.voice_id,
            "voice_content_hash": str(voice.content_hash or ""),
            "ref_text": str(voice.ref_text or ""),
            "design": voice.design or {},
            "attributes": voice.attributes.to_dict(),
            "speed": round(float(speed), 4),
            "sample_rate": int(sample_rate),
            "sampling": params.canonical(),
            "auto_markup": effective_auto_markup,
            "inline_markup": bool(use_markup),
            "quote_dialogue": bool(quote_dialogue),
            "markup_version": markup.MARKUP_VERSION,
            "pipeline_version": CACHE_PIPELINE_VERSION,
        }
        config_key = hashlib.sha256(
            json.dumps(
                config_sig, ensure_ascii=False, sort_keys=True, default=str
            ).encode("utf-8")
        ).hexdigest()[:16]
        group_hashes = [
            hashlib.sha1("\n".join(group).encode("utf-8")).hexdigest()[:16]
            for group in groups
        ]

    def _header(g):
        index = {}
        for i in group_part_ids[g]:
            sentence, piece = part_idents[i]
            row = index.setdefault(str(sentence), {"parts": {}})
            if "md5" not in row:
                row["md5"] = hashlib.md5(groups[g][sentence].encode("utf-8")).hexdigest()
            row["parts"][str(piece)] = part_keys[i]
        return dict(config_sig, embedded_char_v2=g not in legacy_groups, sentence_index=index)

    # 把每个块拆成引擎最小合成片段，记录 片段 -> 块 的归属和块内顺序。
    part_keys: list[str] = []
    part_texts: list[str] = []
    part_voices: list[VoiceAsset] = []
    part_groups: list[int] = []
    part_idents: list[tuple[int, int]] = []
    part_units: list[int] = []
    unit_remaining: list[int] = []
    unit_chars: list[int] = []
    part_chars: list[int] = []
    group_part_ids: list[list[int]] = [[] for _ in groups]
    styled_voices: dict[str | None, VoiceAsset] = {None: voice}
    for group_index, units in enumerate(group_units):
        for orig_i, unit in units:
            unit_id = len(unit_remaining)
            unit_remaining.append(len(unit.parts))
            raw_sentence = (
                groups[group_index][orig_i]
                if 0 <= orig_i < len(groups[group_index])
                else unit.text
            )
            unit_chars.append(len(raw_sentence))
            unit_total_chars = len(raw_sentence)
            part_lengths = [max(1, len(part.text)) for part in unit.parts]
            weight_total = sum(part_lengths) or 1
            remaining_chars = unit_total_chars
            for part_i, part in enumerate(unit.parts):
                styled = styled_voices.get(part.emotion)
                if styled is None:
                    styled = _voice_with_emotion(voice, part.emotion)
                    styled_voices[part.emotion] = styled
                part_index = len(part_texts)
                part_texts.append(part.text)
                part_voices.append(styled)
                # Include the actual engine input and resolved style, independent of position.
                signature = [config_key, raw_sentence, part.text, part.kind, part.emotion, part_i]
                part_keys.append(hashlib.sha256(json.dumps(signature, ensure_ascii=False).encode()).hexdigest())
                part_groups.append(group_index)
                part_idents.append((orig_i, part_i))
                part_units.append(unit_id)
                group_part_ids[group_index].append(part_index)
                if part_i == len(unit.parts) - 1:
                    char_share = remaining_chars
                else:
                    char_share = int(
                        round(unit_total_chars * part_lengths[part_i] / weight_total)
                    )
                    char_share = max(0, min(char_share, remaining_chars))
                remaining_chars -= char_share
                part_chars.append(char_share)

    total_parts = len(part_texts)
    # 片段音频不留在内存：每批合成完立刻写进该块自己的中间文件（int16 PCM，
    # 2 字节/采样）。持久化模式下文件落在 variant/partial/，任务停止后保留，
    # 下次只补缺失片段；块最终落盘成功后由写盘线程删除。
    part_meta: list[tuple[int, int] | None] = [None] * total_parts
    part_ready: list[bool] = [False] * total_parts
    # 长度排序会让大量块同时处于未完成状态。持久化块只记路径和偏移，
    # 每次追加或组装时短暂打开，避免整本书占满 Windows 文件描述符。
    chunk_paths: dict[int, Path] = {}
    chunk_files: dict[int, Any] = {}
    group_remaining = [len(ids) for ids in group_part_ids]
    group_engine_ms = [0.0] * len(groups)
    group_chars = [sum(len(unit.text) for _, unit in units) for units in group_units]
    done_sentences = 0
    done_chars = 0
    window_synth_ms = 0.0
    window_audio_ms = 0.0
    # 每个原句（unit）已合成片段累计的音频时长与引擎耗时，用于按书/块
    # 精确上报进度（单位：毫秒；乱序到达的片段在这里归并）。
    unit_audio_ms: dict[int, float] = {}
    unit_engine_ms: dict[int, float] = {}
    cached_unit_events: list[tuple[int, int, int, int]] = []
    cached_part_events: list[tuple[int, int, int, int]] = []

    def _report_units(events: list[tuple[int, int, int, int]]) -> None:
        if on_units is None or not events:
            return
        try:
            on_units(events)
        except Exception:  # noqa: BLE001
            logger.debug("synth unit stats callback failed", exc_info=True)

    def _report_parts(events: list[tuple[int, int, int, int]]) -> None:
        if on_parts is None or not events:
            return
        try:
            on_parts(events)
        except Exception:  # noqa: BLE001
            logger.debug("synth part stats callback failed", exc_info=True)

    def _report_qc_failure(delta: int = 1) -> None:
        if on_qc_failure is None:
            return
        try:
            on_qc_failure(int(delta))
        except Exception:  # noqa: BLE001
            logger.debug("synth QC failure callback failed", exc_info=True)

    reused_counts = [0] * len(groups)

    def _assemble_group(group_index: int, handle) -> SynthResult:
        t_assemble = time.perf_counter()
        units = group_units[group_index]
        chunks: list[np.ndarray] = []
        infos: list[SegmentInfo] = []
        cursor_ms = 0
        cursor_samples = 0
        reusable_parts = []
        for orig_i, unit in units:
            unit_part_pieces: list[np.ndarray] = []
            for _part in unit.parts:
                part_id = group_part_ids[group_index].pop(0)
                meta = part_meta[part_id]
                part_meta[part_id] = None
                if meta is not None and handle is not None:
                    offset, n_samples = meta
                    handle.seek(offset)
                    raw = handle.read(int(n_samples) * 2)
                    piece_audio = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32767.0
                else:
                    piece_audio = np.zeros(0, dtype=np.float32)
                reusable_parts.append(dict(key=part_keys[part_id], start=cursor_samples, count=len(piece_audio)))
                cursor_samples += len(piece_audio)
                if len(unit_part_pieces) + 1 < len(unit.parts):
                    cursor_samples += len(audio.silence(MARKUP_PART_PAUSE_MS / 1000.0, sample_rate))
                unit_part_pieces.append(piece_audio)
            text = unit.text
            pause = segment.pause_after_ms(text, pause_cfg)
            piece, part_infos = _assemble_unit_parts(
                unit, unit_part_pieces, sample_rate, pause
            )
            dur_ms = int(round(len(piece) / sample_rate * 1000))
            infos.append(
                SegmentInfo(
                    text=text,
                    start_ms=cursor_ms,
                    duration_ms=dur_ms,
                    pause_after_ms=pause,
                    index=orig_i,
                    parts=part_infos,
                )
            )
            chunks.append(piece)
            cursor_ms += dur_ms
        data = (
            audio.normalize_peak(audio.concat(chunks), target_dbfs=-3.0)
            if chunks
            else np.zeros(0, dtype=np.float32)
        )
        assemble_ms = int(round((time.perf_counter() - t_assemble) * 1000))
        engine_share = int(round(group_engine_ms[group_index]))
        frontend_share = int(round(frontend_ms * group_chars[group_index] / total_chars))
        elapsed = frontend_share + engine_share + assemble_ms
        result = SynthResult(
            audio=data,
            sample_rate=sample_rate,
            cache_key="",
            cached=False,
            engine=engine.name,
            elapsed_ms=elapsed,
            segments=infos,
            timing={
                "frontend_ms": frontend_share,
                "engine_ms": engine_share,
                "assemble_ms": assemble_ms,
                "total_ms": elapsed,
            },
            sampling=params.canonical(),
            sentence_md5="",
        )
        result.reusable_parts = reusable_parts
        result.reused_parts = reused_counts[group_index]
        return result

    def _emit_group(group_index: int) -> None:
        path = chunk_paths.pop(group_index, None)
        handle = open(path, "rb") if path is not None else chunk_files.pop(group_index, None)
        with handle if handle is not None else nullcontext():
            result = _assemble_group(group_index, handle)
        # 写盘线程收到回调后就可能删除 .part，Windows 要求先关闭文件。
        if on_group is not None:
            on_group(group_index, result)

    def _commit_part(
        part_id: int, piece: np.ndarray, engine_share_ms: float
    ) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int] | None]:
        """把一个已通过质检的片段写入中间文件，并更新句/块进度。"""
        nonlocal done_sentences, done_chars, window_audio_ms
        piece = np.asarray(piece, dtype=np.float32)
        group_index = part_groups[part_id]
        dur_ms = len(piece) / max(1, sample_rate) * 1000
        window_audio_ms += dur_ms
        group_engine_ms[group_index] += engine_share_ms
        if persistent and group_keys is not None:
            path = chunk_paths.get(group_index)
            if path is None:
                chapter, chunk = group_keys[group_index]
                directory = resolved_partial_dirs[group_index]
                if directory is None:
                    raise RuntimeError("缺少块中间文件目录")
                path = partials.part_path(directory, chapter, chunk)
                handle, _ = partials.open_for_resume(
                    path, group_hashes[group_index], config_key, _header(group_index)
                )
                chunk_paths[group_index] = path
            else:
                handle = open(path, "r+b", buffering=0)
        else:
            handle = chunk_files.get(group_index)
            if handle is None:
                handle = tempfile.TemporaryFile(
                    mode="w+b", buffering=0, dir=str(paths.tmp_dir())
                )
                chunk_files[group_index] = handle
        with handle if persistent else nullcontext(handle):
            part_meta[part_id] = partials.append_part(handle, *part_idents[part_id], piece)
        if persistent and index_rows is not None:
            sentence, _ = part_idents[part_id]
            digest = hashlib.md5(groups[group_index][sentence].encode("utf-8")).hexdigest()
            index_rows[group_index].setdefault(path, {})[part_keys[part_id]] = (
                digest, *part_meta[part_id])
        part_ready[part_id] = True
        part_event = (
            group_index,
            part_chars[part_id],
            int(round(dur_ms)),
            int(round(engine_share_ms)),
        )
        unit_id = part_units[part_id]
        unit_audio_ms[unit_id] = unit_audio_ms.get(unit_id, 0.0) + dur_ms
        unit_engine_ms[unit_id] = unit_engine_ms.get(unit_id, 0.0) + engine_share_ms
        unit_remaining[unit_id] -= 1
        unit_event = None
        if unit_remaining[unit_id] <= 0:
            done_sentences += 1
            done_chars += unit_chars[unit_id]
            unit_event = (
                group_index,
                int(unit_chars[unit_id]),
                int(round(unit_audio_ms.pop(unit_id, 0.0))),
                int(round(unit_engine_ms.pop(unit_id, 0.0))),
            )
        group_remaining[group_index] -= 1
        if group_remaining[group_index] <= 0:
            _emit_group(group_index)
        return part_event, unit_event

    # 续跑：校验 hash/配置后复用上一次任务写到中间文件的片段，跳过已合成部分。
    scan_started = time.perf_counter()
    cached_parts = 0
    if persistent and group_keys is not None:
        for group_index, part_ids in enumerate(group_part_ids):
            chapter, chunk = group_keys[group_index]
            directory = resolved_partial_dirs[group_index]
            if directory is None:
                continue
            path = partials.part_path(directory, chapter, chunk)
            if not path.exists():
                continue
            indexed = {} if index_rows is not None else None
            handle, available = partials.open_for_resume(
                path, group_hashes[group_index], config_key, _header(group_index), indexed
            )
            handle.close()
            expected_keys = {part_idents[part_id] for part_id in part_ids}
            if any(key not in expected_keys for key in available):
                # 片段切分规则调整后，旧 .part 里可能残留原句的旧 part_index
                # （例如合并了短旁白片段）；只丢弃切分不兼容的这一块，其余块照常续跑。
                path.unlink(missing_ok=True)
                continue
            chunk_paths[group_index] = path
            if index_rows is not None and indexed:
                index_rows[group_index][path] = indexed
            for part_id in part_ids:
                meta = available.get(part_idents[part_id])
                if meta is None:
                    continue
                part_meta[part_id] = meta
                part_ready[part_id] = True
                cached_parts += 1
                cached_part_events.append((group_index, part_chars[part_id], 0, 0))
                group_remaining[group_index] -= 1
                unit_id = part_units[part_id]
                unit_remaining[unit_id] -= 1
                if unit_remaining[unit_id] <= 0:
                    done_sentences += 1
                    done_chars += unit_chars[unit_id]
                    cached_unit_events.append(
                        (group_index, int(unit_chars[unit_id]), 0, 0)
                    )

    performance.count(reused=cached_parts, scan_sec=time.perf_counter() - scan_started)
    _report_parts(cached_part_events)
    _report_units(cached_unit_events)

    # 空块（没有可合成片段）和复用后已经齐全的块直接产出，避免永远等不到。
    for group_index, remaining in enumerate(group_remaining):
        if remaining == 0:
            _emit_group(group_index)
    if on_stats is not None and cached_parts > 0:
        try:
            on_stats(done_sentences, done_chars, 0, 0)
        except Exception:  # noqa: BLE001
            logger.debug("synth stats callback failed", exc_info=True)

    batch_size = max(1, settings.batch_size)
    # 先过滤断点，再按同一顺序查历史音频。复用后重新凑批，不留空槽。
    missing_ids = [i for i, ready in enumerate(part_ready) if not ready]
    missing_ids = [missing_ids[j] for j in _batch_order([part_texts[i] for i in missing_ids])]
    if previous_parts and persistent:
        for offset in range(0, len(missing_ids), batch_size):
            if should_stop and should_stop():
                return {"stopped": True, "parts": sum(part_ready), "groups": len(groups)}
            candidates = missing_ids[offset:offset + batch_size]
            hits = previous_parts([(i, part_groups[i], part_keys[i]) for i in candidates], sample_rate)
            if not hits:
                continue
            performance.count(reused=len(hits))
            for i, pcm in hits.items():
                reused_counts[part_groups[i]] += 1
                event, unit_event = _commit_part(i, pcm, 0)
                _report_parts([(event[0], event[1], 0, 0)])
                if unit_event:
                    _report_units([unit_event])
        missing_ids = [i for i in missing_ids if not part_ready[i]]

    ledger = partials.RetryLedger(resolved_partial_dirs if persistent else [])

    def retry_key(i):
        g = part_groups[i]
        return (resolved_partial_dirs[g], f"{group_keys[g]}:{group_hashes[g]}:{part_idents[i]}:{part_keys[i]}")

    def remember(indices, seed):
        if persistent:
            ledger.update([retry_key(i) for i in indices], seed)

    previous = {}
    if persistent and ledger:
        for i in missing_ids:
            last = ledger.get(retry_key(i))
            if last is not None:
                previous[i] = last
    order = missing_ids
    # 已失败项排到最后，恢复时从上次实际尝试的种子之后开始。
    if previous:
        order.sort(key=previous.__contains__)
    reused = total_parts - len(order)
    total_batches = (len(order) + batch_size - 1) // batch_size
    stopped = False
    done_parts = reused
    done_batches = 0
    failures: list[dict[str, Any]] = []

    def _report_batches() -> None:
        if on_batches is None:
            return
        try:
            on_batches(done_batches, total_batches)
        except Exception:  # noqa: BLE001
            logger.debug("synth batch callback failed", exc_info=True)

    terminal = []

    def flush_failures(limit=None):
        nonlocal stopped
        pending = failures[:limit]
        seed = max((r["seed"] for r in pending if r["seed"] is not None), default=None)
        retry_params = replace(params, seed=seed)
        failure_by_index = {int(rec["index"]): rec for rec in pending}

        def record_attempt(indices, seed, elapsed_ms):
            nonlocal window_synth_ms
            window_synth_ms += elapsed_ms
            for i in indices:
                failure_by_index[i]["engine_share_ms"] += elapsed_ms / len(indices)
            remember(indices, seed)

        resolved, _retry_attempts, retry_stopped = _retry_failed_pieces(
            pending,
            engine,
            speed=speed,
            sample_rate=sample_rate,
            params=retry_params,
            on_attempt=record_attempt,
            deferred=terminal,
            batch_size=batch_size,
            wait_interactive=True,
            should_stop=should_stop,
            on_qc_failure=_report_qc_failure,
        )
        retry_part_events: list[tuple[int, int, int, int]] = []
        retry_unit_events: list[tuple[int, int, int, int]] = []
        for part_id, piece in resolved.items():
            rec = failure_by_index[part_id]
            part_event, unit_event = _commit_part(
                part_id, piece, float(rec.get("engine_share_ms") or 0.0)
            )
            retry_part_events.append(part_event)
            if unit_event is not None:
                retry_unit_events.append(unit_event)
        remember(resolved, None)
        del failures[:len(pending)]
        performance.pending(len(failures))
        _report_parts(retry_part_events)
        _report_units(retry_unit_events)
        if retry_stopped:
            stopped = True
        if on_stats is not None:
            try:
                on_stats(
                    done_sentences,
                    done_chars,
                    int(round(window_synth_ms)),
                    int(round(window_audio_ms)),
                )
            except Exception:  # noqa: BLE001
                logger.debug("synth stats callback failed", exc_info=True)

    _report_batches()
    start = 0
    while start < len(order):
        if should_stop is not None and should_stop():
            stopped = True
            break
        slot = order[start : start + batch_size]
        if (engine.name == "qwen3tts" and batch_size > 1 and performance.enabled("continuous")
                and performance.enabled("incremental_penalty") and start + 2 * batch_size <= len(order)):
            pair = order[start:start + 2 * batch_size]
            if all(not part_ready[i] and len(part_texts[i]) <= 24
                   and (part_voices[i].design or {}).get("speaker") for i in pair):
                slot = pair
        if on_batch_groups is not None:
            try:
                batch_groups: list[int] = []
                seen_groups: set[int] = set()
                for i in slot:
                    group_index = part_groups[i]
                    if group_index not in seen_groups:
                        seen_groups.add(group_index)
                        batch_groups.append(group_index)
                on_batch_groups(batch_groups)
            except Exception:  # noqa: BLE001
                logger.debug("synth batch groups callback failed", exc_info=True)
        missing = [i for i in slot if not part_ready[i]]
        if missing:
            while interactive_pending():
                time.sleep(0.02)
            group_jobs = [
                (_retry_text(part_texts[i]) if i in previous else part_texts[i], part_voices[i])
                for i in missing
            ]
            batch_params = params
            if params.seed is not None and previous:
                last = max((previous[i] for i in missing if i in previous), default=None)
                if last is not None:
                    batch_params = replace(params, seed=last + 1)
            t0 = time.perf_counter()
            try:
                batch_pieces = engine.synthesize_batch(
                    group_jobs,
                    speed=speed,
                    sample_rate=sample_rate,
                    sampling=batch_params,
                )
            except MemoryError:
                raise
            except Exception:
                batch_pieces = [
                    engine.synthesize(
                        text,
                        part_voice,
                        speed=speed,
                        sample_rate=sample_rate,
                        sampling=batch_params,
                    )
                    for text, part_voice in group_jobs
                ]
            batch_engine_ms = (time.perf_counter() - t0) * 1000
            initial_durations_ms = [
                len(piece) / max(1, sample_rate) * 1000 for piece in batch_pieces
            ]
            total_batch_audio_ms = sum(initial_durations_ms) or 1.0
            window_synth_ms += batch_engine_ms
            batch_unit_events: list[tuple[int, int, int, int]] = []
            batch_part_events: list[tuple[int, int, int, int]] = []
            failed_before = len(failures)
            for i, piece, dur_ms in zip(missing, batch_pieces, initial_durations_ms):
                engine_share_ms = batch_engine_ms * dur_ms / total_batch_audio_ms
                performance.count(parts=1)
                report = quality.check_audio(piece, sample_rate, part_texts[i])
                slow_rate = None
                if report.ok:
                    slow_rate = _slow_rate(piece, part_texts[i], sample_rate)
                if report.ok and slow_rate is None:
                    part_event, unit_event = _commit_part(
                        i, piece, engine_share_ms
                    )
                    batch_part_events.append(part_event)
                    if unit_event is not None:
                        batch_unit_events.append(unit_event)
                else:
                    performance.count(failed_sec=engine_share_ms / 1000)
                    _report_qc_failure()
                    failures.append(
                        {
                            "index": i,
                            "seed": batch_params.seed,
                            "text": part_texts[i],
                            "voice": part_voices[i],
                            "piece": piece,
                            "report": report,
                            "engine_share_ms": engine_share_ms,
                            "mode": "slow" if report.ok else "hard",
                            "rate": slow_rate,
                        }
                    )
            remember([r["index"] for r in failures[failed_before:]], batch_params.seed)
            remember([i for i in missing if i in previous and part_ready[i]], None)
            performance.pending(len(failures))
            _report_parts(batch_part_events)
            _report_units(batch_unit_events)
            if on_stats is not None:
                try:
                    on_stats(
                        done_sentences,
                        done_chars,
                        int(round(window_synth_ms)),
                        int(round(window_audio_ms)),
                    )
                except Exception:  # noqa: BLE001
                    logger.debug("synth stats callback failed", exc_info=True)
        start += len(slot)
        done_parts = reused + start
        done_batches += (len(slot) + batch_size - 1) // batch_size
        _report_batches()
        if progress is not None:
            try:
                progress(done_parts, total_parts)
            except Exception:  # noqa: BLE001
                logger.debug("synth progress callback failed", exc_info=True)
        while len(failures) >= batch_size and not stopped:
            flush_failures(batch_size)
        if failures and not stopped and done_batches % 16 == 0:
            flush_failures()
        if stopped:
            break
    if failures and not stopped:
        flush_failures()
    performance.pending(0)
    for handle in chunk_files.values():
        try:
            handle.close()
        except OSError:
            pass
    chunk_files.clear()
    if terminal and not stopped:
        rec = terminal[0]
        _raise_quality_failure(
            rec["text"], rec["voice"], engine, speed, sample_rate, params,
            reports=rec["reports"], seeds=rec["seeds"], first_piece=rec["first_piece"],
            last_piece=rec["last_piece"], last_report=rec["last_report"],
        )
    return {"stopped": stopped, "parts": done_parts, "groups": len(groups)}
