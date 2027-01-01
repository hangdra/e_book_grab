"""参考音频质检：时长、削波、静音比、信噪比、推荐切片、波形。"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np

from ..platform import audio
from ..assets.model import QualityReport

MIN_DURATION = 2.5
MAX_DURATION = 15.0
MAX_SILENCE_RATIO = 0.55
MIN_SNR_DB = 10.0
PEAK_CEIL_DBFS = -0.3


def _frame_rms_db(data: np.ndarray, sample_rate: int, frame_ms: int = 20) -> np.ndarray:
    frame = max(1, int(sample_rate * frame_ms / 1000))
    usable = (data.size // frame) * frame
    if usable == 0:
        return np.array([-120.0])
    frames = data[:usable].reshape(-1, frame).astype(np.float32)
    rms = np.sqrt(np.mean(frames * frames, axis=1)) + 1e-9
    return 20.0 * np.log10(rms)


def analyze(path: Path, sample_rate: int = 24000) -> tuple[QualityReport, dict]:
    data, sr = audio.load_wav(path)
    duration = round(float(data.size) / sr, 3) if sr else 0.0
    peak = audio.peak_dbfs(data)
    clipping = float(np.mean(np.abs(data) >= 0.999)) if data.size else 1.0

    rms_db = _frame_rms_db(data, sr)
    voiced = rms_db[rms_db > -80.0]
    silence_ratio = float(np.mean(rms_db < -45.0)) if rms_db.size else 1.0
    if voiced.size:
        noise = float(np.percentile(voiced, 20))
        speech = float(np.percentile(voiced, 90))
        snr = max(0.0, min(60.0, speech - noise))
    else:
        snr = 0.0

    notes: list[str] = []
    if duration < MIN_DURATION:
        notes.append(f"太短（{duration:.1f}s），建议 5～10 秒")
    if duration > MAX_DURATION:
        notes.append(f"太长（{duration:.1f}s），请截取 5～10 秒")
    if peak > PEAK_CEIL_DBFS:
        notes.append("音量过载，可能削波，请离麦克风远一点")
    if peak < -45:
        notes.append("几乎无声，请检查麦克风")
    if silence_ratio > MAX_SILENCE_RATIO:
        notes.append("静音比例过高，请连续朗读")
    if snr < MIN_SNR_DB:
        notes.append("环境噪声偏大，建议换个安静地方")
    passed = not notes

    report = QualityReport(
        duration_sec=duration,
        peak_dbfs=peak,
        silence_ratio=round(silence_ratio, 3),
        snr_db=round(snr, 1),
        passed=passed,
        notes=notes,
    )
    extras = {
        "clipping_ratio": round(clipping, 4),
        "sample_rate": sr,
        "channels": 1,
        "windows": recommend_windows(path, sr),
    }
    return report, extras


def recommend_windows(path: Path, sample_rate: int = 24000, target_sec: float = 8.0) -> list[dict]:
    """推荐 1～2 个"最干净"的切片窗口（秒）。"""
    data, sr = audio.load_wav(path)
    return recommend_pcm_windows(data, sr, target_sec)


def recommend_pcm_windows(data: np.ndarray, sr: int, target_sec: float = 8.0) -> list[dict]:
    """Use the same energy windows for in-memory production recordings."""
    if data.size == 0:
        return []
    duration = data.size / sr
    target = min(target_sec, max(2.5, duration * 0.9))
    hop = max(1, int(0.1 * sr))
    frame = max(1, int(0.1 * sr))
    usable = (data.size // frame) * frame
    if usable < frame:
        return [{"start": 0.0, "end": round(duration, 2), "score": 0.0}]
    frames = data[:usable].reshape(-1, frame)
    rms = np.sqrt(np.mean(frames * frames, axis=1))
    win = max(1, int(target / 0.1))
    if win >= rms.size:
        return [{"start": 0.0, "end": round(duration, 2), "score": round(float(rms.mean()), 4)}]
    best: list[tuple[float, int]] = []
    for start in range(0, rms.size - win + 1, max(1, int(0.5 / 0.1))):
        seg = rms[start : start + win]
        score = float(seg.mean() - 0.5 * seg.std())
        best.append((score, start))
    best.sort(reverse=True)
    picked: list[tuple[float, int]] = []
    for score, start in best:
        if all(abs(start - s) >= win for _, s in picked):
            picked.append((score, start))
        if len(picked) == 2:
            break
    return [
        {
            "start": round(start * hop / sr, 2),
            "end": round((start + win) * hop / sr, 2),
            "score": round(score, 4),
        }
        for score, start in picked
    ]


def waveform(path: Path, buckets: int = 240) -> list[float]:
    data, _ = audio.load_wav(path)
    if data.size == 0:
        return [0.0] * buckets
    chunks = np.array_split(np.abs(data), buckets)
    peaks = np.array([float(np.max(c)) if c.size else 0.0 for c in chunks])
    peak = float(peaks.max()) or 1.0
    return [round(float(p / peak), 4) for p in peaks]
