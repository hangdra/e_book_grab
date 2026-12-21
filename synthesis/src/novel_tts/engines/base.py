"""引擎抽象：所有引擎都接收 (text, VoiceAsset) 并返回 float32 单声道波形。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

import numpy as np

from ..assets.model import VoiceAsset


class TTSEngine(ABC):
    name: str = "base"
    version: str = "0"

    @abstractmethod
    def synthesize(
        self,
        text: str,
        voice: VoiceAsset,
        speed: float = 1.0,
        sample_rate: int = 24000,
        sampling: Any = None,
    ) -> np.ndarray:
        """返回 float32 mono，采样率 sample_rate。"""

    def synthesize_batch(
        self,
        jobs: list[tuple[str, VoiceAsset]],
        speed: float = 1.0,
        sample_rate: int = 24000,
        sampling: Any = None,
    ) -> list[np.ndarray]:
        """默认串行；支持批量的引擎可覆盖（Qwen CustomVoice 一次前向更快）。"""
        return [
            self.synthesize(text, voice, speed=speed, sample_rate=sample_rate, sampling=sampling)
            for text, voice in jobs
        ]

    def available(self) -> bool:
        return True

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "version": self.version, "available": self.available()}
