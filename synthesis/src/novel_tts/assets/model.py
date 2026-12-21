"""音色资产（VoiceAsset）数据结构：跨引擎、跨平台的唯一表示。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class VoiceAttributes:
    gender: str = "neutral"  # male | female | neutral
    age: str = "adult"  # child | teen | young | adult | middle | senior
    pitch: str = "mid"  # low | mid | high
    pace: str = "normal"  # slow | normal | fast
    timbre: list[str] = field(default_factory=list)  # magnetic | bright | husky | warm ...
    accent: str = "mandarin"
    use: str = "narration"  # narration | dialogue | storytelling | news
    emotion_baseline: str = "calm"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "VoiceAttributes":
        data = data or {}
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        payload = {k: v for k, v in data.items() if k in known}
        if isinstance(payload.get("timbre"), str):
            payload["timbre"] = [payload["timbre"]]
        return cls(**payload)


@dataclass
class QualityReport:
    duration_sec: float = 0.0
    peak_dbfs: float = -120.0
    silence_ratio: float = 1.0
    snr_db: float | None = None
    asr_cer: float | None = None
    passed: bool = False
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "QualityReport":
        data = data or {}
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class VoiceAsset:
    voice_id: str
    name: str
    source: str  # recorded | uploaded | random | designed | preset
    engine_hint: str = "mock"
    ref_audio: str = "ref_norm.wav"
    ref_text: str = ""
    duration_sec: float = 0.0
    sample_rate: int = 24000
    channels: int = 1
    quality: QualityReport = field(default_factory=QualityReport)
    attributes: VoiceAttributes = field(default_factory=VoiceAttributes)
    tags: list[str] = field(default_factory=list)
    design: dict[str, Any] | None = None
    consent: dict[str, Any] = field(default_factory=lambda: {"type": "synthetic"})
    license: str = "user_provided_with_consent"
    status: str = "active"  # draft | validated | active | archived
    created_at: str = field(default_factory=utc_now)
    last_used_at: str | None = None
    use_count: int = 0
    content_hash: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["schema_version"] = 2
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "VoiceAsset":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        payload = {k: v for k, v in data.items() if k in known}
        payload["attributes"] = VoiceAttributes.from_dict(payload.get("attributes"))
        payload["quality"] = QualityReport.from_dict(payload.get("quality"))
        return cls(**payload)

    def summary(self) -> dict[str, Any]:
        """给前端音色卡用的精简结构。"""
        return {
            "voice_id": self.voice_id,
            "name": self.name,
            "source": self.source,
            "engine_hint": self.engine_hint,
            "duration_sec": self.duration_sec,
            "attributes": self.attributes.to_dict(),
            "tags": self.tags,
            "status": self.status,
            "use_count": self.use_count,
            "created_at": self.created_at,
            "quality": self.quality.to_dict(),
            "has_ref_text": bool(self.ref_text),
        }
