"""音色属性：UI 选项、从音频估计、派生 mock/设计参数。"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from ..assets.model import VoiceAttributes
from ..platform import audio

GENDERS = [("male", "男声"), ("female", "女声"), ("neutral", "中性")]
AGES = [("child", "儿童"), ("teen", "少年"), ("young", "青年"), ("adult", "成年"), ("middle", "中年"), ("senior", "老年")]
PITCHES = [("low", "低沉"), ("mid", "中等"), ("high", "高亢")]
PACES = [("slow", "偏慢"), ("normal", "正常"), ("fast", "偏快")]
TIMBRES = [
    ("magnetic", "磁性"),
    ("bright", "清亮"),
    ("husky", "沙哑"),
    ("warm", "温柔"),
    ("deep", "浑厚"),
    ("sharp", "尖锐"),
]
USES = [("narration", "旁白"), ("dialogue", "对白"), ("storytelling", "评书"), ("news", "新闻")]


def options() -> dict:
    return {
        "gender": GENDERS,
        "age": AGES,
        "pitch": PITCHES,
        "pace": PACES,
        "timbre": TIMBRES,
        "use": USES,
    }


def default_attributes() -> VoiceAttributes:
    return VoiceAttributes(gender="male", age="adult", pitch="mid", pace="normal", timbre=["magnetic"], use="narration")


def _base_f0(attrs: VoiceAttributes) -> float:
    f0 = {"male": 112.0, "female": 196.0}.get(attrs.gender, 150.0)
    f0 *= {"low": 0.82, "mid": 1.0, "high": 1.24}.get(attrs.pitch, 1.0)
    f0 *= {"child": 1.5, "teen": 1.2, "young": 1.02, "adult": 1.0, "middle": 0.94, "senior": 0.88}.get(attrs.age, 1.0)
    return max(60.0, min(400.0, f0))


def design_for(attrs: VoiceAttributes, seed: int | None = None) -> dict:
    """把属性变成 mock/设计参数；带 seed 时完全可复现。"""
    rng = random.Random(seed if seed is not None else hash((attrs.gender, attrs.age, attrs.pitch, attrs.pace)) & 0xFFFFFFFF)
    jitter = 1.0 + rng.uniform(-0.035, 0.035)
    f0 = _base_f0(attrs) * jitter
    rate = {"slow": 0.9, "normal": 1.0, "fast": 1.15}.get(attrs.pace, 1.0) * (1.0 + rng.uniform(-0.03, 0.03))
    tags = set(attrs.timbre or [])
    bright = 0.35 + (0.2 if "bright" in tags else 0) - (0.12 if "warm" in tags else 0) + (0.08 if "sharp" in tags else 0)
    husky = 0.28 if "husky" in tags else 0.04
    return {
        "f0": round(f0, 2),
        "rate": round(rate, 3),
        "brightness": round(max(0.05, min(1.0, bright)), 3),
        "husky": round(husky, 3),
        "seed": seed,
    }


@dataclass
class AudioEstimate:
    f0_hz: float | None
    gender: str
    pitch: str


def estimate_f0(data: np.ndarray, sample_rate: int) -> float | None:
    if data.size < sample_rate * 0.15:
        return None
    frame = int(sample_rate * 0.04)
    hop = int(sample_rate * 0.02)
    lo = max(2, int(sample_rate / 400))
    hi = max(lo + 2, int(sample_rate / 70))
    values: list[float] = []
    for start in range(0, max(0, data.size - frame), hop):
        seg = data[start : start + frame]
        seg = seg - float(np.mean(seg))
        rms = float(np.sqrt(np.mean(seg * seg)))
        if rms < 0.01:
            continue
        ac = np.correlate(seg, seg, mode="full")[frame - 1 :]
        if hi >= ac.size:
            continue
        lag = lo + int(np.argmax(ac[lo:hi]))
        if lag > 0 and ac[lag] > 0:
            values.append(float(sample_rate) / lag)
    if not values:
        return None
    return round(float(np.median(values)), 1)


def estimate_from_audio(path: Path) -> tuple[AudioEstimate, dict]:
    data, sr = audio.load_wav(path)
    f0 = estimate_f0(data, sr)
    if f0 is None:
        est = AudioEstimate(None, "neutral", "mid")
    elif f0 < 145:
        est = AudioEstimate(f0, "male", "low" if f0 < 115 else "mid")
    elif f0 < 190:
        est = AudioEstimate(f0, "male" if f0 < 165 else "female", "mid")
    else:
        est = AudioEstimate(f0, "female", "high" if f0 > 230 else "mid")
    design = {
        "f0": f0 if f0 else 150.0,
        "rate": 1.0,
        "brightness": 0.4,
        "husky": 0.05,
        "measured_f0": f0,
        "source": "estimated",
    }
    return est, design


def describe_prompt(attrs: VoiceAttributes) -> str:
    """给 VoiceDesign（Qwen3-TTS instruct）用的英文描述。"""
    gender = {"male": "Male", "female": "Female"}.get(attrs.gender, "Neutral")
    age = {
        "child": "child",
        "teen": "teenager",
        "young": "young adult",
        "adult": "adult",
        "middle": "middle-aged",
        "senior": "elderly",
    }.get(attrs.age, "adult")
    pitch = {"low": "low", "mid": "medium", "high": "high"}.get(attrs.pitch, "medium")
    pace = {"slow": "slow", "normal": "natural", "fast": "fast"}.get(attrs.pace, "natural")
    timbre = ", ".join(attrs.timbre) or "natural"
    use = {
        "narration": "audiobook narration",
        "dialogue": "dialogue",
        "storytelling": "storytelling",
        "news": "news reading",
    }.get(attrs.use, "narration")
    return f"{gender}, {age}, {pitch} pitch, {pace} pace, {timbre} timbre, clear Mandarin, suited for {use}."


def normalize_attrs(data: dict | None) -> VoiceAttributes:
    attrs = VoiceAttributes.from_dict(data)
    if attrs.gender not in {k for k, _ in GENDERS}:
        attrs.gender = "neutral"
    if attrs.pitch not in {k for k, _ in PITCHES}:
        attrs.pitch = "mid"
    if attrs.pace not in {k for k, _ in PACES}:
        attrs.pace = "normal"
    if attrs.age not in {k for k, _ in AGES}:
        attrs.age = "adult"
    attrs.timbre = [t for t in attrs.timbre if t in {k for k, _ in TIMBRES}]
    return attrs
