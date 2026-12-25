"""合成输出后置质检：时长、重复度、静音 / 宽带噪声。

这些检查发生在写入缓存或朗读语料之前。阈值都可由环境变量覆盖，默认值按
24 kHz 中文 TTS 的经验区间设置；任何异常都返回具体原因，调用方把未通过的
片段攒起来，等正常片段首轮完成后按批从 seed+1 开始换种子重试，仍无法得到
合格音频则不得入库。
"""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from ..platform import audio as audio_util
from ..platform import paths


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except ValueError:
        return float(default)


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(os.environ.get(name, str(default))))
    except ValueError:
        return int(default)


def seed_retries() -> int:
    """硬质检失败后，换 seed 兜底重试的次数（从 seed+1 开始；0 关闭兜底）。"""
    return max(0, min(10, _env_int("NOVEL_TTS_QC_SEED_RETRIES", 2)))


@dataclass
class QualityReport:
    ok: bool = True
    issues: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "issues": list(self.issues), "metrics": dict(self.metrics)}


class QualityError(RuntimeError):
    def __init__(self, message: str, report: QualityReport, text: str = "", failed_path: str = ""):
        super().__init__(message)
        self.report = report
        self.text = text
        self.failed_path = failed_path


def spoken_units(text: str) -> int:
    """按“可发声字符”计长度：中文 1 字 = 1，英文/数字每个字母数字 = 1。"""
    return sum(1 for ch in (text or "") if ch.isalnum())


_LONG_PAUSE_RE = re.compile(r"(?:—+|–+|―+|~+|～+|-{2,}|…+|\.{3,})")
_SHORT_PAUSE_RE = re.compile(r"[，,、；;：:]")


def pause_allowance_sec(text: str) -> float:
    """按标点给“最长时长”加宽限：破折号/省略号会自然拖长，逗号顿号等是小停顿。

    只放宽 duration_too_long 判定；重复循环、边缘静音、噪声和 >90s runaway 照常拦截。
    """
    t = text or ""
    long_weight = _env_float("NOVEL_TTS_QC_LONG_PAUSE_SEC", 0.8)
    short_weight = _env_float("NOVEL_TTS_QC_SHORT_PAUSE_SEC", 0.25)
    return (
        len(_LONG_PAUSE_RE.findall(t)) * long_weight
        + len(_SHORT_PAUSE_RE.findall(t)) * short_weight
    )


def slow_retries() -> int:
    """语速偏慢时额外换 seed 重试的次数（0 关闭）。"""
    return max(0, min(5, _env_int("NOVEL_TTS_QC_SLOW_RETRIES", 2)))


def slow_min_units() -> int:
    """只对足够长的片段检查“整体语速偏慢”。

    对白/旁白分段后，长句会被切成更短的片段；阈值从 30 降到 8，避免
    “长句整体偏慢”检查因拆分而失效（短句仍有最小长度门槛保护）。
    """
    return max(1, _env_int("NOVEL_TTS_QC_SLOW_MIN_UNITS", 8))


def slow_sec_per_char() -> float:
    """长片段超过这个“总时长 / 可发声字数”就认为明显偏慢（默认 0.4 秒/字）。"""
    return max(0.05, _env_float("NOVEL_TTS_QC_SLOW_SEC_PER_CHAR", 0.4))


def speech_rate_sec_per_char(
    data: np.ndarray,
    sample_rate: int,
    text: str,
) -> float | None:
    """返回长片段的总时长/可发声字数；短片段或带显式长停顿标点时返回 None。

    这类偏慢不是质量硬失败（音频仍然清晰可听），由合成层换 seed 取更快的
    版本；带省略号/破折号的文本本来就允许拉长停顿，不参与该检查。
    """
    if not text or _LONG_PAUSE_RE.search(text):
        return None
    units = spoken_units(text)
    if units < slow_min_units():
        return None
    samples = len(np.asarray(data).reshape(-1))
    if samples <= 0:
        return None
    return samples / max(1, int(sample_rate)) / units


def is_slow_speech(
    data: np.ndarray,
    sample_rate: int,
    text: str,
) -> bool:
    rate = speech_rate_sec_per_char(data, sample_rate, text)
    return rate is not None and rate > slow_sec_per_char()


def _frame_features(
    data: np.ndarray,
    sample_rate: int,
    *,
    frame_sec: float = 0.08,
    hop_sec: float = 0.04,
):
    """返回 (帧 RMS, 特征矩阵, 帧时间轴)；特征矩阵的列为无量纲语音特征。"""
    frame = max(64, int(frame_sec * sample_rate))
    hop = max(16, int(hop_sec * sample_rate))
    if len(data) < frame:
        data = np.pad(data, (0, frame - len(data)))
    frames = np.lib.stride_tricks.sliding_window_view(data, frame)[::hop]
    if not len(frames):
        return (
            np.zeros(0, dtype=np.float64),
            np.zeros((0, 4), dtype=np.float64),
            np.zeros(0, dtype=np.float64),
        )
    rms = np.sqrt(np.mean(np.square(frames, dtype=np.float64), axis=1) + 1e-20)
    # 过零率：对语音的浊音/清音比较稳定
    signs = np.signbit(frames)
    zcr = np.mean(signs[:, 1:] != signs[:, :-1], axis=1)
    # 80 ms 帧的频谱形状：谱质心、谱平坦度、两段频带能量比
    window = np.hanning(frame)
    spec = np.abs(np.fft.rfft(frames * window, axis=1)) + 1e-20
    freqs = np.fft.rfftfreq(frame, d=1.0 / sample_rate)
    energy = np.sum(spec, axis=1) + 1e-20
    centroid = np.sum(spec * freqs, axis=1) / energy / max(1.0, sample_rate / 2.0)
    flatness = np.exp(np.mean(np.log(spec), axis=1)) / np.mean(spec, axis=1)
    low = np.sum(spec[:, freqs < 2000.0], axis=1) / energy
    high = np.sum(spec[:, freqs >= 4000.0], axis=1) / energy
    features = np.column_stack(
        [np.log10(rms + 1e-8), zcr, centroid, flatness, low - high]
    )
    times = (np.arange(len(frames)) * hop + frame / 2.0) / sample_rate
    return rms, features, times


def _repetitive_span(
    data: np.ndarray,
    sample_rate: int,
    *,
    min_span_sec: float,
    min_lag_sec: float = 0.20,
    max_lag_sec: float = 2.50,
    frame_features=None,
) -> dict[str, Any]:
    """检测是否存在持续 > min_span_sec 的重复片段（重复吸引子 / 拖尾）。"""
    hop_sec = 0.04
    rms, features, _times = (frame_features if frame_features is not None else
                              _frame_features(data, sample_rate, hop_sec=hop_sec))
    n = len(features)
    if n < 8:
        return {"detected": False, "span_sec": 0.0, "lag_sec": 0.0}
    # 只分析有声部分；静音不能算“重复语音”
    active = rms > 10 ** (-50.0 / 20.0)
    if int(np.sum(active)) < 8:
        return {"detected": False, "span_sec": 0.0, "lag_sec": 0.0}
    feat = features.astype(np.float64)
    mean = np.mean(feat[active], axis=0)
    std = np.std(feat[active], axis=0)
    std[std < 1e-8] = 1.0
    feat = (feat - mean) / std
    # 去掉能量维度: 重复吸引子的判据是“语音内容重复”，而不是整体一样响
    feat = feat[:, 1:]
    lag_min = max(1, int(round(min_lag_sec / hop_sec)))
    lag_max = max(lag_min, int(round(max_lag_sec / hop_sec)))
    need = max(2, int(round(min_span_sec / hop_sec)))
    threshold = _env_float("NOVEL_TTS_QC_REPEAT_THRESHOLD", 0.06)
    best_span = 0
    best_lag = 0
    for lag in range(lag_min, min(lag_max, n - 1) + 1):
        pair_active = active[lag:] & active[:-lag]
        if int(np.sum(pair_active)) < need:
            continue
        dist = np.mean(np.square(feat[lag:] - feat[:-lag]), axis=1)
        dist = np.where(pair_active, dist, np.inf)
        good = dist < threshold
        # 最长连续 True
        # Boundaries of False runs; virtual False at both ends. This
        # computes exactly the same longest contiguous True run without a
        # Python loop over every audio frame for every candidate lag.
        breaks = np.flatnonzero(~good)
        if not breaks.size:
            longest = len(good)
        else:
            longest = max(int(breaks[0]), len(good)-1-int(breaks[-1]),
                          int(np.max(np.diff(breaks), initial=1))-1)
        if longest > best_span:
            best_span = longest
            best_lag = lag
    span_sec = best_span * hop_sec
    return {
        "detected": best_span >= need,
        "span_sec": round(span_sec, 3),
        "lag_sec": round(best_lag * hop_sec, 3),
    }


def check_audio(
    data: np.ndarray,
    sample_rate: int,
    text: str,
    *,
    check_duration: bool = True,
    check_repetition: bool = True,
    check_edges: bool = True,
) -> QualityReport:
    """对单句合成音频做质检；不通过时报告具体 issue。"""
    report = QualityReport()
    data = np.asarray(data, dtype=np.float32).reshape(-1)
    units = spoken_units(text)
    duration_sec = len(data) / max(1, int(sample_rate))
    peak = float(np.max(np.abs(data))) if data.size else 0.0
    metrics: dict[str, Any] = {
        "duration_sec": round(duration_sec, 3),
        "spoken_units": units,
        "peak_dbfs": round(20 * math.log10(max(peak, 1e-9)), 2),
    }
    report.metrics = metrics
    if data.size == 0:
        report.ok = False
        report.issues.append("empty_audio")
        return report

    if check_duration and units > 0:
        sec_per_char = duration_sec / units
        min_ratio = _env_float("NOVEL_TTS_QC_MIN_SEC_PER_CHAR", 0.08)
        max_ratio = _env_float("NOVEL_TTS_QC_MAX_SEC_PER_CHAR", 0.75)
        # 很短的片段（如“显然，”）只有 2 个有效字，收尾停顿 / 语气拖长很容易让
        # “秒/字”超过长句阈值；给它一个绝对时长宽限，避免把正常短句误判为 runaway。
        short_grace = _env_float("NOVEL_TTS_QC_SHORT_GRACE_SEC", 2.5)
        # 破折号 / 省略号等停顿标记会被 TTS 真实地拉长（如“如——朕——亲——临！”
        # 4 个有效字、3 个破折号停顿，正常就有 3.2~3.8 秒），按标点加宽限。
        pause_allowance = pause_allowance_sec(text)
        max_allowed_sec = max(max_ratio * units + pause_allowance, short_grace)
        metrics["sec_per_char"] = round(sec_per_char, 4)
        metrics["min_sec_per_char"] = min_ratio
        metrics["max_sec_per_char"] = max_ratio
        metrics["pause_allowance_sec"] = round(pause_allowance, 3)
        metrics["max_allowed_sec"] = round(max_allowed_sec, 3)
        if sec_per_char < min_ratio:
            report.ok = False
            report.issues.append("duration_too_short")
        elif duration_sec > max_allowed_sec:
            report.ok = False
            report.issues.append("duration_too_long")
        elif duration_sec > 90.0:
            # 单句超过 90 秒几乎一定是 runaway / KV 溢出，即使字数很多也不正常
            report.ok = False
            report.issues.append("duration_runaway")

    # Repetition and edge/noise detection use identical 80 ms / 40 ms
    # frames and read (not mutate) these features. Compute the FFT only once.
    frame_features = _frame_features(data, sample_rate) if check_repetition or check_edges else None
    if check_repetition:
        rep = _repetitive_span(
            data,
            sample_rate,
            min_span_sec=_env_float("NOVEL_TTS_QC_REPEAT_MIN_SEC", 2.0),
            frame_features=frame_features,
        )
        metrics["repetition"] = rep
        if rep["detected"]:
            report.ok = False
            report.issues.append("repetition_loop")

    if check_edges:
        rms, _features, _times = frame_features
        silence_db = _env_float("NOVEL_TTS_QC_SILENCE_DB", -50.0)
        silent = rms < 10 ** (silence_db / 20.0)
        edge_silence = _edge_true_run(silent)
        max_edge_silence = _env_float("NOVEL_TTS_QC_MAX_EDGE_SILENCE_SEC", 2.0)
        edge_silence_sec = edge_silence * 0.04
        metrics["edge_silence_sec"] = round(edge_silence_sec, 3)
        if edge_silence_sec > max_edge_silence:
            report.ok = False
            report.issues.append("edge_silence_too_long")

        # 宽带噪声：高谱平坦度且有声的帧占比过高。真实 TTS 语音通常远低于 0.5。
        active = rms > 10 ** (-45.0 / 20.0)
        if int(np.sum(active)) >= 8:
            flatness = _features[:, 3]
            noisy = active & (flatness > _env_float("NOVEL_TTS_QC_NOISE_FLATNESS", 0.72))
            ratio = float(np.mean(noisy[active]))
            metrics["noise_ratio"] = round(ratio, 3)
            if ratio > _env_float("NOVEL_TTS_QC_MAX_NOISE_RATIO", 0.55):
                report.ok = False
                report.issues.append("broadband_noise")
    return report


def _edge_true_run(flags: np.ndarray) -> int:
    """开头或结尾连续 True 的最大帧数。"""
    if not len(flags):
        return 0
    start = 0
    while start < len(flags) and flags[start]:
        start += 1
    end = 0
    i = len(flags) - 1
    while i >= 0 and flags[i]:
        end += 1
        i -= 1
    return int(max(start, end))


def record_failed_audio(
    data: np.ndarray,
    sample_rate: int,
    text: str,
    *,
    reason: str = "",
    metadata: dict[str, Any] | None = None,
) -> Path:
    """质检最终失败时把原始音频与原因落盘，方便人工排查（不进入 ready 缓存）。"""
    root = paths.data_dir() / "logs" / "tts-failed"
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    stem = f"{stamp}"
    wav_path = root / f"{stem}.wav"
    try:
        wav_path.write_bytes(audio_util.to_wav_bytes(data, sample_rate))
    except Exception:
        wav_path = root / f"{stem}.failure.wav"
        # 极端情况下仍保留元数据即可
    payload = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "text": text,
        "reason": reason,
        "sample_rate": int(sample_rate),
        "audio_path": str(wav_path),
        "metadata": metadata or {},
    }
    try:
        (root / f"{stem}.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError:
        pass
    return wav_path
