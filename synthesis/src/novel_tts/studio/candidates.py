"""随机音色的候选：渲染样音、落临时目录、供前端试听。"""

from __future__ import annotations

from ..engines import lifecycle as _gpu_lifecycle

import json
import re
import secrets
from pathlib import Path

from ..assets.model import VoiceAsset, VoiceAttributes, utc_now
from ..engines import default_engine_name, get_engine
from ..platform import audio, paths
from . import attributes as attrs_mod

# 短一点：3 个候选的总时长直接决定等待时间；17 字约 4 s 音频
PREVIEW_TEXT = "他重新拾起那柄重剑，抬头看了看天。"
_ID_RE = re.compile(r"^c_[0-9a-f]{8,32}$")


def _dir() -> Path:
    return paths.candidates_dir()


def valid_id(cid: str) -> bool:
    return bool(_ID_RE.match(cid or ""))


@_gpu_lifecycle.scoped
def create_many(
    items: list[dict],
    sample_text: str = PREVIEW_TEXT,
    engine_name: str | None = None,
) -> list[dict]:
    """一次批量渲染多个候选（CustomVoice 批量比串行快约 5 倍）。"""
    if not items:
        return []
    engine_name = engine_name or default_engine_name()
    engine = get_engine(engine_name)

    prepared: list[tuple[str, dict, VoiceAsset]] = []
    jobs: list[tuple[str, VoiceAsset]] = []
    for item in items:
        cid = "c_" + secrets.token_hex(6)
        attrs = VoiceAttributes.from_dict(item.get("attributes"))
        design = dict(item.get("design") or attrs_mod.design_for(attrs))
        voice = VoiceAsset(
            voice_id=cid,
            name=item.get("name") or "候选音色",
            source="random",
            attributes=attrs,
            design=design,
            consent={"type": "synthetic"},
            status="draft",
            engine_hint=engine.name,
        )
        prepared.append((cid, item, voice))
        jobs.append((sample_text, voice))

    try:
        wavs = engine.synthesize_batch(jobs)
    except Exception:
        wavs = [engine.synthesize(text, voice) for text, voice in jobs]

    metas: list[dict] = []
    for (cid, item, voice), data in zip(prepared, wavs):
        audio.save_wav(_dir() / f"{cid}.wav", data)
        meta = {
            "candidate_id": cid,
            "name": voice.name,
            "description": item.get("description", ""),
            "attributes": voice.attributes.to_dict(),
            "design": voice.design,
            "tags": item.get("tags", []),
            "preset_id": item.get("preset_id"),
            "engine": engine.name,
            "sample_text": sample_text,
            "created_at": utc_now(),
            "preview_url": f"/api/v1/studio/candidates/{cid}",
            "duration_sec": round(len(data) / 24000, 2),
        }
        (_dir() / f"{cid}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        metas.append(meta)
    return metas


def create(item: dict, sample_text: str = PREVIEW_TEXT, engine_name: str | None = None) -> dict:
    return create_many([item], sample_text=sample_text, engine_name=engine_name)[0]


def load(cid: str) -> dict:
    if not valid_id(cid):
        raise ValueError("非法 candidate_id")
    meta = _dir() / f"{cid}.json"
    if not meta.exists():
        raise FileNotFoundError(f"候选不存在: {cid}")
    return json.loads(meta.read_text(encoding="utf-8"))


def wav_path(cid: str) -> Path:
    load(cid)
    return _dir() / f"{cid}.wav"
