"""合成编排：文本前端 → 分句 → 引擎 → 拼接 → 缓存。

两种入口：
- `synthesize(text)`：给一段任意文本，内部清洗/规范化/分句后合成（朗读台、OpenAI 兼容接口用）。
- `synthesize_sentences(sentences)`：给"已经分好句"的列表，逐句保留时间轴
  （阅读器预生成用；页面按句子高亮要的就是这份时间轴）。

两者共用同一套批量逻辑：0.6B 自回归在 Windows 上的瓶颈是 CPU 逐帧发内核，
一次前向算 6 条和算 1 条墙上时间几乎一样，所以按字数排序后分批是最划算的加速。
"""

from __future__ import annotations

from ..engines import lifecycle as _gpu_lifecycle

import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable

import numpy as np

from ..assets.model import VoiceAsset
from ..config import settings
from ..engines import TTSEngine, get_engine, performance, refill_windows
from ..frontend import clean, markup, normalize, segment
from ..frontend.speech import (
    SpeechPart, SpeechUnit, _has_speakable, _unit_from_parts,
    _prepared_sentences, _unit_from_marked_sentence,
)
from ..platform import audio, paths
from . import markup_config
from . import pauses as pause_service
from . import partials
from .checkpoint_adapter import manage_pending_encoder
from . import quality, quality_pipeline, tts_cache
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


def _engine_text_limit() -> int:
    return segment.DEFAULT_MAX_SEGMENT_CHARS


def _check_engine_texts(texts) -> None:
    for i, text in enumerate(texts):
        if len(text) > _engine_text_limit():
            raise ValueError(f"拒绝超长引擎输入：第 {i+1} 段 {len(text)} 字，硬上限 {_engine_text_limit()}；原文未删除")


def _input_rejected(groups):
    """Reject stale registered sentences before cleaning, markup or GPU use."""
    return [(g, i, len(str(t or "").strip())) for g, group in enumerate(groups)
            for i, t in enumerate(group) if len(str(t or "").strip()) > _engine_text_limit()]


def _padded_budget(engine_name):
    if not str(engine_name or "").lower().startswith("qwen3tts"):
        return None
    # Fixed-width CUDA Graph pads every non-single batch to the configured width.
    # Shrinking logical slots on characters alone never reduces this allocation.
    raw = os.environ.get("NOVEL_TTS_BATCH_MAX_PADDED_CHARS", "").strip()
    try:
        return max(_engine_text_limit(), int(raw)) if raw and int(raw) > 0 else None
    except ValueError:
        return None


def _safe_slot(order, start, texts, batch_size, engine_name):
    budget = _padded_budget(engine_name)
    slot = []
    longest = 0
    for i in order[start:start + batch_size]:
        length = max(longest, len(texts[i]))
        if slot and budget is not None and (len(slot) + 1) * length > budget:
            break
        slot.append(i)
        longest = length
    return slot


def _safe_slots(order, texts, batch_size, engine_name):
    start = 0
    while start < len(order):
        slot = _safe_slot(order, start, texts, batch_size, engine_name)
        yield slot
        start += len(slot)


def _wait_for_interactive(should_stop=None):
    while interactive_pending():
        if should_stop and should_stop():
            return False
        time.sleep(0.02)
    return not (should_stop and should_stop())


def _memory_failure(exc):
    msg = str(exc).lower()
    return isinstance(exc, MemoryError) or "out of memory" in msg or "显存不足" in msg


def _isolatable_failure(exc):
    # Keep this check free of torch/model imports. The GPU engine raises the
    # structured exception types below; generic RuntimeError is systemic.
    return (not _memory_failure(exc) and
            (isinstance(exc, quality.QualityError)
             or (type(exc).__name__ in {"GraphIncompleteError","OfficialGenerationIncompleteError"}
                 and hasattr(exc,"indices"))))


def _capacity_recovery_required(exc):
    limit=getattr(exc,"limit",None);requested=getattr(exc,"requested_limit",None)
    return bool(getattr(exc,"full_budget_recovery",False) and
                isinstance(limit,int) and isinstance(requested,int) and 0<limit<requested)


def _generation_failure_report(exc):
    if isinstance(exc, quality.QualityError):
        return exc.report
    metrics={"generation_limit":getattr(exc,"limit",None)}
    if _capacity_recovery_required(exc):
        metrics.update(graph_capacity_recovery=True,requested_limit=exc.requested_limit)
    return quality.QualityReport(ok=False, issues=["generation_cap_no_eos"],metrics=metrics)


def _ordinary_retry_exhausted(row):
    return (not row.get("full_budget_recovery_pending") and
            len(row["seeds"])-int(row.get("full_budget_recovery_attempts",0))>row["budget"])


def _tail_rescue_pending(row,engine_name):
    """One extra physical QC rescue, exclusively for the formal Qwen tail."""
    if "sense_failures" in row or engine_name!="qwen3tts" or not _ordinary_retry_exhausted(row):return False
    receipt=row.get("rescue") or {}
    if receipt.get("status")=="failed":return False
    if receipt.get("status")=="hard_pass_pending_commit":return True
    source=row.get("failure_source");issues=set(row.get("issues") or [])
    if source=="true_no_eos":return issues=={"generation_cap_no_eos"}
    return bool(source in {"audio_qc","engine_qc"} and issues and issues <= {
        "empty_audio","duration_too_short","duration_too_long","duration_runaway",
        "repetition_loop","edge_silence_too_long","broadband_noise"})


def _tail_rescue_seed(row,key):
    receipt=row.get("rescue") or {}
    if receipt.get("status")=="hard_pass_pending_commit":return receipt["seed"]
    used={v for v in row["seeds"] if type(v) is int}
    seed=(max(used)+1)%(2**32) if used else int(hashlib.sha256(key.encode()).hexdigest()[:8],16)
    while seed in used:seed=(seed+1)%(2**32)
    return seed


def _generate_isolated(engine, jobs, *, speed, sample_rate, sampling, batch_size, should_stop=None):
    """Bounded isolation of attributable generation/QC failures.

    Returns ordered (relative index, PCM or None, exception or None) records.
    No placeholder PCM is generated. Failed windows are retried as ordinary
    physical batches then bisected (only attributable failures); at most
    one terminal observation per singleton in this attempt. System failures
    propagate immediately rather than starting a storm of single retries.
    """
    results = []
    stopped = False

    def run(lo, hi):
        nonlocal stopped
        if should_stop and should_stop():
            stopped = True
            return
        try:
            pieces = engine.synthesize_batch(jobs[lo:hi],speed=speed,
                                             sample_rate=sample_rate,sampling=sampling)
            if len(pieces) != hi-lo:
                raise RuntimeError("合成引擎返回片段数不匹配")
        except Exception as exc:
            if not _isolatable_failure(exc):
                raise
            partial = getattr(exc, "partial_pcm", None)
            if partial is not None:
                failed = set(exc.indices)
                if set(partial).isdisjoint(failed) and set(partial) | failed == set(range(hi-lo)):
                    # True EOS rows stay in the existing QC/checkpoint path.
                    # Capped rows enter the per-sentence retry ledger only.
                    results.extend((lo+j,partial.get(j),
                                    type(exc)((j,),exc.limit) if j in failed else None)
                                   for j in range(hi-lo))
                    return
            if hi-lo == 1:
                results.append((lo,None,exc))
                return
            if hi-lo > batch_size:
                # A failed continuous window must not repeatedly enter
                # the same larger refill path during isolation.
                for start in range(lo,hi,batch_size):
                    run(start,min(hi,start+batch_size))
                    if stopped:
                        break
            else:
                mid = lo+(hi-lo)//2
                run(lo,mid)
                if not stopped:
                    run(mid,hi)
            return
        results.extend((lo+j,piece,None) for j,piece in enumerate(pieces))

    if jobs:
        run(0,len(jobs))
    return results, stopped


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
    audio: np.ndarray | None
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
    pool_pcm: np.ndarray | None = None
    pool_gain: float | None = None
    pool_recipe: dict | None = None
    pending_checkpoint: Any = None
    # Metadata-only durable results use a real integer count, not fake PCM.
    audio_sample_count: int | None = None
    available_immediately: bool = False

    @property
    def sample_count(self) -> int:
        if self.audio is not None:
            return len(self.audio)
        value=self.audio_sample_count
        if type(value) is not int or value < 0:
            raise ValueError("metadata result requires a nonnegative integer sample count")
        return value

    @property
    def duration_sec(self) -> float:
        return round(self.sample_count / self.sample_rate, 3)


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


class _SlowRate(float):
    """Numeric rate plus the exact threshold used for this QC decision."""
    def __new__(cls,value,threshold):
        result=super().__new__(cls,value);result.threshold=float(threshold);return result


def _slow_rate(piece: np.ndarray, text: str, sample_rate: int) -> float | None:
    rate=quality.speech_rate_sec_per_char(piece,sample_rate,text)
    if rate is not None:
        threshold=quality.slow_sec_per_char()
        if rate>threshold:return _SlowRate(rate,threshold)
    return None


def _slow_assessment(rate,report):
    # Do not invent historical/mocked thresholds: only the actual decision
    # carries its exact threshold. Hard duration limits are existing measured
    # QC metrics, with the allowed time including short/punctuation grace.
    threshold=getattr(rate,"threshold",None)
    if threshold is None:return None
    actual=float(rate);delta=actual-threshold
    result=dict(threshold_sec_per_char=threshold,actual_sec_per_char=actual,
                delta_sec_per_char=delta,delta_percent=delta/threshold*100,
                basis="duration_sec / spoken_units")
    for key in ("duration_sec","spoken_units","sec_per_char","max_sec_per_char","max_allowed_sec","pause_allowance_sec"):
        value=report.metrics.get(key)
        if isinstance(value,(int,float)) and not isinstance(value,bool) and np.isfinite(value):result[key]=value
    return result


def _retry_text(text: str) -> str:
    # 单字角引号在旧断点中仍可能独立成段。仅重试时去掉装饰引号，保留原文时间轴。
    return re.sub(r"『([\u3400-\u9fff])』", r"\1", text)


def _retry_selection_slot(candidates,batch_size,engine_name,default_seed,*,full_only):
    """Choose one compatible next-seed retry batch, not a mixed-seed
    pseudo-full batch. A true configured padded-char cap may close a safe
    slot before batch_size; otherwise fewer rows wait for the natural tail.
    """
    by_seed={}
    for rec in candidates:
        seed=rec.get("seed",default_seed)
        key=None if seed is None else (int(seed)+1)%(2**32)
        by_seed.setdefault(key,[]).append(rec)
    best=[]
    for same in by_seed.values():
        indices=_safe_slot(list(range(len(same))),0,[r["text"] for r in same],batch_size,engine_name)
        slot=[same[i] for i in indices]
        if len(slot)==batch_size or (_padded_budget(engine_name) is not None and len(slot)<len(same)):
            return slot
        if not full_only and len(slot)>len(best):
            best=slot
    return best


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
    resolved_seeds: dict | None = None,
    keep_valid_on_stop: bool = False,
    measure_pipeline: bool = False,
) -> tuple[dict[int, np.ndarray], int, bool]:
    """按批重试质检失败的片段，流式任务可延后报告最终失败。

    每个 ``failure`` 含 index / text / voice / piece / report / mode；
    ``mode`` 为 ``hard``（硬质检失败）或 ``slow``（语速偏慢，音频仍可用）。
    重试不再重复同一组参数，直接从 ``seed+1`` 开始整批换种子。
    返回 (已恢复的 {index: 音频}, 额外尝试次数, 是否被停止)。
    """
    if not failures:
        return {}, 0, False
    if resolved_seeds is None:
        resolved_seeds={}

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
        piece = np.asarray(raw["piece"], dtype=np.float32) if raw["piece"] is not None else None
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
            "seeds": list(raw.get("seed_history") or [raw.get("seed", params.seed)]),
            "base_seed": raw.get("seed", params.seed),
            "engine_error": raw.get("engine_error"),
            "failed_path": raw.get("failed_path", ""),
            "best_piece": None,
            "best_rate": None,
            "best_seed": None,
            "budget": raw.get("budget", (
                quality.slow_retries()
                if mode == "slow"
                else quality.seed_retries()
            )),
        }
        if mode == "slow":
            rec["best_piece"] = piece
            rec["best_rate"] = raw.get("rate")
            rec["best_seed"] = rec["base_seed"]
        if rec["budget"] <= 0:
            if mode == "slow":
                resolved[rec["index"]] = piece
                resolved_seeds[rec["index"]]=rec["base_seed"]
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
        eligible = [rec for rec in active if rec["budget"] >= round_no]
        _check_engine_texts([rec["text"] for rec in eligible])
        # Preserve each actual failed sentence's seed. Group only identical
        # next seeds to retain ordinary batching and independent retry budgets.
        by_seed = {}
        for rec in eligible:
            base = rec["base_seed"]
            seed = (int(base) + round_no) % (2**32) if base is not None else None
            by_seed.setdefault(seed, []).append(rec)
        chunks = [(seed, [same[i] for i in slot])
                  for seed, same in by_seed.items()
                  for slot in _safe_slots(list(range(len(same))), [r["text"] for r in same], batch_size, engine.name)]
        for seed, chunk in chunks:
            round_params = replace(params, seed=seed)
            if should_stop is not None and should_stop():
                stopped = True
                break
            if wait_interactive and not _wait_for_interactive(should_stop):
                stopped = True
                break
            if round_no == 1:
                performance.count(retried=len(chunk))
            jobs = [(_retry_text(rec["text"]), rec["voice"]) for rec in chunk]
            retry_started = time.perf_counter()
            if measure_pipeline:
                performance.set_pipeline_phase("producer","engine_infer")
            if deferred is not None:
                outcomes, isolated_stop = _generate_isolated(engine,jobs,speed=speed,
                    sample_rate=sample_rate,sampling=round_params,batch_size=batch_size,
                    should_stop=should_stop)
                stopped = stopped or isolated_stop
            else:
                # Interactive callers retain their error contract.
                pieces = engine.synthesize_batch(jobs,speed=speed,sample_rate=sample_rate,
                                                sampling=round_params)
                if len(pieces)!=len(chunk):
                    raise RuntimeError("重试引擎返回片段数不匹配")
                outcomes = [(j,piece,None) for j,piece in enumerate(pieces)]
            elapsed_ms = (time.perf_counter() - retry_started) * 1000
            if measure_pipeline:
                performance.record_pipeline("engine_infer",elapsed_ms,items=len(outcomes))
                performance.set_pipeline_phase("producer","quality_delivery")
            delivery_started=time.perf_counter()
            quality_ms=0.
            quality_items=0
            if on_attempt and outcomes:
                on_attempt([chunk[j]["index"] for j,_,_ in outcomes], round_params.seed, elapsed_ms)
            for j, piece, error in outcomes:
                rec = chunk[j]
                if error is not None:
                    report = _generation_failure_report(error)
                    rec["engine_error"] = str(error)
                    rec["failed_path"] = getattr(error,"failed_path","")
                else:
                    piece = np.asarray(piece, dtype=np.float32)
                    t_qc=time.perf_counter()
                    report = quality.check_audio(piece, sample_rate, rec["text"])
                    quality_ms+=(time.perf_counter()-t_qc)*1000
                    quality_items+=1
                    rec["engine_error"] = None
                    if rec["first_piece"] is None:
                        rec["first_piece"] = piece
                rec["last_piece"] = piece
                rec["last_report"] = report
                rec["reports"].append(report)
                rec["seeds"].append(round_params.seed)
                retries += 1
                if not report.ok:
                    report_qc_failure()
                    continue
                t_qc=time.perf_counter()
                slow_rate = _slow_rate(piece, rec["text"], sample_rate)
                quality_ms+=(time.perf_counter()-t_qc)*1000
                if slow_rate is None:
                    resolved[rec["index"]] = piece
                    resolved_seeds[rec["index"]]=round_params.seed
                    continue
                report_qc_failure()
                if rec["best_rate"] is None or slow_rate < rec["best_rate"]:
                    rec["best_piece"] = piece
                    rec["best_rate"] = slow_rate
                    rec["best_seed"] = round_params.seed
            if measure_pipeline:
                if quality_items:
                    performance.record_pipeline("quality_check",quality_ms,items=quality_items)
                performance.record_pipeline("quality_delivery",(time.perf_counter()-delivery_started)*1000,
                                            items=len(outcomes))
        if stopped:
            break
        next_active: list[dict[str, Any]] = []
        for rec in active:
            if rec["index"] in resolved:
                continue
            if rec["budget"] <= round_no:
                if rec["mode"] == "slow" or rec["best_piece"] is not None:
                    resolved[rec["index"]] = rec["best_piece"]
                    resolved_seeds[rec["index"]]=rec["best_seed"]
                else:
                    unrecoverable.append(rec)
            else:
                next_active.append(rec)
        active = next_active

    if stopped and keep_valid_on_stop:
        # Retry of a previously hard-failed row may already have yielded a
        # valid slow candidate. Preserve the best QC-approved result on stop.
        for rec in active:
            if rec["index"] not in resolved and rec["best_piece"] is not None:
                resolved[rec["index"]] = rec["best_piece"]
                resolved_seeds[rec["index"]] = rec["best_seed"]
    if not stopped:
        for rec in active:
            if rec["mode"] == "slow" or rec["best_piece"] is not None:
                resolved[rec["index"]] = rec["best_piece"]
                resolved_seeds[rec["index"]]=rec["best_seed"]
            else:
                unrecoverable.append(rec)
    if unrecoverable and not stopped:
        performance.count(abnormal=len(unrecoverable))
        if deferred is not None:
            deferred.extend(unrecoverable)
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
    _check_engine_texts(sentences)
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
    done_units = 0
    for slot in _safe_slots(order, sentences, batch_size, engine.name):
        if background:
            # 后台整书任务每批开始前检查交互式请求：先让逐句朗读拿到引擎，
            # 再继续吃满 GPU 的批合成（当前正在跑的批不打断）。
            while interactive_pending():
                time.sleep(0.02)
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
        except Exception as exc:
            if _memory_failure(exc):
                raise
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
        done_units += len(slot)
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


@_gpu_lifecycle.scoped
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


@_gpu_lifecycle.scoped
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
    _check_engine_texts([str(raw or "").strip() for raw in sentences])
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


@_gpu_lifecycle.scoped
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
    pronunciation_map: list[dict] | None = None,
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
    for group in groups:
        _check_engine_texts([str(t or "").strip() for t in group])
    prepared_groups = [_prepared_sentences(group) for group in groups]
    if pronunciation_map:
        prepared_groups=[[(i,mapping.get(t,t)) for i,t in group]
                         for group,mapping in zip(prepared_groups,pronunciation_map,strict=True)]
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


def streaming_context_markup(prepared,before,after):
    prefix=[x for _,x in _prepared_sentences([before or ""]) if len(x)<=_engine_text_limit()]
    suffix=[x for _,x in _prepared_sentences([after or ""]) if len(x)<=_engine_text_limit()]
    return _annotate_flat_sentences(prefix+[prepared]+suffix)[len(prefix)]


def streaming_part_hashes(config_key,raw_sentence,part,part_i):
    signature=[config_key,raw_sentence,part.text,part.kind,part.emotion,part_i]
    legacy=hashlib.sha256(json.dumps(signature,ensure_ascii=False).encode()).hexdigest()
    spoken=hashlib.sha256(json.dumps([config_key,part.text,part.kind,part.emotion],
                                     ensure_ascii=False).encode()).hexdigest()
    return legacy,spoken


def streaming_variant_key(legacy_key,slot):
    return legacy_key if slot==0 else hashlib.sha256(f"{legacy_key}:variant:{slot}".encode()).hexdigest()


def streaming_reuse_key(spoken,slot):
    return hashlib.sha256(f"spoken-v1:{spoken}:{slot}".encode()).hexdigest()


def streaming_part_char_shares(raw_sentence,unit):
    total=len(raw_sentence)
    lengths=[max(1,len(part.text)) for part in unit.parts]
    weight=sum(lengths) or 1
    remaining=total
    out=[]
    for part_i,length in enumerate(lengths):
        share=remaining if part_i==len(lengths)-1 else max(0,min(remaining,int(round(total*length/weight))))
        out.append(share)
        remaining-=share
    return out


def streaming_config_signature(voice,engine,speed,sample_rate,params,effective_auto_markup,use_markup,quote_dialogue):
    """Single canonical speech configuration shared by batch and live callers."""
    return {
        "v":1,"engine":engine.name,"engine_version":str(getattr(engine,"version","")),
        "voice_id":voice.voice_id,"voice_content_hash":str(voice.content_hash or ""),
        "ref_text":str(voice.ref_text or ""),"design":voice.design or {},
        "attributes":voice.attributes.to_dict(),"speed":round(float(speed),4),
        "sample_rate":int(sample_rate),"sampling":params.canonical(),
        "auto_markup":effective_auto_markup,"inline_markup":bool(use_markup),
        "quote_dialogue":bool(quote_dialogue),"markup_version":markup.MARKUP_VERSION,
        "pipeline_version":CACHE_PIPELINE_VERSION,
    }


@manage_pending_encoder
@_gpu_lifecycle.scoped
def synthesize_groups_streaming(
    groups: list[list[str]],
    voice: VoiceAsset,
    *,
    pronouncers: list | None = None,
    on_corrected: Callable[[int],None] | None = None,
    on_generated: Callable[[int,int,int],None] | None = None,
    pronunciation_map: list[dict] | None = None,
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
    on_failed_group: Callable[[int, dict], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    partial_dir: str | Path | None = None,
    partial_dirs: list[str | Path | None] | None = None,
    group_keys: list[tuple[int, int]] | None = None,
    previous_parts: Callable | None = None,
    index_rows: list[dict] | None = None,
    context_breaks: Iterable[int] | None = None,
    retry_targets: dict[int, set[tuple[int, int | None]]] | None = None,
    on_retry_resolved: Callable[[int, dict], None] | None = None,
    checkpoint_factory: Callable | None = None,
    variant_locations: list[int] | None = None,
    item_contexts: list[tuple[str,str]] | None = None,
    group_contexts: list[list[tuple[str,str]]] | None = None,
    interactive_priority: bool = False,
    cache_only: bool = False,
    live_mode: bool = False,
    retry_failures=None,
    retry_phase: str = "first_pass",
    pipeline_checks=None,
    pipeline_groups=None,
    sense_retries: int | None = None,
    qc_retries: int | None = None,
    on_sense_failure=None,
    _checkpoint_encoder=None,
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
    if variant_locations is not None and len(variant_locations)!=len(groups):
        raise ValueError("variant location/group mismatch")
    if item_contexts is not None and (len(item_contexts)!=len(groups) or any(len(g)!=1 for g in groups)):
        raise ValueError("live context requires one original sentence per group")
    if group_contexts is not None and (len(group_contexts)!=len(groups)
            or any(len(c)!=len(g) for c,g in zip(group_contexts,groups))):
        raise ValueError("group context requires one real adjacency per sentence")
    started = time.perf_counter()
    # Only the formal whole-book task owns this producer lane. Leave live
    # playback and manual re-synthesis phase/metrics semantics unchanged.
    measure_pipeline = retry_failures is not None and not live_mode and retry_targets is None
    # None means normal unrestricted synthesis; an explicit empty map means
    # no new missing parts should be synthesized.
    def targeted(group, sentence, part):
        if retry_targets is None:
            return True
        selected = retry_targets.get(group, ())
        return (sentence,None) in selected or ((sentence,part) in selected if part is not None else
                                                any(i==sentence for i,_ in selected))

    def selected_rejections():
        return [(g,i,n) for g,i,n in rejected if targeted(g,i,None)]

    rejected = _input_rejected(groups)
    rejected_groups = {g for g, _, _ in rejected}
    # Keep original sentence positions. Do not create a completed manifest for a block
    # containing a rejected sentence: other valid parts remain resumable.
    safe_groups = [[t if len(str(t or "").strip()) <= _engine_text_limit() else "" for t in group] for group in groups]
    prepared_groups = [_prepared_sentences(group) for group in safe_groups]
    if pronunciation_map:
        prepared_groups=[[(i,mapping.get(t,t)) for i,t in group]
                         for group,mapping in zip(prepared_groups,pronunciation_map,strict=True)]
    flat_meta = []
    kept_positions = []
    position = 0
    for g, (original, prepared) in enumerate(zip(groups, prepared_groups)):
        normalized = dict(prepared)
        for i, text in enumerate(original):
            if not str(text or "").strip():
                continue
            if i in normalized:
                value = normalized[i]
                if len(value) > _engine_text_limit():
                    rejected.append((g, i, len(value)))
                    rejected_groups.add(g)
                else:
                    flat_meta.append((g, i, value))
                    kept_positions.append(position)
            position += 1
    if rejected:
        logger.warning("丢弃超长合成输入（不删除原文）：%s", rejected[:20])
    def _rejection_message():
        def location(g):
            if group_keys is not None and g < len(group_keys):
                return f"第 {group_keys[g][0]+1} 章/块 {group_keys[g][1]+1}"
            return f"块 {g+1}"
        details = "，".join(f"{location(g)} 第 {i+1} 句 {n} 字" for g, i, n in rejected[:8])
        return f"已拒绝 {len(rejected)} 个超长句/片段（硬上限 {_engine_text_limit()}），原文未删除；有效片段已保留。{details}"
    def _report_rejected():
        if on_failed_group is not None:
            for g, i, n in selected_rejections():
                on_failed_group(g, dict(sentence_index=i, part_index=None,
                    reason="input_too_long", attempts=0, retry_count=0, raw_text=str(groups[g][i])[:100],
                    message=f"输入超长 {n} 字，硬上限 {_engine_text_limit()}，未送入 GPU"))
    empty_live_groups=set()
    assembly_failed_groups=set()
    def _report_empty_live(candidates):
        # The real text frontend, including markup and normalization, is the
        # authority for speechlessness. A punctuation-only live sentence is
        # not a durable zero-sample recipe and must never reach publication.
        if not live_mode or on_failed_group is None:
            return
        for g in candidates:
            if g in rejected_groups or g in empty_live_groups:
                continue
            empty_live_groups.add(g)
            rejected_groups.add(g)
            on_failed_group(g,dict(sentence_index=0,part_index=None,
                reason="empty_spoken_text",attempts=0,retry_count=0,
                message="文本规范化后没有可发音片段，未合成或保存音频"))

    flat = [text for _, _, text in flat_meta]
    if not flat:
        _report_empty_live(range(len(groups)))
        if empty_live_groups:
            _report_rejected()
            return {"stopped":False,"parts":0,"groups":len(groups),
                    "failed":len(selected_rejections())+len(empty_live_groups)}
        if rejected and on_failed_group is not None:
            _report_rejected()
            return {"stopped": False, "parts": 0, "groups": len(groups), "failed": len(selected_rejections())}
        raise ValueError(_rejection_message() if rejected else "文本为空")
    if context_breaks:
        from bisect import bisect_left
        context_breaks = [bisect_left(kept_positions, int(b)) for b in context_breaks]
    engine = _engine_for(voice, engine_name)
    use_markup = _uses_inline_markup(engine)
    quote_dialogue = _uses_quote_dialogue(engine)
    effective_auto_markup = bool(auto_markup and use_markup)
    if effective_auto_markup and (item_contexts is not None or group_contexts is not None):
        # Preserve each actual adjacent sentence even when cached/coalesced
        # entries are omitted from a live batch. Never invent adjacency.
        marked_flat=[]
        for g,i,prepared in flat_meta:
            before,after=group_contexts[g][i] if group_contexts is not None else item_contexts[g]
            marked_flat.append(streaming_context_markup(prepared,before,after))
    elif effective_auto_markup:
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
        oversized = max((len(p.text) for p in unit.parts), default=0)
        if oversized > _engine_text_limit():
            rejected.append((group_index, original_index, oversized))
            rejected_groups.add(group_index)
            continue
        group_units[group_index].append((original_index, unit))
        flat_units.append(unit)
    _report_empty_live(g for g,units in enumerate(group_units) if not units or not any(u.parts for _,u in units))
    if not flat_units or (live_mode and len(rejected_groups)==len(groups)):
        if empty_live_groups:
            _report_rejected()
            return {"stopped":False,"parts":0,"groups":len(groups),
                    "failed":len(selected_rejections())+len(empty_live_groups)}
        if rejected and on_failed_group is not None:
            _report_rejected()
            return {"stopped": False, "parts": 0, "groups": len(groups), "failed": len(selected_rejections())}
        raise ValueError(_rejection_message() if rejected else "文本为空")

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
    if retry_targets is not None and not persistent:
        raise ValueError("精准重试必须提供持久化断点目录和组键")
    config_key = ""
    config_sig: dict[str, Any] = {}
    group_hashes: list[str] = []
    if persistent:
        # 中间片段只在同一套语音/采样/自动标注规则下复用；任何一项变化就重来。
        config_sig = streaming_config_signature(voice,engine,speed,sample_rate,params,effective_auto_markup,use_markup,quote_dialogue)
        config_key = hashlib.sha256(
            json.dumps(
                config_sig, ensure_ascii=False, sort_keys=True, default=str
            ).encode("utf-8")
        ).hexdigest()[:16]
        group_hashes = [
            hashlib.sha1("\n".join(group).encode("utf-8")).hexdigest()[:16]
            for group in groups
        ]

    if checkpoint_factory is not None and not persistent:
        raise ValueError("共享池断点要求持久化书籍和块位置")
    checkpoints = [
        checkpoint_factory(resolved_partial_dirs[g],*group_keys[g],group_hashes[g],config_key,sample_rate)
        if checkpoint_factory is not None else None for g in range(len(groups))]
    durable = checkpoint_factory is not None
    soft_capable=durable and all(callable(getattr(getattr(c,"pool",None),"advance_slow",None)) for c in checkpoints)
    defer_soft=bool(soft_capable and retry_failures is not None and retry_targets is None and not live_mode)
    # Metadata only, no unbounded waveform retention.
    soft_rows={}
    soft_engine_times={}
    if retry_failures is not None:
        if not hasattr(retry_failures,"soft_engine_times"):retry_failures.soft_engine_times={}
        if not hasattr(retry_failures,"soft_pending_ids"):retry_failures.soft_pending_ids=set()
        if not hasattr(retry_failures,"soft_attempted"):retry_failures.soft_attempted=0
        if not hasattr(retry_failures,"soft_finalized"):retry_failures.soft_finalized=0
        if not hasattr(retry_failures,"soft_source_map"):retry_failures.soft_source_map={}
        if not hasattr(retry_failures,"soft_members"):retry_failures.soft_members={}
        if not hasattr(retry_failures,"soft_finalized_unreported"):retry_failures.soft_finalized_unreported=set()
        soft_engine_times=retry_failures.soft_engine_times
    def soft_time_key(i):
        ck=checkpoints[part_groups[i]]
        return (ck.info["owner"],ck.info["generation"],part_idents[i])
    saved_pending = [
        ck.get_all() if ck is not None and hasattr(ck,"get_all") else None
        for ck in checkpoints]

    def _header(g):
        index = {}
        for i in group_part_ids[g]:
            sentence, piece = part_idents[i]
            row = index.setdefault(str(sentence), {"parts": {}})
            if "md5" not in row:
                row["md5"] = hashlib.md5(groups[g][sentence].encode("utf-8")).hexdigest()
            row["parts"][str(piece)] = part_keys[i]
            if variant_limit:
                row.setdefault("reuse", {})[str(piece)] = reuse_keys[i]
        return dict(config_sig, embedded_char_v2=g not in legacy_groups, sentence_index=index)

    # 把每个块拆成引擎最小合成片段，记录 片段 -> 块 的归属和块内顺序。
    part_keys: list[str] = []
    base_legacy_keys: list[str] = []
    spoken_hashes: list[str] = []
    reuse_keys: list[str] = []
    variant_slots: list[int] = []
    variation_key=streaming_variant_key
    try:
        variant_limit = max(0, min(8, int(os.environ.get("NOVEL_TTS_SENTENCE_VARIANTS", "4"))))
    except ValueError:
        variant_limit = 4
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
    corrected_parts=set()
    for group_index, units in enumerate(group_units):
        prior_header = None
        if persistent and group_keys is not None and resolved_partial_dirs[group_index] is not None:
            path = partials.part_path(resolved_partial_dirs[group_index], *group_keys[group_index])
            prior_header = partials.read_header(path)
            if prior_header and (prior_header.get("hash") != group_hashes[group_index]
                                 or prior_header.get("config") != config_key):
                prior_header = None
        for orig_i, unit in units:
            unit_id = len(unit_remaining)
            unit_remaining.append(len(unit.parts))
            raw_sentence = (
                groups[group_index][orig_i]
                if 0 <= orig_i < len(groups[group_index])
                else unit.text
            )
            unit_chars.append(len(raw_sentence))
            char_shares=streaming_part_char_shares(raw_sentence,unit)
            for part_i, part in enumerate(unit.parts):
                styled = styled_voices.get(part.emotion)
                if styled is None:
                    styled = _voice_with_emotion(voice, part.emotion)
                    styled_voices[part.emotion] = styled
                # Restore the exact input of an accepted occurrence before
                # consulting today's rules. Equal text at another position is independent.
                ident=(orig_i,part_i)
                saved=(saved_pending[group_index] or {}).get(ident)
                if saved and (saved.get("spoken") or pronouncers or retry_failures is not None):
                    slot0=int(saved["variant_slot"])
                    if saved.get("spoken"):
                        part.text=saved["spoken"]
                    original,_=streaming_part_hashes(config_key,raw_sentence,part,part_i)
                    if variation_key(original,slot0)!=saved["key"]:
                        # Legacy checkpoints only have a hash. Never regenerate
                        # over one whose original reading cannot be verified.
                        if not saved.get("spoken") and pronouncers and pronouncers[group_index]:
                            part.text=pronouncers[group_index].rewrite(part.text)
                            original,_=streaming_part_hashes(config_key,raw_sentence,part,part_i)
                        if variation_key(original,slot0)!=saved["key"]:
                            raise ValueError("已保存片段与当前读音不匹配，请核对原纠音规则")
                    unit.text="".join(p.text for p in unit.parts)
                elif not saved and pronouncers and pronouncers[group_index] and targeted(group_index,orig_i,part_i):
                    pattern=pronouncers[group_index]
                    if pattern.search(part.text):
                        rewritten=pattern.rewrite(part.text)
                        if rewritten!=part.text:
                            corrected_parts.add(len(part_texts))
                            part.text=rewritten
                            unit.text="".join(p.text for p in unit.parts)
                            if durable:
                                checkpoints[group_index].corrected_inputs[ident]=rewritten
                part_index = len(part_texts)
                part_texts.append(part.text)
                part_voices.append(styled)
                # Include the actual engine input and resolved style, independent of position.
                legacy_key,spoken=streaming_part_hashes(config_key,raw_sentence,part,part_i)
                location = (int(variant_locations[group_index]) if variant_locations is not None else
                            sum(group_keys[group_index]) if persistent and group_keys is not None else group_index)
                slot = (location + orig_i + part_i) % max(1, variant_limit)
                # Keep in-progress files on the variant plan recorded in their header,
                # even if a new window or configuration chooses a different slot.
                if prior_header:
                    old_key = (prior_header.get("sentence_index") or {}).get(str(orig_i), {}).get("parts", {}).get(str(part_i))
                    slot = next((n for n in range(8) if variation_key(legacy_key, n) == old_key), slot)
                if durable:
                    saved = (saved_pending[group_index].get((orig_i,part_i))
                             if saved_pending[group_index] is not None else checkpoints[group_index].get_any((orig_i,part_i)))
                    if saved is not None:
                        saved_slot=int(saved["variant_slot"])
                        if 0<=saved_slot<8 and saved["key"]==variation_key(legacy_key,saved_slot):
                            slot=saved_slot
                reuse_keys.append(streaming_reuse_key(spoken,slot))
                variant_slots.append(slot)
                part_keys.append(variation_key(legacy_key, slot))
                base_legacy_keys.append(legacy_key)
                spoken_hashes.append(spoken)
                part_groups.append(group_index)
                part_idents.append((orig_i, part_i))
                part_units.append(unit_id)
                group_part_ids[group_index].append(part_index)
                part_chars.append(char_shares[part_i])

    total_parts = len(part_texts)
    selected_parts = {i for i,(sentence,piece) in enumerate(part_idents)
                      if targeted(part_groups[i],sentence,piece)}
    if retry_failures is not None and (not durable or retry_targets is not None or live_mode):
        raise ValueError("Deferred hard retries require full-book durable synthesis")
    from . import review_coord
    deferred_keys = {}
    deferred_rows = {}
    if retry_failures is not None:
        group_valid_keys = [set() for _ in groups]
        for i in selected_parts:
            g = part_groups[i]
            key = retry_failures.key(resolved_partial_dirs[g],group_keys[g],group_hashes[g],
                                     config_key,part_idents[i],part_keys[i])
            deferred_keys[i] = key
            group_valid_keys[g].add(key)
            row = retry_failures.get(key)
            if row is not None:
                deferred_rows[i] = row
        for g,keys in enumerate(group_valid_keys):
            retry_failures.revalidate(resolved_partial_dirs[g],group_keys[g],keys,strict=retry_phase=="retry")
    def deferred_success(i):
        if i in deferred_keys:
            key=deferred_keys[i]
            pm=pool_meta[i] if durable else None
            receipt=(deferred_rows.get(i) or {}).get("rescue") or {}
            if (pm and not pm.get("manual_approved") and receipt.get("status")=="hard_pass_pending_commit"
                and pm.get("seed")==receipt.get("seed")):
                retry_failures.record_rescue_success(key,receipt,pm["asset_id"],pm["seed"])
            retry_failures.remove(key)

    matched_targets = {(part_groups[i],part_idents[i][0],part_idents[i][1]) for i in selected_parts}
    matched_sentences = {(g,i) for g,i,_ in matched_targets}
    rejected_targets = {(g,i) for g,i,_ in selected_rejections()}
    unmatched_targets = [
        dict(group_index=g,sentence_index=i,part_index=p)
        for g,items in (retry_targets or {}).items() for i,p in items
        if (g,i) not in rejected_targets and ((g,i) not in matched_sentences if p is None else (g,i,p) not in matched_targets)]

    # 片段音频不留在内存：每批合成完立刻写进该块自己的中间文件（int16 PCM，
    # 2 字节/采样）。持久化模式下文件落在 variant/partial/，任务停止后保留，
    # 下次只补缺失片段；块最终落盘成功后由写盘线程删除。
    part_meta: list[tuple[int, int] | None] = [None] * total_parts
    pool_meta: list[dict | None] = [None] * total_parts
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
    preexisting_counts = [0] * len(groups)

    def _retry_success(part_id, count, from_checkpoint=False):
        deferred_success(part_id)
        if retry_targets is None or part_id not in selected_parts or on_retry_resolved is None:
            return
        g = part_groups[part_id]
        sentence, piece = part_idents[part_id]
        try:
            on_retry_resolved(g,dict(sentence_index=sentence,part_index=piece,
                raw_text=str(groups[g][sentence]),text=part_texts[part_id],
                part_key=part_keys[part_id],reuse_key=reuse_keys[part_id],
                variant_slot=variant_slots[part_id],sample_count=int(count),
                sentence_complete=unit_remaining[part_units[part_id]]<=0,
                from_checkpoint=from_checkpoint,persisted=True))
        except Exception:
            logger.warning("精准重试成功回调失败；断点仍已保留",exc_info=True)

    def _retry_result():
        if retry_targets is None:
            return {}
        ready = sum(part_ready[i] for i in selected_parts)
        return dict(retry_selected_parts=len(selected_parts),retry_resolved_parts=ready,
                    retry_remaining_parts=len(selected_parts)-ready,
                    retry_unmatched=unmatched_targets)

    def _assemble_group(group_index: int, handle) -> SynthResult:
        t_assemble = time.perf_counter()
        units = group_units[group_index]
        chunks: list[np.ndarray] = []
        infos: list[SegmentInfo] = []
        cursor_ms = 0
        cursor_samples = 0
        reusable_parts = []
        raw_peak = 0.
        gap_samples=max(0,int(round((MARKUP_PART_PAUSE_MS/1000.0)*sample_rate)))
        for orig_i, unit in units:
            unit_part_pieces: list[np.ndarray] = []
            part_infos: list[SegmentPartInfo] = []
            unit_cursor=0
            text=unit.text
            pause=segment.pause_after_ms(text,pause_cfg)
            for part_i, part in enumerate(unit.parts):
                part_id=group_part_ids[group_index].pop(0)
                meta=part_meta[part_id]
                part_meta[part_id]=None
                pm=pool_meta[part_id]
                if durable:
                    if pm is None or type(pm["count"]) is not int or pm["count"]<=0:
                        raise RuntimeError("共享断点资产缺失或采样数无效，未发布不完整块")
                    # The encoder already verified the immutable bitstream and
                    # committed the exact count and raw peak. No PCM decode or
                    # waveform allocation is needed to build its final recipe.
                    n_samples=pm["count"]
                    raw_peak=max(raw_peak,float(pm["raw_peak"]))
                    pool_meta[part_id]=None
                else:
                    if meta is not None and handle is not None:
                        offset,n=meta
                        handle.seek(offset)
                        raw=handle.read(int(n)*2)
                        piece_audio=np.frombuffer(raw,dtype="<i2").astype(np.float32)/32767.0
                    else:
                        piece_audio=np.zeros(0,dtype=np.float32)
                    n_samples=len(piece_audio)
                    unit_part_pieces.append(piece_audio)
                reusable_parts.append(dict(key=part_keys[part_id],reuse_key=reuse_keys[part_id],
                    variant_slot=variant_slots[part_id],start=cursor_samples,count=n_samples,
                    sentence_md5=hashlib.md5(groups[group_index][orig_i].strip().encode("utf-8")).hexdigest()))
                if durable:
                    reusable_parts[-1]["asset_id"]=pm["asset_id"]
                    if pm.get("seed") is not None:reusable_parts[-1]["seed"]=pm["seed"]
                    receipt=(deferred_rows.get(part_id) or {}).get("rescue") or {}
                    if (receipt.get("status")=="hard_pass_pending_commit" and pm.get("seed")==receipt.get("seed")
                        and not pm.get("manual_approved")):
                        reusable_parts[-1]["qc_rescue"]=dict(receipt,status="hard_pass",asset_id=pm["asset_id"])
                gap=gap_samples if part_i<len(unit.parts)-1 else 0
                cursor_samples+=n_samples+gap
                if durable:
                    # Match _assemble_unit_parts exactly: part duration includes
                    # intra-sentence gap; the outer pause is separate metadata.
                    start_ms=int(round(unit_cursor*1000/sample_rate))
                    unit_cursor+=n_samples+gap
                    end_ms=int(round(unit_cursor*1000/sample_rate))
                    part_infos.append(SegmentPartInfo(text=part.text,start_ms=start_ms,
                        duration_ms=max(0,end_ms-start_ms),pause_after_ms=pause if part_i==len(unit.parts)-1 else 0,
                        kind=part.kind))
            if durable:
                dur_ms=int(round(unit_cursor/sample_rate*1000))
            else:
                piece,part_infos=_assemble_unit_parts(unit,unit_part_pieces,sample_rate,pause)
                dur_ms=int(round(len(piece)/sample_rate*1000))
                chunks.append(piece)
            infos.append(SegmentInfo(text=text,start_ms=cursor_ms,duration_ms=dur_ms,
                                     pause_after_ms=pause,index=orig_i,parts=part_infos))
            cursor_ms+=dur_ms

        pool_pcm=None
        pool_gain=None
        recipe=None
        if durable and reusable_parts:
            pool_gain=1.0 if raw_peak<=1e-9 else (10.0**(-3.0/20.0))/raw_peak
            recipe=checkpoints[group_index].compose(reusable_parts,gain=pool_gain,count=cursor_samples)
            # Compose validates immutable checkpoint key first, then can
            # exclude an occurrence-only finalized soft candidate from reuse.
            reusable_parts=recipe["parts"]
            data=None
        else:
            raw_pcm=audio.concat(chunks) if chunks else np.zeros(0,dtype=np.float32)
            data=audio.normalize_peak(raw_pcm,target_dbfs=-3.0) if chunks else raw_pcm
            if not durable and persistent and os.environ.get("NOVEL_TTS_SHARED_POOL","1")!="0":
                if cursor_samples==len(raw_pcm) and all(
                        0<=part["start"]<=part["start"]+part["count"]<=len(raw_pcm)
                        for part in reusable_parts):
                    peak=float(np.max(np.abs(raw_pcm))) if raw_pcm.size else 0.0
                    pool_pcm=raw_pcm
                    pool_gain=1.0 if peak<=1e-9 else (10.0**(-3.0/20.0))/peak
                else:
                    logger.warning("Shared pool PCM offsets do not align; skipping pool publication")
        assemble_ms = int(round((time.perf_counter() - t_assemble) * 1000))
        engine_share = int(round(group_engine_ms[group_index]))
        frontend_share = int(round(frontend_ms * group_chars[group_index] / total_chars))
        elapsed = frontend_share + engine_share + assemble_ms
        result = SynthResult(
            audio=data,
            sample_rate=sample_rate,
            cache_key="",
            cached=bool(live_mode and reusable_parts and preexisting_counts[group_index]==len(reusable_parts)),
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
        result.pool_pcm = pool_pcm
        result.pool_gain = pool_gain
        result.available_immediately = bool(live_mode and result.cached)
        result.pool_recipe = recipe
        result.audio_sample_count = cursor_samples if recipe is not None else None
        result.pending_checkpoint = checkpoints[group_index] if recipe is not None else None
        return result

    def _emit_group(group_index: int) -> None:
        if group_index in rejected_groups or group_index in assembly_failed_groups:
            # Keep the valid PCM/SQL checkpoint records, never claim an incomplete block is complete.
            return
        try:
            path = chunk_paths.pop(group_index, None)
            handle = open(path, "rb") if path is not None else chunk_files.pop(group_index, None)
            with handle if handle is not None else nullcontext():
                result = _assemble_group(group_index, handle)
        except (OSError,ValueError,RuntimeError,sqlite3.Error,TypeError,KeyError,IndexError):
            if not live_mode or on_failed_group is None:
                raise
            # This group's assembly/validation failed, not the other 31.
            # The durable checkpoint stays available for an exact retry.
            assembly_failed_groups.add(group_index)
            logger.warning("live recipe assembly failed for group %d; keep checkpoint",group_index,exc_info=True)
            on_failed_group(group_index,dict(sentence_index=0,part_index=None,
                reason="live_recipe_assemble_failed",attempts=0,retry_count=0,
                message="实时语料配方组装/校验失败，已持久断点保留，请重试"))
            return
        # 写盘线程收到回调后就可能删除 .part，Windows 要求先关闭文件。
        if on_group is not None:
            on_group(group_index, result)

    def _commit_part(
        part_id: int, piece: np.ndarray | None, engine_share_ms: float, *, pending_meta=None
    ) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int] | None]:
        """把一个已通过质检的片段写入中间文件，并更新句/块进度。"""
        nonlocal done_sentences, done_chars, window_audio_ms
        group_index = part_groups[part_id]
        if durable:
            if pending_meta is None:
                raise RuntimeError("未持久化共享断点，拒绝更新进度")
            pool_meta[part_id]=pending_meta
            sample_count=int(pending_meta["count"])
        else:
            piece = np.asarray(piece, dtype=np.float32)
            sample_count=len(piece)
        dur_ms = sample_count / max(1, sample_rate) * 1000
        window_audio_ms += dur_ms
        group_engine_ms[group_index] += engine_share_ms
        if not durable:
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
                record = (digest, *part_meta[part_id])
                index_rows[group_index].setdefault(path, {})[part_keys[part_id]] = record
                if variant_limit:
                    index_rows[group_index][path][reuse_keys[part_id]] = record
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
        _retry_success(part_id, sample_count)
        if group_remaining[group_index] <= 0:
            _emit_group(group_index)
        return part_event, unit_event

    def _record_checkpoint_commit(meta):
        encoded=meta.get("encoded")
        reused_asset=meta.get("reused_asset")
        inserted=meta.get("inserted_bytes")
        performance.checkpoint_event(committed=1,
            encoded=int(encoded) if encoded is not None else None,
            reused_asset=int(reused_asset) if reused_asset is not None else None,
            inserted_bytes=inserted)
        if encoded:
            performance.record_pipeline("checkpoint_encode",float(meta.get("encode_ms") or 0),
                                        items=1,bytes=int(inserted or 0))
        for field,stage in (("verify_ms","checkpoint_verify"),("tx_ms","checkpoint_tx")):
            if meta.get(field) is not None:
                performance.record_pipeline(stage,float(meta[field]),items=1)
        if reused_asset:
            performance.record_pipeline("checkpoint_reuse",0,items=1)
        if meta.get("soft_created"):
            performance.record_pipeline("soft_candidate_commit",0,items=1)
        # Explicit subsets of encode/verify/transaction totals; distinguish
        # actual batch process calls from occurrence counts.
        codec_batch=meta.get("codec_batch")
        if codec_batch:
            performance.record_pipeline("checkpoint_codec_batch_encode",codec_batch["encode_ms"],
                                        items=codec_batch["items"])
            performance.record_pipeline("checkpoint_codec_batch_verify",codec_batch["verify_ms"],
                                        items=codec_batch["items"])
        tx_batch=meta.get("tx_batch")
        if tx_batch:
            performance.record_pipeline("checkpoint_tx_batch",tx_batch["elapsed_ms"],items=tx_batch["items"])
        for field,stage in (("codec_batch_fallback_ms","checkpoint_codec_batch_fallback"),
                            ("tx_batch_fallback_ms","checkpoint_tx_batch_fallback")):
            if field in meta:
                performance.record_pipeline(stage,meta[field],items=1)


    def soft_source_key(i,base_seed):
        ck=checkpoints[part_groups[i]]
        return (str(ck.pool.db_path),config_key,ck.info["rate"],ck.info["format"],ck.info["bitrate"],
                reuse_keys[i],variant_slots[i],base_seed)

    def soft_family_key(cp,pm,pool_path):
        return (str(pool_path),cp["config_key"],cp["rate"],cp["format"],cp["bitrate"],
                pm["reuse_key"],pm["variant_slot"],pm["asset_id"],pm["soft_base_seed"],
                pm["soft_attempts"],pm["soft_budget"],pm["soft_best_rate"])

    def register_soft(i,pm,notify=False):
        soft_rows[i]=pm
        if retry_failures is not None:
            identity=soft_time_key(i)
            retry_failures.soft_pending_ids.add(identity)
            if defer_soft and variant_limit:
                ck=checkpoints[part_groups[i]]
                request=dict(checkpoint=dict(ck.info),ident=part_idents[i],meta=dict(pm))
                family=soft_family_key(ck.info,pm,ck.pool.db_path)
                retry_failures.soft_members.setdefault(family,{})[identity]=request
                if retry_phase=="first_pass":
                    # This source is known only to this formal batch, not visible
                    # globally. Its full identity is CAS-checked on link.
                    retry_failures.soft_source_map.setdefault(soft_source_key(i,pm["soft_base_seed"]),request)
            if notify and retry_failures.on_change is not None:retry_failures.on_change()

    # 续跑：校验 hash/配置后复用上一次任务写到中间文件的片段，跳过已合成部分。
    scan_started = time.perf_counter()
    cached_parts = 0
    externally_finalized_parts=[]
    externally_finalized_units=[]
    external_units={}
    if persistent and group_keys is not None:
        for group_index, part_ids in enumerate(group_part_ids):
            chapter, chunk = group_keys[group_index]
            directory = resolved_partial_dirs[group_index]
            if directory is None:
                continue
            path = partials.part_path(directory, chapter, chunk)
            available={}
            legacy_handle=None
            if durable:
                if path.exists():
                    legacy_handle,available=partials.open_legacy_readonly(
                        path,group_hashes[group_index],config_key)
            else:
                if not path.exists():
                    continue
                indexed = {} if index_rows is not None else None
                handle, available = partials.open_for_resume(
                    path, group_hashes[group_index], config_key, _header(group_index), indexed)
                handle.close()
                expected_keys = {part_idents[part_id] for part_id in part_ids}
                if any(key not in expected_keys for key in available):
                    # Legacy backend only; production shared checkpoint never mutates old .part.
                    path.unlink(missing_ok=True)
                    continue
                chunk_paths[group_index]=path
                if index_rows is not None and indexed:
                    index_rows[group_index][path]=indexed
            try:
                for part_id in part_ids:
                    meta=available.get(part_idents[part_id])
                    if durable:
                        ck=checkpoints[group_index]
                        if saved_pending[group_index] is not None:
                            pm=saved_pending[group_index].get(part_idents[part_id])
                            if pm is not None and (pm["key"]!=part_keys[part_id]
                                or pm["reuse_key"]!=reuse_keys[part_id]
                                or int(pm["variant_slot"])!=variant_slots[part_id]):
                                pm=None
                        else:
                            pm=ck.get(part_idents[part_id],part_keys[part_id],reuse_keys[part_id],
                                      variant_slots[part_id])
                        if pm is None and meta is not None and legacy_handle is not None:
                            old_pcm=partials.read_part(legacy_handle,*meta)
                            if len(old_pcm)==meta[1]:
                                performance.checkpoint_event(produced=1,history=1,pcm_bytes=old_pcm.nbytes)
                                pm=ck.put(part_idents[part_id],part_keys[part_id],reuse_keys[part_id],
                                          variant_slots[part_id],old_pcm,seed=None)
                                _record_checkpoint_commit(pm)
                                performance.checkpoint_event(consumed=1)
                        if pm is None:
                            continue
                        if pm.get("soft_pending"):
                            register_soft(part_id,pm)
                            # A durable accepted soft candidate supersedes a
                            # hard failure row even after a restart.
                            deferred_success(part_id)
                            continue
                        pool_meta[part_id]=pm
                        meta=(0,int(pm["count"]))
                    elif meta is None:
                        continue
                    else:
                        part_meta[part_id]=meta
                    part_ready[part_id] = True
                    unit_id = part_units[part_id]
                    external=(durable and retry_failures is not None and retry_phase=="retry"
                              and soft_time_key(part_id) in retry_failures.soft_finalized_unreported)
                    if external:
                        # An earlier bounded tail window chose this exact
                        # compatible alias, but has not counted its occurrence
                        # in this group's task progress. Report once here.
                        time_key=soft_time_key(part_id)
                        retry_failures.soft_finalized_unreported.discard(time_key)
                        engine_ms=soft_engine_times.pop(time_key,0.)
                        dur_ms=meta[1]*1000/max(1,sample_rate)
                        window_audio_ms+=dur_ms
                        group_engine_ms[group_index]+=engine_ms
                        externally_finalized_parts.append((group_index,part_chars[part_id],int(round(dur_ms)),int(round(engine_ms))))
                        prev=external_units.get(unit_id,(0.,0.))
                        external_units[unit_id]=(prev[0]+dur_ms,prev[1]+engine_ms)
                    else:
                        cached_parts += 1
                        preexisting_counts[group_index]+=1
                        cached_part_events.append((group_index, part_chars[part_id], 0, 0))
                    group_remaining[group_index] -= 1
                    unit_remaining[unit_id] -= 1
                    if unit_remaining[unit_id] <= 0:
                        done_sentences += 1
                        done_chars += unit_chars[unit_id]
                        if unit_id in external_units:
                            audio_ms,engine_ms=external_units.pop(unit_id)
                            externally_finalized_units.append((group_index,int(unit_chars[unit_id]),int(round(audio_ms)),int(round(engine_ms))))
                        else:
                            cached_unit_events.append((group_index,int(unit_chars[unit_id]),0,0))
                    _retry_success(part_id, meta[1], from_checkpoint=True)
            finally:
                if legacy_handle is not None:
                    legacy_handle.close()

    performance.count(reused=cached_parts, reused_checkpoint=cached_parts,
                      scan_sec=time.perf_counter() - scan_started)
    # Tail revisits the same chunks; those durable parts were accounted for
    # during the first pass, not synthesized again.
    if retry_failures is None or retry_phase != "retry":
        _report_parts(cached_part_events)
        _report_units(cached_unit_events)
    for unit_id,(audio_ms,engine_ms) in external_units.items():
        unit_audio_ms[unit_id]=unit_audio_ms.get(unit_id,0.)+audio_ms
        unit_engine_ms[unit_id]=unit_engine_ms.get(unit_id,0.)+engine_ms
    _report_parts(externally_finalized_parts)
    _report_units(externally_finalized_units)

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
    missing_ids = [i for i, ready in enumerate(part_ready) if not ready and i in selected_parts and i not in soft_rows]
    if measure_pipeline and retry_phase!="retry" and soft_rows:
        performance.record_pipeline("soft_resume_pending",0,items=len(soft_rows))
    if retry_failures is not None and soft_rows and retry_failures.on_change is not None:
        retry_failures.on_change()
    missing_ids = [missing_ids[j] for j in _batch_order([part_texts[i] for i in missing_ids])]
    if retry_failures is not None:
        if retry_phase == "retry":
            missing_ids = [i for i in missing_ids if i in deferred_rows]
        else:
            missing_ids = [i for i in missing_ids if i not in deferred_rows]
    aliases: dict[int, list[int]] = {}
    if variant_limit:
        leaders = {}
        representative_ids = []
        for i in missing_ids:
            alias_key = reuse_keys[i]
            if retry_phase == "retry" and retry_failures is not None:
                # Never combine different remaining seed/budget schedules.
                row = deferred_rows[i]
                if pipeline_checks:
                    alias_key = (alias_key,id(pipeline_checks.pending.get(deferred_keys[i])))
                alias_key = (alias_key,tuple(row["seeds"]),row["budget"],
                    row.get("sense_failures"),
                    bool(row.get("full_budget_recovery_pending")),int(row.get("full_budget_recovery_attempts",0)),
                    bool(row.get("full_budget_retry_text")),
                    _tail_rescue_pending(row,engine.name),
                    _tail_rescue_seed(row,reuse_keys[i]) if _tail_rescue_pending(row,engine.name) else None)
            first = leaders.setdefault(alias_key, i)
            if first == i:
                representative_ids.append(i)
            else:
                aliases.setdefault(first, []).append(i)
        missing_ids = representative_ids

    ledger = partials.RetryLedger(resolved_partial_dirs if persistent else [])

    def retry_key(i):
        g = part_groups[i]
        return (resolved_partial_dirs[g], f"{group_keys[g]}:{group_hashes[g]}:{part_idents[i]}:{part_keys[i]}")

    def remember(indices, seed):
        if persistent:
            actual=set(indices)
            if seed is not None:
                for i in tuple(actual):
                    actual.update(aliases.get(i,[]))
            ledger.update([retry_key(i) for i in actual], seed)

    manual_seen=set()
    manual_lookup=None
    def _sync_manual_local():
        # Only the current QC/assembly owner applies logical progress. An API
        # commit merely enqueues immutable evidence, never mutates part state.
        nonlocal manual_lookup
        if retry_failures is None or not retry_failures.manual_events:return
        review_coord.sync(retry_failures)
        if manual_lookup is None:
            manual_lookup={soft_time_key(i):i for i in range(total_parts)}
        parts=[];units=[]
        for identity,event in list(retry_failures.manual_events.items()):
            if identity in manual_seen:continue
            i=manual_lookup.get(identity)
            if i is None:manual_seen.add(identity);continue
            if part_ready[i]:manual_seen.add(identity);continue
            ck=checkpoints[part_groups[i]]
            pm=ck.get(part_idents[i],part_keys[i],reuse_keys[i],variant_slots[i])
            if not pm or pm.get("soft_pending") or pm["asset_id"]!=event["asset_id"] or not pm.get("manual_approved"):
                continue
            manual_seen.add(identity)
            soft_rows.pop(i,None)
            retry_failures.soft_pending_ids.discard(identity)
            retry_failures.soft_finalized_unreported.discard(identity)
            event_part,event_unit=_commit_part(i,None,soft_engine_times.pop(identity,0.),pending_meta=pm)
            parts.append(event_part)
            if event_unit:units.append(event_unit)
            remember([i],None)
        _report_parts(parts);_report_units(units)
        if parts and retry_failures.on_change is not None:retry_failures.on_change()

    def manually_skipped(i):
        return bool(retry_failures is not None and retry_failures.manual_events and
                    all(soft_time_key(j) in retry_failures.manual_events for j in [i,*aliases.get(i,[])]))

    def _consume_pending(values):
        _sync_manual_local()
        part_events, unit_events = [], []
        found_soft=False
        for j,meta,engine_ms,reused,cached,leader in values:
            if part_ready[j]:
                continue
            if meta.get("soft_pending"):
                register_soft(j,meta)
                found_soft=True
                time_key=soft_time_key(j)
                soft_engine_times[time_key]=soft_engine_times.get(time_key,0.)+float(engine_ms)
                deferred_success(j)
                # Durable but not yet finalized: don't publish the block.
                if reused:
                    reused_counts[part_groups[j]]+=1
                    performance.count(reused=1,reused_history=int(cached and j==leader),
                                      reused_inflight=int(j!=leader))
                continue
            if reused:
                reused_counts[part_groups[j]] += 1
                performance.count(reused=1,reused_history=int(cached and j==leader),
                                  reused_inflight=int(j!=leader))
            if cached:
                preexisting_counts[part_groups[j]]+=1
            event, unit_event=_commit_part(j,None,engine_ms,pending_meta=meta)
            part_events.append(event)
            if unit_event:
                unit_events.append(unit_event)
            remember([j],None)
        _report_parts(part_events)
        _report_units(unit_events)
        if found_soft and retry_failures is not None and retry_failures.on_change is not None:
            retry_failures.on_change()

    def _drain_pending(all=False):
        if not durable:
            return
        started=_checkpoint_encoder.wait_ms
        _checkpoint_encoder.drain(_consume_pending,all=all)
        waited=_checkpoint_encoder.wait_ms-started
        if waited>0:
            performance.record_pipeline("checkpoint_drain_wait" if all else "checkpoint_enqueue_wait",waited)

    def write_info(i):
        ck=checkpoints[part_groups[i]]
        return ck.write_info(part_idents[i]) if i in corrected_parts else ck.info

    def persist_checkpoint_batch(payloads):
        # Only the formal full-book batch opts in. Each package contains
        # independent lead PCM; aliases are committed only after their lead
        # asset is checksum-verified and durable, never by concatenation.
        tick=time.perf_counter()
        records=[]; errors=[]; alias_requests=[]; alias_records=[]
        def request(j,payload,asset_id=None):
            ck=checkpoints[part_groups[j]]
            return dict(checkpoint=write_info(j),ident=part_idents[j],key=part_keys[j],
                        reuse_key=reuse_keys[j],slot=variant_slots[j],pcm=payload["data"],
                        seed=payload["seed"],raw_peak=payload["peak"],asset_id=asset_id,
                        **({"soft":payload["soft"]} if payload.get("soft") is not None else {}))
        def record(j,m,payload):
            _record_checkpoint_commit(m)
            i=payload["leader"];cached=payload["cached"]
            reused=cached or j!=i
            records.append((j,m,0 if reused else payload["engine_ms"],reused,cached,i))
        pool=checkpoints[part_groups[payloads[0]["selected"][0]]].pool
        if any(checkpoints[part_groups[j]].pool is not pool for p in payloads for j in p["selected"]):
            raise RuntimeError("checkpoint batch must not cross independent asset pools")
        lead_requests=[request(p["selected"][0],p,p["shared_asset"][0]) for p in payloads]
        lead_results=pool.checkpoint_put_many(lead_requests)
        for payload,result in zip(payloads,lead_results):
            if isinstance(result,Exception):
                errors.append(result)
                continue
            if not isinstance(result,dict):
                raise RuntimeError("checkpoint batch returned invalid metadata")
            lead=payload["selected"][0]
            asset=None if result.get("manual_approved") else result["asset_id"]
            payload["shared_asset"][0]=asset
            record(lead,result,payload)
            for j in payload["selected"][1:]:
                alias_requests.append(request(j,payload,asset));alias_records.append((j,payload))
        # No re-encode for an alias. Reference transactions are bounded and
        # revalidate the same independently verified immutable blob.
        for offset in range(0,len(alias_requests),8):
            metas=pool.checkpoint_put_many(alias_requests[offset:offset+8],batch_codec=False)
            for (j,payload),result in zip(alias_records[offset:offset+8],metas):
                if isinstance(result,Exception):
                    errors.append(result)
                else:
                    record(j,result,payload)
        performance.record_pipeline("checkpoint_persist",(time.perf_counter()-tick)*1000,
                                    items=len(records),bytes=sum(p["data"].nbytes for p in payloads))
        if errors:
            # Good occurrences have already committed and stay resumable.
            # The first actual error still stops this task rather than falsely
            # publishing an incomplete chunk or silently losing diagnostics.
            raise errors[0]
        return records

    def commit_shared(i, pcm, engine_ms, part_events, unit_events, cached=False, seed=None,soft=None):
        todo=[j for j in [i,*aliases.get(i,[])] if not part_ready[j]]
        if durable and todo:
            source=np.asarray(pcm,dtype=np.float32)
            peak=float(np.max(np.abs(source))) if source.size else 0.
            shared_asset=[None]
            # Very large alias fanout must not sidestep the occurrence limit.
            # A full partition drains before the next one uses its known id.
            for offset in range(0,len(todo),_checkpoint_encoder.max_items):
                selected=todo[offset:offset+_checkpoint_encoder.max_items]
                started=_checkpoint_encoder.wait_ms
                _checkpoint_encoder.wait_capacity(source.nbytes,len(selected),_consume_pending)
                data=source.copy()  # allocate only after bounded capacity is available

                def persist(selected=selected,data=data):
                    tick=time.perf_counter()
                    records=[]
                    asset_id=shared_asset[0]
                    for j in selected:
                        ck=checkpoints[part_groups[j]]
                        meta=ck.put(part_idents[j],part_keys[j],reuse_keys[j],variant_slots[j],
                                    data,seed=seed,raw_peak=peak,asset_id=asset_id,
                                    **({"soft":soft} if soft is not None else {}))
                        asset_id=None if meta.get("manual_approved") else meta["asset_id"]
                        shared_asset[0]=asset_id
                        _record_checkpoint_commit(meta)
                        reused=cached or j!=i
                        records.append((j,meta,0 if reused else engine_ms,reused,cached,i))
                    performance.record_pipeline("checkpoint_persist",(time.perf_counter()-tick)*1000,
                                                items=len(records),bytes=data.nbytes)
                    return records

                counters=dict(parts=len(selected),qc_generated=int(not cached and i in selected),
                              history=int(cached and i in selected),aliases=sum(j!=i for j in selected))
                ck0=checkpoints[part_groups[selected[0]]]
                can_batch=(retry_failures is not None and not live_mode and retry_targets is None
                           and _checkpoint_encoder.batch_size>1 and hasattr(ck0,"info")
                           and callable(getattr(getattr(ck0,"pool",None),"checkpoint_put_many",None))
                           and all(hasattr(checkpoints[part_groups[j]],"info")
                                   and checkpoints[part_groups[j]].pool is ck0.pool for j in selected))
                if can_batch:
                    payload=dict(selected=selected,data=data,leader=i,seed=seed,peak=peak,
                                 cached=cached,engine_ms=engine_ms,shared_asset=shared_asset,soft=soft)
                    _checkpoint_encoder.submit_batched(payload,persist_checkpoint_batch,data.nbytes,
                                                       _consume_pending,**counters)
                else:
                    _checkpoint_encoder.submit(persist,data.nbytes,_consume_pending,**counters)
                waited=_checkpoint_encoder.wait_ms-started
                if waited>0:
                    performance.record_pipeline("checkpoint_enqueue_wait",waited)
            return
        for j in todo:
            reused = cached or j != i
            if reused:
                reused_counts[part_groups[j]] += 1
                performance.count(reused=1, reused_history=int(cached and j == i),
                                  reused_inflight=int(j != i))
            if cached:
                preexisting_counts[part_groups[j]]+=1
            event, unit_event = _commit_part(j, pcm, 0 if reused else engine_ms)
            part_events.append(event)
            if unit_event:
                unit_events.append(unit_event)

    _sync_manual_local()
    if defer_soft and retry_phase=="first_pass" and variant_limit and not cache_only:
        # Reuse a compatible provisional sentence across outer windows of this
        # task without exposing it as a final historical candidate. Never
        # borrow another seed schedule, voice/config, profile, or pool.
        for i in missing_ids:
            if should_stop and should_stop():break
            if ledger.get(retry_key(i)) is not None:continue
            base=(int(params.seed)+variant_slots[i])%(2**32) if params.seed is not None else None
            source=retry_failures.soft_source_map.get(soft_source_key(i,base))
            if source is None:continue
            todo=[j for j in [i,*aliases.get(i,[])] if not part_ready[j] and j not in soft_rows]
            if not todo or any(ledger.get(retry_key(j)) is not None for j in todo):continue
            ck=checkpoints[part_groups[i]]
            if any(checkpoints[part_groups[j]].pool is not ck.pool for j in todo):continue
            targets=[dict(checkpoint=write_info(j),ident=part_idents[j],
                         key=part_keys[j],reuse_key=reuse_keys[j],slot=variant_slots[j],base_seed=base)
                     for j in todo]
            tick=time.perf_counter()
            with review_coord.gate:
                _sync_manual_local()
                # Source may have become occurrence-only manual approval.
                source_cp=source["checkpoint"]
                source_key=(source_cp["owner"],source_cp["generation"],tuple(source["ident"]))
                if source_key in retry_failures.manual_events:continue
                metas=ck.pool.link_slow_candidate(source,targets)
            performance.checkpoint_event(produced=len(metas),aliases=len(metas))
            for meta in metas:_record_checkpoint_commit(meta)
            _consume_pending([(j,meta,0.,True,False,-1) for j,meta in zip(todo,metas)])
            performance.checkpoint_event(consumed=len(metas))
            if measure_pipeline:performance.record_pipeline("checkpoint_persist",(time.perf_counter()-tick)*1000,items=len(metas))
        missing_ids=[i for i in missing_ids if i not in soft_rows]

    if previous_parts and persistent:
        for offset in range(0, len(missing_ids), batch_size):
            if should_stop and should_stop():
                _drain_pending(all=True)
                return {"stopped": True, "parts": sum(part_ready), "groups": len(groups), **_retry_result()}
            candidates = missing_ids[offset:offset + batch_size]
            hits = previous_parts([(i, part_groups[i], part_keys[i]) for i in candidates], sample_rate)
            semantic_lookup = getattr(previous_parts, "semantic", None)
            if variant_limit and semantic_lookup:
                hits.update(semantic_lookup([(i, part_groups[i], reuse_keys[i])
                                            for i in candidates if i not in hits], sample_rate))
            alternate = getattr(previous_parts,"alternate",None)
            if live_mode and variant_limit and alternate:
                requests=[(i,part_groups[i],base_legacy_keys[i],spoken_hashes[i],variant_slots[i])
                          for i in candidates if i not in hits]
                for i,(pcm,slot) in alternate(requests,sample_rate).items():
                    slot=int(slot)
                    if i not in candidates or i in hits or not 0<=slot<variant_limit:
                        continue
                    # An existing valid different variant is still that variant:
                    # persist its true keys/slot, never relabel it as the requested seed.
                    for j in [i,*aliases.get(i,[])]:
                        variant_slots[j]=slot
                        part_keys[j]=variation_key(base_legacy_keys[j],slot)
                        reuse_keys[j]=hashlib.sha256(f"spoken-v1:{spoken_hashes[j]}:{slot}".encode()).hexdigest()
                    hits[i]=pcm
            legacy_variants = getattr(previous_parts, "legacy_variants", None)
            if variant_limit and legacy_variants:
                # Only unassigned variant slots. Reuse exact historical identity
                # before generating fresh audio; the callback selects distinct PCM.
                requests = [(i, part_groups[i], base_legacy_keys[i], variant_slots[i])
                            for i in candidates if i not in hits and variant_slots[i] > 0]
                if requests:
                    hits.update(legacy_variants(requests, sample_rate))
            for i, pcm in hits.items():
                part_events, unit_events = [], []
                commit_shared(i, pcm, 0, part_events, unit_events, cached=True)
                _report_parts(part_events)
                _report_units(unit_events)
        _drain_pending(all=True)
        missing_ids = [i for i in missing_ids if not part_ready[i]]

    if cache_only:
        if rejected and on_failed_group is not None:
            _report_rejected()
        return {"stopped":False,"parts":sum(part_ready),"groups":len(groups),
                "failed":len(selected_rejections())+len(empty_live_groups)+len(assembly_failed_groups),"cache_miss_parts":len(missing_ids)+sum(i in selected_parts for i in soft_rows),**_retry_result()}

    if on_corrected and corrected_parts:
        on_corrected(len({(part_groups[i],part_idents[i][0]) for i in missing_ids if i in corrected_parts}))
    previous = {}
    if persistent and ledger:
        for i in missing_ids:
            last = ledger.get(retry_key(i))
            if last is not None:
                previous[i] = last
    order = missing_ids
    # Preserve per-variant seeds and independently resume each failed item's
    # actual last seed. The original duration sort is stable within each group.
    def same_seed_recovery(i):
        return bool(retry_failures is not None and retry_phase=="retry" and
                    deferred_rows[i].get("full_budget_recovery_pending"))

    def charged_attempts(row):
        # Full official budget at the same seed is one real physical trial,
        # but not a consumed *new seed* retry slot.
        return len(row["seeds"])-int(row.get("full_budget_recovery_attempts",0))

    def exhausted_retry(row):
        return _ordinary_retry_exhausted(row) and not _tail_rescue_pending(row,engine.name)

    def rescue_mode(i):
        return bool(retry_failures is not None and retry_phase=="retry" and
                    _tail_rescue_pending(deferred_rows[i],engine.name))

    def batch_seed(i):
        if retry_failures is not None and retry_phase == "retry":
            if rescue_mode(i):return _tail_rescue_seed(deferred_rows[i],reuse_keys[i])
            base = deferred_rows[i]["seeds"][-1]
            return base if same_seed_recovery(i) or base is None else (int(base)+1) % (2**32)
        if i in previous:
            return (int(previous[i]) + 1) % (2**32)
        return (int(params.seed) + variant_slots[i]) % (2**32) if params.seed is not None else None

    def queue_key(i):
        return (rescue_mode(i),variant_slots[i],i in previous,-1 if batch_seed(i) is None else batch_seed(i),same_seed_recovery(i))

    order.sort(key=queue_key)
    slot_ends = {}
    for j, i in enumerate(order):
        slot_ends[queue_key(i)] = j + 1
    reused = sum(part_ready)
    total_batches = 0
    first = 0
    for end in slot_ends.values():
        total_batches += (end-first if rescue_mode(order[first]) else sum(1 for _ in _safe_slots(order[first:end], part_texts, batch_size, engine.name)))
        first = end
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
    terminal_count = 0
    logged_groups = set()

    def _report_terminal(rec):
        part_id = rec["index"]
        g = part_groups[part_id]
        sentence, piece = part_idents[part_id]
        issues = list(rec["last_report"].issues)
        reason = ", ".join(issues) or "quality_error"
        detail = dict(sentence_index=sentence, part_index=piece, reason=reason,
                      attempts=len(rec["seeds"]), retry_count=max(0,len(rec["seeds"])-1),
                      seeds=list(rec["seeds"]), engine_error=rec.get("engine_error"),
                      failed_path=rec.get("failed_path", ""),
                      text=str(rec["text"])[:100], raw_text=str(groups[g][sentence])[:100],
                      metrics=dict(rec["last_report"].metrics),
                      message=f"合成质检失败（{reason}）：{rec['text'][:100]}")
        # Log diagnostic WAVs for the first failure in each block, bounded per window.
        if g not in logged_groups and len(logged_groups) < 20 and rec["first_piece"] is not None and rec["last_piece"] is not None:
            logged_groups.add(g)
            try:
                _raise_quality_failure(rec["text"], rec["voice"], engine, speed, sample_rate, params,
                    reports=rec["reports"], seeds=rec["seeds"], first_piece=rec["first_piece"],
                    last_piece=rec["last_piece"], last_report=rec["last_report"])
            except quality.QualityError as exc:
                detail.update(message=str(exc), failed_path=exc.failed_path)
        if rec.get("retry_identity") is not None:
            detail["retry_identity"] = rec["retry_identity"]
            # Exact planned occurrence keys for this failed chunk. All other
            # parts must have matching durable references before a natural
            # QC-skip completion can authorize shutdown. Only terminal rows.
            detail["terminal_group_parts"] = [
                [*part_idents[i],part_keys[i],reuse_keys[i],variant_slots[i]]
                for i in group_part_ids[g]]
        on_failed_group(g, detail)

    def pipeline_location(j):
        book,chapter,chunk,start = pipeline_groups[part_groups[j]]
        sentence,part = part_idents[j]
        return dict(book=book,chapter=chapter+1,chunk=chunk+1,sentence=start+sentence+1,part=part+1)

    def report_exhausted(i,row):
        with review_coord.gate:
            _sync_manual_local()
            _report_exhausted_locked(i,row)

    def _report_exhausted_locked(i, row):
        nonlocal terminal_count
        for j in [i,*aliases.get(i,[])]:
            if part_ready[j]:continue
            detail_row = deferred_rows.get(j,row)
            if pipeline_checks:
                pipeline_checks.failures.append(dict(**pipeline_location(j),text=part_texts[j],
                    stage="engine",retries=max(0,charged_attempts(detail_row)-1),
                    reason=detail_row.get("engine_error") or ", ".join(detail_row["issues"]),
                    fallback="missing",metrics=detail_row["metrics"]))
            report = quality.QualityReport(False,detail_row["issues"],detail_row["metrics"])
            rec = dict(index=j,text=part_texts[j],voice=part_voices[j],
                       last_report=report,reports=[report],seeds=detail_row["seeds"],
                       engine_error=detail_row.get("engine_error"),
                       failed_path=detail_row.get("failed_path",""),
                       first_piece=None,last_piece=None,retry_identity=deferred_keys[j])
            if on_failed_group is None:
                raise quality.QualityError("Deferred retry failed",report,text=part_texts[j])
            _report_terminal(rec)
            retry_failures.remove(deferred_keys[j])
            terminal_count += 1
        performance.count(abnormal=1)

    def defer_hard(i,record):
        with review_coord.gate:
            _sync_manual_local()
            _defer_hard_locked(i,record)

    def _defer_hard_locked(i, record):
        # A row exists only after an actual engine/QC failure, never for
        # unattempted work. Keep each alias's occurrence and exact seed history.
        records = {};diagnostic_links=[]
        todo=[j for j in [i,*aliases.get(i,[])] if not part_ready[j]]
        if not todo:return
        try:
            diagnostic,capture_status=retry_failures.prepare_audio(record.get("piece"),sample_rate,
                record["text"],",".join(record["report"].issues),len(todo))
        except Exception:
            logger.warning("failed-audio diagnostic admission unavailable",exc_info=True)
            diagnostic,capture_status=None,"write_failed"
        for j in todo:
            old = deferred_rows.get(j)
            seeds = list(old["seeds"]) if old is not None else []
            seeds.append(record["seed"])
            row = dict(seeds=seeds,budget=old["budget"] if old else quality.seed_retries(),
                       issues=list(record["report"].issues),metrics=dict(record["report"].metrics),
                       engine_error=record.get("engine_error"),failed_path=record.get("failed_path") or (old or {}).get("failed_path",""),
                       failure_source=record.get("failure_source"),engine_name=engine.name,
                       audio_capture_status=capture_status,
                       approval_context=dict(checkpoint=dict(checkpoints[part_groups[j]].info),
                         key=part_keys[j],reuse_key=reuse_keys[j],slot=variant_slots[j],text=part_texts[j]))
            if record.get("rescue_receipt") is not None:
                row["rescue_required"]=True
                row["rescue"]=dict(record["rescue_receipt"],status="failed")
            chain=(old or {}).get("diagnostic_chain")
            if diagnostic is not None:
                # Each occurrence owns an independent diagnostic chain; the
                # worker links them to one physical PCM file. If later tails
                # separate the aliases, one cannot overwrite another's audio.
                chain=chain or uuid.uuid4().hex
                diagnostic_links.append((chain,len(seeds),record["seed"]))
            if chain:row["diagnostic_chain"]=chain
            if old is None and retry_phase=="first_pass" and record.get("full_budget_recovery"):
                # An actual rolling Graph capacity cap, not the sentence's
                # true generation limit. Defer one earlier engine-rescue
                # behavior to the whole-task tail without spending a new seed.
                row.update(full_budget_recovery_pending=True,full_budget_recovery_attempts=0,
                           full_budget_retry_text=bool(record.get("input_retry_text")))
            elif old is not None and "full_budget_recovery_pending" in old:
                row.update(full_budget_recovery_pending=False,
                           full_budget_recovery_attempts=int(old.get("full_budget_recovery_attempts",0))+
                              int(bool(old.get("full_budget_recovery_pending"))),
                           full_budget_retry_text=bool(old.get("full_budget_retry_text")))
            if qc_retries is not None:
                # The ledger counts all charged attempts. Only failures at
                # the current gate spend that gate's retries.
                mismatch = row["failure_source"] == "sense_voice"
                sense_count = (old or {}).get("sense_failures",0) + int(mismatch)
                qc_count = charged_attempts(row) - sense_count
                row["sense_failures"] = sense_count
                row["budget"] = (qc_count + sense_retries if mismatch else sense_count + qc_retries)
            if record.get("pipeline_stage"):
                # evaluate() has already charged this stage. Admit exactly one tail pass.
                row["budget"] = charged_attempts(row)
                row["sense_failures"] = (old or {}).get("sense_failures",0) + int(record["pipeline_stage"]=="sense")
            records[deferred_keys[j]] = row
            deferred_rows[j] = row
        try:retry_failures.put_many(records)
        except BaseException:
            if diagnostic is not None:retry_failures.audio_capture.cancel(diagnostic)
            raise
        if diagnostic is not None:retry_failures.audio_capture.submit(diagnostic,diagnostic_links)
        # First pass never blocks new text on retry; final report starts at tail.
        if retry_phase == "retry" and exhausted_retry(deferred_rows[todo[0]]):
            report_exhausted(i,deferred_rows[todo[0]])

    _sync_manual_local()
    if retry_failures is not None and retry_phase == "retry":
        exhausted = [i for i in order if exhausted_retry(deferred_rows[i]) and not manually_skipped(i)]
        for i in exhausted:
            report_exhausted(i,deferred_rows[i])
        if exhausted:
            exhausted_set = set(exhausted)
            order = [i for i in order if i not in exhausted_set]
            slot_ends = {}
            for j,i in enumerate(order):
                slot_ends[queue_key(i)] = j+1
            total_batches = 0
            first = 0
            for end in slot_ends.values():
                total_batches += (end-first if rescue_mode(order[first]) else sum(1 for _ in _safe_slots(order[first:end],part_texts,batch_size,engine.name)))
                first = end

    def flush_failures(selected=None,reason="tail",preserve_only=False):
        nonlocal stopped, terminal_count
        pending = list(failures) if selected is None else list(selected)
        if not pending:return
        selection_started=time.perf_counter()
        retry_params = params
        failure_by_index = {int(rec["index"]): rec for rec in pending}

        def record_attempt(indices, seed, elapsed_ms):
            nonlocal window_synth_ms
            window_synth_ms += elapsed_ms
            for i in indices:
                failure_by_index[i]["engine_share_ms"] += elapsed_ms / len(indices)
            remember(indices, seed)
            if retry_failures is not None and retry_phase == "retry":
                retry_failures.attempted += sum(1+len(aliases.get(i,[])) for i in indices)

        failed_now = []
        resolved_seeds={}
        if preserve_only:
            # Under genuine system-RAM pressure, the original candidate is
            # already hard-QC-approved. Keep its recorded seed and do not
            # allocate another GPU output to choose a faster reading.
            resolved={rec["index"]:rec["piece"] for rec in pending if rec["mode"]=="slow"}
            resolved_seeds={rec["index"]:rec["seed"] for rec in pending if rec["mode"]=="slow"}
            retry_stopped=False
        else:
            resolved, _retry_attempts, retry_stopped = _retry_failed_pieces(
                pending,
                engine,
                speed=speed,
                sample_rate=sample_rate,
                params=retry_params,
                on_attempt=record_attempt,
                deferred=failed_now,
                resolved_seeds=resolved_seeds,
                batch_size=batch_size,
                wait_interactive=not interactive_priority,
                should_stop=should_stop,
                on_qc_failure=_report_qc_failure,
                keep_valid_on_stop=retry_failures is not None,
                measure_pipeline=measure_pipeline,
            )
        retry_delivery_started=time.perf_counter()
        if measure_pipeline:
            performance.set_pipeline_phase("producer","quality_delivery")
        terminal_count += sum(1 + len(aliases.get(r["index"], [])) for r in failed_now)
        if on_failed_group is not None:
            for rec in failed_now:
                _report_terminal(rec)
                for alias in aliases.get(rec["index"], []):
                    _report_terminal(dict(rec, index=alias))
        elif failed_now and not terminal:
            terminal.append(failed_now[0])
        retry_part_events: list[tuple[int, int, int, int]] = []
        retry_unit_events: list[tuple[int, int, int, int]] = []
        if retry_stopped and retry_failures is not None:
            for rec in pending:
                if rec.get("mode") == "slow" and rec["index"] not in resolved:
                    resolved[rec["index"]] = rec["piece"]
                    resolved_seeds[rec["index"]] = rec["seed"]
        for part_id, piece in resolved.items():
            rec = failure_by_index[part_id]
            commit_shared(part_id, piece, float(rec.get("engine_share_ms") or 0.0),
                          retry_part_events, retry_unit_events,seed=resolved_seeds.get(part_id))
        if not durable:
            remember(resolved, None)
        selected_indices=set(failure_by_index)
        failures[:]=[rec for rec in failures if rec["index"] not in selected_indices]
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
        if measure_pipeline:
            performance.record_pipeline("retry_result_delivery",
                                        (time.perf_counter()-retry_delivery_started)*1000,
                                        items=len(resolved))
            # These are reason subsets, not additional serial wall time.
            slow_count=sum(rec.get("mode")=="slow" for rec in pending)
            if slow_count:
                performance.record_pipeline("slow_preserve_ram" if preserve_only else "slow_select_"+reason,
                                            (time.perf_counter()-selection_started)*1000,items=slow_count)

    _report_batches()
    qc_queue = quality_pipeline.OrderedQualityQueue() if measure_pipeline and quality_pipeline.enabled() else None
    # All history/dedup/variant decisions were made before either lane starts.
    # GPU scheduling reads only this immutable set/key/seed plan, never the
    # mutable checkpoint, failure, ledger or progress state owned by delivery.
    planned_ready=frozenset(i for i,ready in enumerate(part_ready) if ready)
    planned_queue_keys={i:queue_key(i) for i in order}
    planned_seeds={i:batch_seed(i) for i in order}
    planned_recovery={i:same_seed_recovery(i) for i in order}
    planned_rescue={i:rescue_mode(i) for i in order}
    stream_enabled=bool(defer_soft and retry_phase=="first_pass" and qc_queue is not None
        and engine.name=="qwen3tts" and batch_size>1 and performance.enabled("continuous")
        and performance.enabled("incremental_penalty")
        and refill_windows.cross_window_enabled()
        and callable(getattr(engine,"synthesize_batch_stream",None)))
    # These are original safe planned-batch equivalents, not a count of
    # physical stream/decoder calls. A small completion packet must not
    # round up into an extra batch or inflate the planned total.
    stream_plan_ids={}
    stream_plan_left=[]
    if stream_enabled:
        first=0
        for end in slot_ends.values():
            for planned in _safe_slots(order[first:end],part_texts,batch_size,engine.name):
                index=len(stream_plan_left)
                stream_plan_left.append(len(planned))
                stream_plan_ids.update((i,index) for i in planned)
            first=end

    def report_batch_groups(slot):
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

    def slow_candidate_state():
        return len(failures),sum(int(np.asarray(r["piece"]).nbytes) for r in failures if r.get("piece") is not None)

    def sense_mismatches(outcomes, index):
        if sense_retries is None:
            return set()
        from . import sense_check
        clips = [(j,pcm,sample_rate) for j,pcm,error in outcomes
                 if error is None and not manually_skipped(index(j))]
        heard = sense_check.recognize_many(clips)
        failed = set()
        for j,_,_ in clips:
            if isinstance(heard[j], Exception):
                raise RuntimeError(f"SenseVoice 自检失败，未进入音频质检。{heard[j]}") from heard[j]
            if not sense_check.matches(part_texts[index(j)],heard[j]):
                failed.add(j)
        return failed

    def deliver_window(slot,missing,outcomes,seed,batch_engine_ms,window_stopped):
        # This is the ONLY owner of mutable sentence/alias/manifest/ledger
        # state while the async lane is active. GPU work is never called here.
        nonlocal done_batches,done_parts,window_synth_ms
        _sync_manual_local()
        completed_in_slot=len(outcomes)
        delivery_started=time.perf_counter() if measure_pipeline and missing else None
        quality_ms=0.
        quality_items=0
        if qc_queue:
            report_batch_groups(slot)
        if missing:
            initial_durations_ms = [len(piece)/max(1,sample_rate)*1000 if piece is not None else 0.
                                    for _,piece,_ in outcomes]
            # Failed generation has no audio duration. Allocate a fallback
            # share of measured time so diagnostics don't report zero cost.
            average_ms = (sum(initial_durations_ms)/max(1,sum(d>0 for d in initial_durations_ms))) or 1.
            weights = [d if d>0 else average_ms for d in initial_durations_ms]
            total_batch_audio_ms = sum(weights) or 1.
            window_synth_ms += batch_engine_ms
            batch_unit_events: list[tuple[int, int, int, int]] = []
            batch_part_events: list[tuple[int, int, int, int]] = []
            failed_before = len(failures)
            transcripts = {}
            if pipeline_checks and pipeline_checks.recognize:
                from . import sense_check
                transcripts = sense_check.recognize_many([(j,x,sample_rate) for j,x,err in outcomes
                    if err is None and x is not None and not manually_skipped(missing[j])])
            mismatches = set() if pipeline_checks else sense_mismatches(outcomes, missing.__getitem__)
            for (j, piece, error), dur_ms in zip(outcomes, weights):
                i = missing[j]
                # If user accepted all logical occurrences during engine work,
                # discard this old result; no new diagnostic or publication.
                if manually_skipped(i):continue
                if on_generated and error is None and piece is not None:
                    for k in [i,*aliases.get(i,[])]:
                        if not part_ready[k]:
                            on_generated(part_groups[k],*part_idents[k])
                if retry_failures is not None and retry_phase == "retry":
                    retry_failures.attempted += sum(not part_ready[k] for k in [i,*aliases.get(i,[])])
                    performance.count(retried=1)
                engine_share_ms = batch_engine_ms * dur_ms / total_batch_audio_ms
                performance.count(parts=1)
                t_qc=time.perf_counter()
                mismatch = j in mismatches
                pipeline_stage = None
                chosen_seed = seed
                if pipeline_checks and error is None and (piece is None or not len(piece) or not np.isfinite(piece).all()):
                    error = ValueError("合成未返回有效音频")
                if pipeline_checks and (error is None or deferred_keys[i] in pipeline_checks.pending):
                    todo = [k for k in [i,*aliases.get(i,[])] if not part_ready[k]]
                    sample,report,pipeline_stage = pipeline_checks.evaluate(
                        [deferred_keys[k] for k in todo],[pipeline_location(k) for k in todo],
                        part_texts[i],sample_rate,piece,transcripts.get(j),seed,error)
                    piece,_,chosen_seed = sample
                    mismatch = pipeline_stage == "sense"
                elif mismatch:
                    report = quality.QualityReport(ok=False, issues=["sense_mismatch"])
                elif error is not None:
                    report = _generation_failure_report(error)
                else:
                    report = quality.check_audio(piece, sample_rate, part_texts[i])
                slow_rate = None
                if report.ok and not pipeline_checks:
                    slow_rate = _slow_rate(piece, part_texts[i], sample_rate)
                    if slow_rate is not None and qc_retries is not None:
                        report = quality.QualityReport(ok=False, issues=["slow_speech"],
                                                       metrics=_slow_assessment(slow_rate,report) or {})
                if error is None and not mismatch:
                    quality_ms+=(time.perf_counter()-t_qc)*1000
                    quality_items+=1
                rescue_receipt=None
                if planned_rescue.get(i,False):
                    assert len(missing)==1 and type(seed) is int
                    prior=list(deferred_rows[i]["seeds"])
                    rescue_receipt=dict(mode="isolated_b1",batch_size=1,seed=seed,
                        prior_seeds=prior,attempt=len(prior)+1,full_budget=True)
                    if report.ok:
                        # A successful result is not yet durable. On a process crash
                        # before checkpoint commit, the same reserved seed resumes.
                        with review_coord.gate:
                            _sync_manual_local()
                            updates={}
                            for j in [i,*aliases.get(i,[])]:
                                if part_ready[j]:continue
                                receipt=dict(rescue_receipt,status="hard_pass_pending_commit")
                                row=dict(deferred_rows[j],rescue_required=True,rescue=receipt)
                                deferred_rows[j]=row;updates[deferred_keys[j]]=row
                            if updates:retry_failures.put_many(updates)
                        # No further soft retries after the bounded rescue; the
                        # unchanged hard QC has passed, not a content check.
                        slow_rate=None
                if report.ok and slow_rate is None:
                    commit_shared(i, piece, engine_share_ms, batch_part_events, batch_unit_events,seed=chosen_seed)
                else:
                    performance.count(failed_sec=engine_share_ms / 1000)
                    if mismatch:
                        on_sense_failure()
                    else:
                        _report_qc_failure()
                    record = {
                            "index": i,
                            "seed": seed,
                            "text": part_texts[i],
                            "voice": part_voices[i],
                            "piece": piece,
                            "report": report,
                            "engine_error": str(error) if error is not None else None,
                            "pipeline_stage": pipeline_stage,
                            "failure_source": ("sense_voice" if mismatch else "audio_qc" if error is None else
                                "engine_qc" if isinstance(error,quality.QualityError) else
                                "true_no_eos" if type(error).__name__ in {"GraphIncompleteError","OfficialGenerationIncompleteError"}
                                and hasattr(error,"indices") and not _capacity_recovery_required(error)
                                and type(getattr(error,"limit",None)) is int and error.limit>0 else
                                "unverified_engine"),
                            "failed_path": getattr(error,"failed_path","") if error is not None else "",
                            "engine_share_ms": engine_share_ms,
                            "mode": "slow" if report.ok else "hard",
                            "rate": slow_rate,
                            "full_budget_recovery":_capacity_recovery_required(error),
                            "input_retry_text":i in previous,
                            "rescue_receipt":rescue_receipt,
                        }
                    if retry_failures is not None and not report.ok:
                        defer_hard(i,record)
                    else:
                        if retry_failures is not None and retry_phase == "retry":
                            # A hard failure may now yield a valid but slow
                            # candidate. Keep the old best-candidate policy and
                            # only spend the remaining original hard budget.
                            old = deferred_rows[i]
                            record["seed_history"] = list(old["seeds"])+[seed]
                            record["budget"] = max(0,old["budget"]-charged_attempts(old)+
                                                   int(bool(old.get("full_budget_recovery_pending"))))
                        # A slow candidate with zero remaining retry budget
                        # already passed hard QC; commit it immediately.
                        budget=int(record.get("budget",quality.slow_retries())) if report.ok else 0
                        if report.ok and budget<=0:
                            commit_shared(i,piece,engine_share_ms,batch_part_events,batch_unit_events,seed=seed)
                        elif report.ok and defer_soft:
                            commit_shared(i,piece,engine_share_ms,batch_part_events,batch_unit_events,seed=seed,
                                          soft={"budget":budget,"rate":slow_rate,"assessment":_slow_assessment(slow_rate,report)})
                        else:
                            failures.append(record)
            remember([r["index"] for r in failures[failed_before:]], seed)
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
        _drain_pending()
        done_parts = sum(part_ready)
        if stream_enabled:
            for j,_,_ in outcomes:
                planned=stream_plan_ids.pop(missing[j],None)
                if planned is not None:
                    stream_plan_left[planned]-=1
                    done_batches+=int(stream_plan_left[planned]==0)
        else:
            done_batches += ((completed_in_slot if window_stopped else len(slot)) + batch_size - 1) // batch_size
        _report_batches()
        if progress is not None:
            try:
                progress(done_parts, total_parts)
            except Exception:  # noqa: BLE001
                logger.debug("synth progress callback failed", exc_info=True)
        if delivery_started is not None:
            if quality_items:
                performance.record_pipeline("quality_check",quality_ms,items=quality_items)
            performance.record_pipeline("quality_delivery",(time.perf_counter()-delivery_started)*1000,
                                        items=completed_in_slot)

        slow_parts,slow_bytes=slow_candidate_state()
        # No periodic 16-batch barrier: only a genuinely full compatible
        # retry slot or the retained-PCM memory limit can interrupt normal
        # inference. The final scoped remainder is selected after the tail.
        request=(int(bool(_retry_selection_slot(failures,batch_size,engine.name,params.seed,full_only=True))) |
                 (4 if qc_queue and slow_bytes>=qc_queue.slow_limit else 0))
        return request,slow_parts,slow_bytes

    def flush_slow_candidates(request=0):
        # Only on the GPU producer, after the CPU owner is joined/drained.
        nonlocal stopped
        if should_stop is not None and should_stop():
            stopped=True
        while failures and not stopped:
            slot=_retry_selection_slot(failures,batch_size,engine.name,params.seed,full_only=True)
            if not slot:break
            flush_failures(slot,reason="full")
        limit=qc_queue.slow_limit if qc_queue else quality_pipeline.slow_limit_for_available_ram()
        slow_bytes=slow_candidate_state()[1] if failures else 0
        if failures and not stopped and slow_bytes>=limit:
            # Genuine retained-memory pressure only. Select the fullest
            # compatible seed group(s) to a lower water mark so a few newly
            # slow rows cannot trigger a succession of tiny memory flushes.
            low_water=int(limit*.75)
            while failures and not stopped and slow_candidate_state()[1]>low_water:
                slot=_retry_selection_slot(failures,batch_size,engine.name,params.seed,full_only=False)
                if not slot:break
                jobs=[(rec["text"],rec["voice"]) for rec in slot]
                safe=quality_pipeline.slow_retry_has_ram(jobs,sample_rate,speed,engine.name)
                if not safe:
                    approved=[rec for rec in slot if rec.get("mode")=="slow" and rec["piece"] is not None]
                    if not approved:break
                    flush_failures(approved,reason="memory",preserve_only=True)
                else:
                    flush_failures(slot,reason="memory")
        if qc_queue:
            qc_queue.candidates(*slow_candidate_state())

    def maybe_select_slow():
        if qc_queue:
            qc_queue.reap()
            request=qc_queue.take_slow_request()
            if qc_queue.slow_pressure():request|=4
            if request:
                qc_queue.clear_reservation()
                qc_queue.drain("slow")
                request|=qc_queue.take_slow_request()
                flush_slow_candidates(request)
                return True
        return False

    def stream_text(i):
        return _retry_text(part_texts[i]) if i in previous else part_texts[i]

    def compatible_stream_cohorts(bucket):
        # Leave the proven old adaptive final partial-pack merge untouched.
        # Only longer cohorts justify a new persistent engine session, and
        # only exact resolved voice/style, known seed and safe padded width
        # may share one session. Other rows retain the old path/order.
        minimum=batch_size*(refill_windows.configured_packs()+1)
        budget=_padded_budget(engine.name)
        cohorts={}
        for i in bucket:
            d=part_voices[i].design or {}
            speaker=d.get("speaker")
            if (i in planned_ready or planned_seeds[i] is None or not speaker or
                    budget is not None and len(stream_text(i))*batch_size>budget):
                continue
            v=part_voices[i]
            key=(v.voice_id,v.content_hash,speaker,d.get("instruct") or "",planned_seeds[i],planned_queue_keys[i])
            cohorts.setdefault(key,[]).append(i)
        score=_duration_score if performance.enabled("duration_sort") else len
        return [sorted(ids,key=lambda i:score(stream_text(i)),reverse=True)
                for ids in cohorts.values() if len(ids)>=minimum]

    class StreamJobs(Sequence):
        # The existing planner owns text/voice metadata; no duplicate
        # whole-book prepared token or audio list is given to the engine.
        def __init__(self,ids):self.ids=ids
        def __len__(self):return len(self.ids)
        def __getitem__(self,index):
            if isinstance(index,slice):return [self[k] for k in range(*index.indices(len(self)))]
            i=self.ids[index]
            return stream_text(i),part_voices[i]

    def run_stream_cohort(ids):
        """Deliver immutable result packets from one stable seed/style cohort.

        A model-lock yield for a live request resumes only the unadmitted
        suffix. The old bounded path may take over only that suffix (or an
        explicit pre-admission refusal), never already observed rows.
        """
        nonlocal stopped
        remaining=list(ids)
        consumed=[]
        seed=planned_seeds[ids[0]]
        batch_params=replace(params,seed=seed)
        while remaining:
            if should_stop is not None and should_stop():
                stopped=True;break
            if not interactive_priority and not _wait_for_interactive(should_stop):
                stopped=True;break
            jobs=StreamJobs(remaining)
            _check_engine_texts(text for text,_ in jobs)
            seen={}
            before_any_decode=False
            decode_reservation=None
            requested_interactive=False
            requested_stop=False
            requested_fault=False

            def stop_admission():
                # Fast checks only; never acquire a worker/progress lock in
                # an EOS/refill hot path. The consumer reports its first fault
                # as soon as another decode is preflighted or the queue joins.
                nonlocal requested_interactive,requested_stop,requested_fault
                if should_stop is not None and should_stop():requested_stop=True
                if not interactive_priority and interactive_pending():requested_interactive=True
                if qc_queue.failed is not None:requested_fault=True
                return requested_stop or requested_interactive or requested_fault

            def valid_indices(indices):
                if (not indices or len(indices)>batch_size or len(set(indices))!=len(indices) or
                        any(type(i) is not int or not 0<=i<len(jobs) for i in indices)):
                    raise RuntimeError("invalid cross-window refill result packet indices")

            def before_decode(indices):
                nonlocal before_any_decode,decode_reservation
                indices=tuple(indices)
                valid_indices(indices)
                if decode_reservation is not None:raise RuntimeError("overlapping cross-window PCM reservations")
                before_any_decode=True
                reserve=quality_pipeline.raw_window_reservation([jobs[i] for i in indices],sample_rate,speed,engine.name)
                try:
                    qc_queue.preflight(reserve)
                except BaseException:
                    qc_queue.clear_reservation()
                    raise
                token=object()
                decode_reservation=(token,frozenset(indices))
                performance.set_pipeline_phase("producer","engine_infer")
                def cancel_reservation():
                    nonlocal decode_reservation
                    if decode_reservation is not None and decode_reservation[0] is token:
                        decode_reservation=None
                        qc_queue.clear_reservation()
                return cancel_reservation

            def on_results(rows,elapsed_ms):
                nonlocal decode_reservation
                # Validate and freeze stable occurrence identities *before*
                # passing them to the asynchronous sole QC/ledger owner.
                # First result for an ordinal wins; duplicate delivery is
                # idempotent and a conflicting repeat fails explicitly.
                raw_rows=list(rows)
                if len(raw_rows)>batch_size:
                    raise RuntimeError("cross-window refill result packet exceeds physical batch bound")
                fresh=[];part_ids=[]
                for row in raw_rows:
                    j,piece,error=row
                    if type(j) is not int or not 0<=j<len(jobs):raise RuntimeError("cross-window refill result outside cohort")
                    if (piece is None)==(error is None):raise RuntimeError("cross-window refill result must be PCM or attributable error")
                    signature=(type(error).__name__,str(error)) if error is not None else (None,int(np.asarray(piece).size))
                    if j in seen:
                        if seen[j]!=signature:raise RuntimeError("conflicting duplicate cross-window refill result")
                        continue
                    seen[j]=signature
                    fresh.append((len(fresh),piece,error))
                    part_ids.append(remaining[j])
                pcm_ids={j for j,piece,error in raw_rows if piece is not None}
                packet_ids={j for j,_,_ in raw_rows}
                reserved_ids=decode_reservation[1] if decode_reservation is not None else frozenset()
                # PCM must be reserved *before* decoder allocation, not merely
                # when memory is already consumed. Error-only packets can be
                # sent without a decode; extra attributable errors are allowed.
                if not pcm_ids.issubset(reserved_ids) or not reserved_ids.issubset(packet_ids):
                    raise RuntimeError("cross-window PCM packet does not match its decode reservation")
                if not fresh:
                    decode_reservation=None
                    qc_queue.clear_reservation()
                    qc_queue.released_returned()
                    return
                elapsed=float(elapsed_ms)
                if not np.isfinite(elapsed) or elapsed<0:raise RuntimeError("invalid cross-window refill elapsed time")
                performance.record_pipeline("engine_infer",elapsed,items=len(fresh))
                performance.set_pipeline_phase("producer","qc_dispatch")
                frozen_ids=tuple(part_ids)
                def deliver(packet,slot=frozen_ids,elapsed=elapsed):
                    return deliver_window(slot,slot,packet,seed,elapsed,False)
                try:
                    qc_queue.submit(fresh,deliver)
                finally:
                    # The engine owns this packet only until this callback
                    # returns; the worker owns its independent read-only copy.
                    decode_reservation=None
                    qc_queue.clear_reservation()
                    qc_queue.released_returned()
                performance.set_pipeline_phase("producer","engine_infer")

            performance.set_pipeline_phase("producer","engine_infer")
            try:
                result=engine.synthesize_batch_stream(jobs,speed=speed,sample_rate=sample_rate,
                    sampling=batch_params,batch_size=batch_size,
                    should_stop_admission=stop_admission,before_decode=before_decode,on_results=on_results)
            except refill_windows.StreamUnavailable:
                if seen or before_any_decode:
                    raise RuntimeError("late cross-window refill refusal must not replay observed work")
                # Contract permits this only before admitting the first row.
                break
            finally:
                decode_reservation=None
                qc_queue.clear_reservation()
                qc_queue.released_returned()
                performance.set_pipeline_phase("producer","qc_dispatch")
            admitted=getattr(result,"admitted",None);emitted=getattr(result,"emitted",None)
            interrupted=getattr(result,"interrupted",None)
            if (type(admitted) is not int or type(emitted) is not int or type(interrupted) is not bool or
                    not 0<=admitted<=len(remaining) or emitted!=admitted or
                    len(seen)!=admitted or any(j<0 or j>=admitted for j in seen) or
                    not interrupted and admitted!=len(remaining)):
                raise RuntimeError("cross-window refill did not return the exact admitted ordinal prefix")
            consumed.extend(remaining[:admitted])
            remaining=remaining[admitted:]
            if requested_fault or qc_queue.failed is not None:
                qc_queue.drain("capacity")
                raise RuntimeError("cross-window refill delivery failed; resume durable checkpoints")
            if requested_stop or should_stop is not None and should_stop():
                stopped=True;break
            if interrupted and requested_interactive:
                # The engine lock is now free. Do not capture/load another
                # cohort or admit another slot until live playback yields.
                continue
            if interrupted:
                # A later real prompt/VRAM admission limit is not permission
                # to replay the admitted prefix. Old path gets the remainder.
                break
        return consumed

    start=0
    attempted_stream_buckets=set()
    rejected_tail_starts=set()
    with qc_queue if qc_queue else nullcontext():
        while start<len(order):
            if should_stop is not None and should_stop():
                stopped=True
                break
            maybe_select_slow()
            if stopped:
                break
            bucket_key=planned_queue_keys[order[start]] if qc_queue else queue_key(order[start])
            end = slot_ends[bucket_key]
            if stream_enabled and bucket_key not in attempted_stream_buckets:
                attempted_stream_buckets.add(bucket_key)
                bucket=order[start:end]
                consumed=set()
                for cohort in compatible_stream_cohorts(bucket):
                    consumed.update(run_stream_cohort(cohort))
                    if stopped:break
                if stopped:break
                if consumed:
                    # Keep the same length/seed-bucket end so the bounded old
                    # scheduler receives exactly those leaders not admitted
                    # by any streamed cohort, in their prior relative order.
                    order[start:end]=[i for i in bucket if i in consumed]+[i for i in bucket if i not in consumed]
                    start+=len(consumed)
                    if start==end:continue
            slot = _safe_slot(order, start, part_texts, batch_size, engine.name)
            slot = slot[:end-start]
            if planned_rescue.get(slot[0],False):slot=slot[:1]
            adaptive_tail = None
            if (not planned_rescue.get(slot[0],False) and len(slot) == batch_size and engine.name == "qwen3tts" and batch_size > 1
                    and not planned_recovery.get(slot[0],False)
                    and performance.enabled("continuous") and performance.enabled("incremental_penalty")):
                max_packs = refill_windows.configured_packs()
                remaining = end - start
                budget = _padded_budget(engine.name)
                def eligible(queued):
                    return (len(queued)>batch_size
                        and (budget is None or max(len(part_texts[i]) for i in queued)*batch_size <= budget)
                        and all((i not in planned_ready if qc_queue else not part_ready[i]) and
                                (part_voices[i].design or {}).get("speaker") for i in queued))
                # Only the last underfilled remainder of the existing compatible
                # seed/config bucket, never earlier windows or unknown RAM.
                plan = refill_windows.candidate(remaining,batch_size,max_packs)
                if (plan is not None and qc_queue and start not in rejected_tail_starts
                        and planned_seeds[order[start]] is not None):
                    queued=order[start:end]
                    if eligible(queued) and refill_windows.compatible_voices(part_voices[i] for i in queued):
                        proposed=[(_retry_text(part_texts[i]) if i in previous or
                                   retry_failures is not None and retry_phase=="retry" else part_texts[i],
                                   part_voices[i]) for i in queued]
                        estimate=quality_pipeline.raw_window_reservation(proposed,sample_rate,speed,engine.name)
                        if quality_pipeline.adaptive_tail_ram_ok(estimate):
                            slot=queued
                            adaptive_tail=plan
                            performance.count(refill_tail_merge_requested=1)
                        else:
                            performance.count(refill_tail_merge_ram_rejected=1)
                if adaptive_tail is None:
                    # Preserve the original configured window when no merge is safe.
                    for packs in range(min(max_packs, (remaining + batch_size - 1)//batch_size), 1, -1):
                        queued = order[start:min(end, start + packs * batch_size)]
                        if eligible(queued):
                            slot = queued
                            break
            if not qc_queue:
                report_batch_groups(slot)
            missing=[i for i in slot if not manually_skipped(i) and
                     (i not in planned_ready if qc_queue else any(not part_ready[j] for j in [i,*aliases.get(i,[])]))]
            if missing:
                if not interactive_priority and not _wait_for_interactive(should_stop):
                    stopped=True
                    break
                recovery_mode=planned_recovery.get(missing[0],False)
                # Same-seed official recovery preserves the exact original
                # engine input rather than applying the normal retry text
                # transformation a second time.
                def engine_text(i):
                    use_retry=(bool(deferred_rows[i].get("full_budget_retry_text")) if recovery_mode else
                               i in previous or retry_failures is not None and retry_phase=="retry")
                    return _retry_text(part_texts[i]) if use_retry else part_texts[i]
                group_jobs=[(engine_text(i),part_voices[i]) for i in missing]
                _check_engine_texts([text for text,_ in group_jobs])
                batch_params=replace(params,seed=planned_seeds[missing[0]] if qc_queue else batch_seed(missing[0]))
                if qc_queue:
                    reserved=quality_pipeline.raw_window_reservation(group_jobs,sample_rate,speed,engine.name)
                    try:
                        if adaptive_tail is not None and not quality_pipeline.adaptive_tail_ram_ok(reserved):
                            raise quality_pipeline.InsufficientWindowRAM("adaptive tail RAM headroom unavailable")
                        qc_queue.preflight(reserved)
                        if maybe_select_slow():
                            qc_queue.preflight(reserved)
                        if adaptive_tail is not None and not quality_pipeline.adaptive_tail_ram_ok(reserved):
                            raise quality_pipeline.InsufficientWindowRAM("adaptive tail RAM headroom unavailable")
                    except quality_pipeline.InsufficientWindowRAM:
                        if adaptive_tail is None:
                            raise
                        qc_queue.clear_reservation()
                        rejected_tail_starts.add(start)
                        performance.count(refill_tail_merge_ram_rejected=1)
                        continue
                    if stopped or (should_stop is not None and should_stop()):
                        stopped=True
                        break
                t0=time.perf_counter()
                performance.set_pipeline_phase("producer","engine_infer" if measure_pipeline else "engine_qc")
                try:
                    admission=(refill_windows.force_full_budget() if recovery_mode or planned_rescue.get(missing[0],False) else
                               refill_windows.approve(adaptive_tail) if adaptive_tail is not None else nullcontext())
                    with admission:
                        outcomes,isolated_stop=_generate_isolated(engine,group_jobs,speed=speed,sample_rate=sample_rate,
                            sampling=batch_params,batch_size=1 if planned_rescue.get(missing[0],False) else batch_size,should_stop=should_stop)
                except refill_windows.AdaptiveTailBudgetExceeded:
                    if adaptive_tail is None:
                        raise
                    # A pre-generation admission refusal, never a quality retry.
                    # No outcomes/PCM from this attempt; preserve the old seed and
                    # restart at the same original start index and stop boundary.
                    qc_queue.clear_reservation()
                    rejected_tail_starts.add(start)
                    performance.count(refill_tail_merge_graph_rejected=1)
                    if measure_pipeline:
                        performance.record_pipeline("tail_merge_reject_wall",(time.perf_counter()-t0)*1000,
                                                   items=len(group_jobs))
                    performance.set_pipeline_phase("producer","qc_dispatch")
                    continue
                except BaseException:
                    if qc_queue:
                        qc_queue.clear_reservation()
                        performance.set_pipeline_phase("producer","qc_dispatch")
                    raise
                batch_engine_ms=(time.perf_counter()-t0)*1000
                stopped=stopped or isolated_stop
                if measure_pipeline:
                    performance.record_pipeline("engine_infer",batch_engine_ms,items=len(outcomes))
                    performance.set_pipeline_phase("producer","qc_dispatch" if qc_queue else "quality_delivery")
                if qc_queue:
                    # Freeze per-window identities here; no closure reads the
                    # next loop's seed, slot or stop flag.
                    def deliver(rows,slot=tuple(slot),missing=tuple(missing),seed=batch_params.seed,
                                elapsed=batch_engine_ms,window_stopped=isolated_stop):
                        return deliver_window(slot,missing,rows,seed,elapsed,window_stopped)
                    try:
                        if outcomes:qc_queue.submit(outcomes,deliver)
                        else:qc_queue.clear_reservation()
                    finally:
                        # No GPU view remains available for reuse by the engine.
                        del outcomes
                        qc_queue.released_returned()
                else:
                    deliver_window(slot,missing,outcomes,batch_params.seed,batch_engine_ms,isolated_stop)
                    flush_slow_candidates()
            else:
                # In async mode leaders were fixed after cache lookup; a
                # missing-free slot is impossible. Legacy callers may skip.
                if qc_queue:
                    if not all(manually_skipped(i) for i in slot):
                        raise RuntimeError("unexpected empty asynchronous inference slot")
                    # All were accepted since planning. No GPU admission.
                    qc_queue.drain("drain")
                deliver_window(slot,missing,[],None,0.,False)
                flush_slow_candidates()
            start+=len(slot)
            if stopped:
                break
    def select_durable_soft_tail():
        """The whole-book first phase never calls this. Retry only actual
        accepted candidates in the scoped tail, grouping exact compatible
        occurrences by next seed and keeping the best encoded reference.
        """
        nonlocal stopped,window_synth_ms
        while not stopped:
            _sync_manual_local()
            if should_stop is not None and should_stop():
                stopped=True
                break
            by_alias={}
            for i,pm in soft_rows.items():
                if i not in selected_parts:continue
                alias_key=(reuse_keys[i],variant_slots[i],pm["asset_id"],pm["soft_base_seed"],
                           pm["soft_attempts"],pm["soft_budget"],pm["soft_best_rate"])
                if not variant_limit:alias_key=(i,*alias_key)
                by_alias.setdefault(alias_key,[]).append(i)
            if not by_alias:break
            by_seed={}
            for members in by_alias.values():
                i=members[0];pm=soft_rows[i];base=pm["soft_base_seed"]
                seed=None if base is None else (int(base)+pm["soft_attempts"]+1)%(2**32)
                by_seed.setdefault(seed,[]).append(members)
            for seed,member_groups in by_seed.items():
                texts=[part_texts[members[0]] for members in member_groups]
                for slot in _safe_slots(list(range(len(member_groups))),texts,batch_size,engine.name):
                    if should_stop is not None and should_stop():
                        stopped=True;break
                    if not interactive_priority and not _wait_for_interactive(should_stop):
                        stopped=True;break
                    _sync_manual_local()
                    chosen=[[i for i in member_groups[k] if i in soft_rows] for k in slot]
                    chosen=[m for m in chosen if m]
                    if not chosen:continue
                    jobs=[(_retry_text(part_texts[m[0]]),part_voices[m[0]]) for m in chosen]
                    _check_engine_texts([text for text,_ in jobs])
                    if not quality_pipeline.slow_retry_has_ram(jobs,sample_rate,speed,engine.name):
                        # Retain every accepted encoded candidate and marker
                        # rather than risk another GPU output in low CPU RAM.
                        raise MemoryError("CPU RAM insufficient for durable slow-quality tail selection; accepted candidates preserved")
                    tick=time.perf_counter()
                    if measure_pipeline:performance.set_pipeline_phase("producer","engine_infer")
                    outcomes,isolated_stop=_generate_isolated(engine,jobs,speed=speed,sample_rate=sample_rate,
                        sampling=replace(params,seed=seed),batch_size=batch_size,should_stop=should_stop)
                    elapsed=(time.perf_counter()-tick)*1000
                    window_synth_ms+=elapsed
                    if measure_pipeline:
                        performance.record_pipeline("engine_infer",elapsed,items=len(outcomes))
                        performance.record_pipeline("soft_tail_attempt",elapsed,items=len(outcomes))
                        performance.set_pipeline_phase("producer","quality_delivery")
                    delivery_tick=time.perf_counter();qc_ms=0.;qc_items=0
                    # Prefer actual returned duration, or the last accepted
                    # duration when a terminal engine error returned no audio.
                    durations=[len(piece) if piece is not None else soft_rows[chosen[j][0]]["count"]
                               for j,piece,_ in outcomes]
                    total=max(1,sum(durations))
                    part_events=[];unit_events=[];finalized=0;replaced=0
                    mismatches = sense_mismatches(outcomes, lambda j: chosen[j][0])
                    for (j,piece,error),dur in zip(outcomes,durations):
                        members=chosen[j];leader=members[0];meta=soft_rows[leader]
                        if meta["soft_attempts"]==0:performance.count(retried=1)
                        rate=None;fast=False;assessment=None
                        if j in mismatches:
                            on_sense_failure()
                            report=quality.QualityReport(ok=False,issues=["sense_mismatch"])
                        elif error is None:
                            t_qc=time.perf_counter()
                            report=quality.check_audio(piece,sample_rate,part_texts[leader])
                            if report.ok:
                                rate=quality.speech_rate_sec_per_char(piece,sample_rate,part_texts[leader])
                                slow_check=_slow_rate(piece,part_texts[leader],sample_rate)
                                fast=slow_check is None
                                if slow_check is not None:assessment=_slow_assessment(slow_check,report)
                            qc_ms+=(time.perf_counter()-t_qc)*1000;qc_items+=1
                        else:
                            report=_generation_failure_report(error)
                        if j not in mismatches and (not report.ok or not fast):_report_qc_failure()
                        pool=checkpoints[part_groups[leader]].pool
                        if any(checkpoints[part_groups[i]].pool is not pool for i in members):
                            raise RuntimeError("slow retry alias crosses independent asset pool")
                        local={soft_time_key(i):i for i in members}
                        requests={identity:dict(checkpoint=checkpoints[part_groups[i]].info,
                            ident=part_idents[i],meta=soft_rows[i]) for identity,i in local.items()}
                        family=None
                        if defer_soft and variant_limit:
                            family=soft_family_key(checkpoints[part_groups[leader]].info,meta,pool.db_path)
                            # Tail text windows remain bounded. Only metadata of
                            # exact aliases already admitted to this same task
                            # crosses windows; one actual physical trial can
                            # atomically settle all of their pending refs.
                            for identity,req in retry_failures.soft_members.get(family,{}).items():
                                requests.setdefault(identity,req)
                        updated,improved=pool.advance_slow(list(requests.values()),seed,
                            pcm=piece if report.ok and rate is not None else None,rate=rate,fast=fast,assessment=assessment)
                        if family is not None:retry_failures.soft_members.pop(family,None)
                        if retry_failures is not None:
                            retry_failures.soft_attempted+=sum(not r.get("manual_approved") for r in updated)
                        if improved:replaced+=sum(not r.get("manual_approved") for r in updated)
                        for (time_key,req),saved in zip(requests.items(),updated):
                            i=local.get(time_key)
                            if i==leader:
                                soft_engine_times[time_key]=soft_engine_times.get(time_key,0.)+elapsed*dur/total
                            if saved["soft_pending"]:
                                if i is not None:soft_rows[i]=saved
                                if family is not None:
                                    next_family=soft_family_key(req["checkpoint"],saved,pool.db_path)
                                    retry_failures.soft_members.setdefault(next_family,{})[time_key]=dict(req,meta=saved)
                                continue
                            if retry_failures is not None:
                                retry_failures.soft_pending_ids.discard(time_key)
                                if not saved.get("manual_approved"):retry_failures.soft_finalized+=1
                            if not saved.get("manual_approved"):finalized+=1
                            if i is None:
                                retry_failures.soft_finalized_unreported.add(time_key)
                                continue
                            soft_rows.pop(i)
                            event,unit_event=_commit_part(i,None,soft_engine_times.pop(time_key,0.),pending_meta=saved)
                            part_events.append(event)
                            if unit_event:unit_events.append(unit_event)
                    _report_parts(part_events);_report_units(unit_events)
                    if retry_failures is not None and outcomes and retry_failures.on_change is not None:
                        retry_failures.on_change()
                    if measure_pipeline:
                        if qc_items:performance.record_pipeline("quality_check",qc_ms,items=qc_items)
                        performance.record_pipeline("quality_delivery",(time.perf_counter()-delivery_tick)*1000,items=len(outcomes))
                        if finalized:performance.record_pipeline("soft_tail_finalized",0,items=finalized)
                        if replaced:performance.record_pipeline("soft_tail_replaced",0,items=replaced)
                    stopped=stopped or isolated_stop
                    if stopped:break
                if stopped:break

    # Context exit joins all already-produced QC windows before selecting
    # retries, reporting stop, or closing the durable checkpoint encoder.
    if should_stop is not None and should_stop():
        stopped=True
    if failures and not stopped:
        flush_failures()
    elif failures and retry_failures is not None:
        # Generation isolation may stop midway through the physical window.
        # Retain every already completed and hard-QC-approved slow candidate
        # rather than making a later resume regenerate it.
        part_events,unit_events=[],[]
        for rec in failures:
            if rec["mode"] == "slow":
                commit_shared(rec["index"],rec["piece"],rec["engine_share_ms"],
                              part_events,unit_events,seed=rec["seed"])
        _report_parts(part_events)
        _report_units(unit_events)
        failures.clear()
    if qc_queue:
        qc_queue.candidates(*slow_candidate_state())
    _drain_pending(all=True)
    _sync_manual_local()
    if soft_rows and not stopped and (retry_phase=="retry" or retry_failures is None) and not cache_only:
        select_durable_soft_tail()
    if durable and on_stats is not None:
        try:
            on_stats(done_sentences,done_chars,int(round(window_synth_ms)),int(round(window_audio_ms)))
        except Exception:
            logger.debug("synth final durable stats failed",exc_info=True)
    if durable and progress is not None:
        try:
            progress(sum(part_ready),total_parts)
        except Exception:
            logger.debug("synth final durable progress failed",exc_info=True)
    performance.pending(0)
    for handle in chunk_files.values():
        try:
            handle.close()
        except OSError:
            pass
    chunk_files.clear()
    if rejected and on_failed_group is not None:
        if retry_failures is None or retry_phase != "retry":
            _report_rejected()
    elif rejected and not stopped:
        raise ValueError(_rejection_message())
    if terminal and not stopped:
        rec = terminal[0]
        if rec["first_piece"] is None or rec["last_piece"] is None:
            raise quality.QualityError(f"合成失败：{rec.get('engine_error') or rec['last_report'].issues}",
                                       rec["last_report"],text=rec["text"],failed_path=rec.get("failed_path",""))
        _raise_quality_failure(
            rec["text"], rec["voice"], engine, speed, sample_rate, params,
            reports=rec["reports"], seeds=rec["seeds"], first_piece=rec["first_piece"],
            last_piece=rec["last_piece"], last_report=rec["last_report"],
        )
    _sync_manual_local()
    pending_groups = sorted(({part_groups[i] for i,key in deferred_keys.items()
                              if key in retry_failures.rows} |
                             {part_groups[i] for i in soft_rows if i in selected_parts})
                            if retry_failures is not None else set())
    return {"stopped": stopped, "parts": sum(part_ready), "groups": len(groups),
            "failed": terminal_count + len(selected_rejections()) + len(empty_live_groups) + len(assembly_failed_groups),
            "retry_pending_groups":pending_groups, **_retry_result()}
