"""Mock 引擎：不依赖任何模型，生成"像人声节奏"的占位音频。

用途：
- 在真实引擎（Qwen3-TTS / IndexTTS / GPT-SoVITS）接入前，把
  录音 → 质检 → 音色资产 → 试听 → 朗读 → API 的整条链路跑通；
- 让"随机音色"可试听：不同音色参数会产生明显不同的音高/语速/音色。

它不生成可懂语音——这是有意的，UI 会明确标注"MOCK 占位"。
"""

from __future__ import annotations

import math
import random

import numpy as np

from ..assets.model import VoiceAsset
from .base import TTSEngine

_PUNCT = set("，。！？；：、…—,.!?;:")
_OPEN = set("“”‘’「」『』（）()《》 \n\t")


def _gender_f0(voice: VoiceAsset) -> float:
    design = voice.design or {}
    if "f0" in design:
        try:
            return float(design["f0"])
        except (TypeError, ValueError):
            pass
    attrs = voice.attributes
    base = {"male": 112.0, "female": 196.0}.get(attrs.gender, 150.0)
    base *= {"low": 0.82, "mid": 1.0, "high": 1.24}.get(attrs.pitch, 1.0)
    base *= {"child": 1.5, "teen": 1.2, "young": 1.02, "adult": 1.0, "middle": 0.94, "senior": 0.88}.get(
        attrs.age, 1.0
    )
    return max(60.0, min(400.0, base))


def _rate(voice: VoiceAsset) -> float:
    design = voice.design or {}
    if "rate" in design:
        try:
            return float(design["rate"])
        except (TypeError, ValueError):
            pass
    return {"slow": 0.9, "normal": 1.0, "fast": 1.15}.get(voice.attributes.pace, 1.0)


def _timbre(voice: VoiceAsset) -> tuple[float, float]:
    """返回 (brightness, husky)。"""
    design = voice.design or {}
    bright = float(design.get("brightness", 0.4))
    husky = float(design.get("husky", 0.0))
    tags = set(voice.attributes.timbre or [])
    if "bright" in tags:
        bright += 0.15
    if "warm" in tags:
        bright -= 0.1
    if "husky" in tags or "沙哑" in tags:
        husky += 0.25
    if "magnetic" in tags or "磁性" in tags:
        bright -= 0.05
    return max(0.05, min(1.0, bright)), max(0.0, min(1.0, husky))


def _syllable(f0: float, dur: float, sr: int, bright: float, husky: float, rng: random.Random) -> np.ndarray:
    n = max(1, int(dur * sr))
    t = np.arange(n, dtype=np.float32) / sr
    vib = 1.0 + 0.015 * np.sin(2 * math.pi * 5.2 * t + rng.random() * 6.283)
    glide = 1.0 + 0.06 * np.exp(-t * 8.0) + 0.03 * rng.uniform(-1, 1) * t / max(dur, 1e-3)
    phase = 2 * math.pi * np.cumsum(f0 * vib * glide) / sr
    wave = (
        np.sin(phase)
        + 0.55 * np.sin(2 * phase)
        + (0.22 + 0.35 * bright) * np.sin(3 * phase)
        + 0.10 * bright * np.sin(4 * phase)
    ).astype(np.float32)
    wave /= 1.6
    if husky > 0:
        noise = np.random.default_rng(rng.randrange(1 << 30)).normal(0, 0.06 * husky, n).astype(np.float32)
        wave = wave * (1 - 0.25 * husky) + noise
    # 音节包络：快起、缓落
    attack = max(1, int(0.012 * sr))
    release = max(1, int(dur * sr * 0.45))
    env = np.ones(n, dtype=np.float32)
    env[:attack] = np.linspace(0, 1, attack, dtype=np.float32)
    env[-release:] *= np.linspace(1, 0, release, dtype=np.float32) ** 1.4
    return wave * env


class MockEngine(TTSEngine):
    name = "mock"
    version = "1"

    def synthesize(
        self,
        text: str,
        voice: VoiceAsset,
        speed: float = 1.0,
        sample_rate: int = 24000,
        sampling: object = None,
    ) -> np.ndarray:
        # mock 是确定性占位音，采样参数只为了保持引擎接口一致
        f0 = _gender_f0(voice)
        rate = max(0.4, _rate(voice) * max(0.25, speed))
        bright, husky = _timbre(voice)
        rng = random.Random(f"{voice.voice_id}|{text[:64]}|{round(rate, 3)}")
        syl = 0.165 / rate
        chunks: list[np.ndarray] = []
        for ch in text:
            if ch in _OPEN:
                continue
            if ch in _PUNCT:
                millis = 120 if ch in "，、；：," else 260
                chunks.append(np.zeros(int(millis / 1000 * sample_rate), dtype=np.float32))
                continue
            dur = syl * (1.0 + 0.18 * rng.random())
            variation = 1.0 + 0.05 * math.sin(len(chunks) * 0.7)
            chunks.append(_syllable(f0 * variation, dur, sample_rate, bright, husky, rng))
            chunks.append(np.zeros(int(0.012 * sample_rate), dtype=np.float32))
        if not chunks:
            chunks.append(np.zeros(int(0.2 * sample_rate), dtype=np.float32))
        audio = np.concatenate(chunks).astype(np.float32)
        peak = float(np.max(np.abs(audio))) if audio.size else 0.0
        if peak > 1e-6:
            audio = audio * (0.5 / peak)
        return audio
