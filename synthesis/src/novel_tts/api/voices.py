"""音色工坊接口：录制 / 上传 / 随机 / 创建 / 试听 / 导入导出。"""

from __future__ import annotations

import io
import shutil
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from ..assets import store
from ..platform import audio, paths
from ..services import estimate as estimate_service
from ..services import voices as voice_service
from ..studio import attributes as attrs_mod
from ..studio import candidates, pool, sessions

router = APIRouter(tags=["voices"])

MAX_UPLOAD = 50 * 1024 * 1024  # 50 MB


class RandomRequest(BaseModel):
    attrs: dict = Field(default_factory=dict)
    seed: int | None = None
    count: int = Field(default=3, ge=1, le=6)


class VoiceCreateRequest(BaseModel):
    session_id: str | None = None
    candidate_id: str | None = None
    name: str = ""
    attributes: dict | None = None
    consent: dict | None = None
    tags: list[str] | None = None


class PreviewRequest(BaseModel):
    text: str | None = None


class VoiceEvaluateRequest(BaseModel):
    engine: str | None = None
    speed: float = Field(default=1.0, ge=0.25, le=4.0)
    profile: str | None = Field(default=None, description="生成类型预设 ID，如 opus-24 / m4a-48")
    format: str | None = Field(default=None, description="或直接指定格式")
    bitrate: int | None = Field(default=None, ge=0)
    force: bool = Field(default=False, description="即使已有校准也重新执行一次简单合成评估")


def _save_upload(file: UploadFile, prefix: str) -> Path:
    suffix = Path(file.filename or "upload.bin").suffix.lower()
    if suffix not in {".wav", ".mp3", ".m4a", ".webm", ".ogg", ".flac", ".mp4", ".aac", ".opus", ".caf"}:
        suffix = ".bin"
    paths.ensure_dirs()
    target = paths.sessions_dir() / f"{prefix}_{store.new_voice_id()}{suffix}"
    size = 0
    with target.open("wb") as fh:
        while True:
            chunk = file.file.read(1024 * 256)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_UPLOAD:
                target.unlink(missing_ok=True)
                raise HTTPException(status_code=413, detail="文件超过 50 MB")
            fh.write(chunk)
    if size == 0:
        target.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="空文件")
    return target


@router.get("/api/v1/voices")
def list_voices(source: str | None = None) -> dict:
    items = voice_service.list_voices()
    if source:
        items = [v for v in items if v.source == source]
    return {"voices": [v.summary() for v in items], "count": len(items)}


@router.get("/api/v1/voices/options")
def options() -> dict:
    return {
        "attributes": attrs_mod.options(),
        "preview_text": candidates.PREVIEW_TEXT,
        "pool_size": pool.pool_size(),
    }


@router.post("/api/v1/voices/random")
def random_voices(req: RandomRequest) -> dict:
    seed = req.seed
    picked = pool.sample(req.attrs, seed, req.count)
    if not picked:
        raise HTTPException(status_code=503, detail="预置音色池为空（assets/voices_preset/pool.json）")
    try:
        out = candidates.create_many(picked)
    except Exception as exc:  # pragma: no cover
        raise HTTPException(status_code=500, detail=f"候选渲染失败: {exc}") from exc
    next_seed = (seed if seed is not None else 0) + 1
    return {"seed": seed, "next_seed": next_seed, "candidates": out}


@router.post("/api/v1/voices/record")
def record(audio_file: UploadFile = File(..., alias="audio"), prompt_text: str = Form(""), consent: str = Form("self")) -> dict:
    raw = _save_upload(audio_file, "rec")
    try:
        meta = sessions.create(raw, prompt_text=prompt_text, consent=consent)
    finally:
        raw.unlink(missing_ok=True)
    return meta


@router.post("/api/v1/voices/upload")
def upload(audio_file: UploadFile = File(..., alias="audio")) -> dict:
    raw = _save_upload(audio_file, "up")
    try:
        meta = sessions.create(raw, prompt_text="", consent="authorized")
    finally:
        raw.unlink(missing_ok=True)
    return meta


@router.post("/api/v1/voices")
def create_voice(req: VoiceCreateRequest) -> dict:
    if req.candidate_id:
        try:
            asset, info = voice_service.create_from_candidate(
                req.candidate_id, req.name, req.attributes, req.consent
            )
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
    elif req.session_id:
        try:
            meta = sessions.load(req.session_id)
            wav = sessions.wav_path(req.session_id)
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        source = "recorded" if meta.get("consent") == "self" else "uploaded"
        consent = req.consent or {"type": meta.get("consent", "authorized")}
        asset, info = voice_service.create_from_file(
            wav,
            name=req.name or "我的音色",
            source=source,
            attributes=req.attributes,
            ref_text=meta.get("prompt_text", ""),
            consent=consent,
            keep_original=True,
            tags=req.tags,
        )
        sessions.consume(req.session_id)
    else:
        raise HTTPException(status_code=400, detail="需要 session_id 或 candidate_id")
    return {"voice": asset.summary(), "detail": info}


@router.get("/api/v1/voices/{voice_id}")
def get_voice(voice_id: str) -> dict:
    try:
        asset = store.load(voice_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"voice": asset.to_dict()}


@router.post("/api/v1/voices/{voice_id}/preview")
def preview(voice_id: str, req: PreviewRequest) -> Response:
    try:
        asset = store.load(voice_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    try:
        body = voice_service.preview_bytes(asset, req.text)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"试听失败: {exc}") from exc
    store.touch(voice_id)
    return Response(
        content=body,
        media_type="audio/wav",
        headers={
            "x-tts-engine": asset.engine_hint,
            "x-tts-voice": voice_id,
            "x-ai-generated": "true",
            "cache-control": "no-store",
        },
    )


@router.post("/api/v1/voices/{voice_id}/evaluate")
def evaluate_voice(voice_id: str, req: VoiceEvaluateRequest) -> dict:
    """按音色执行/读取一次简单合成评估，供消费端预估语料大小与耗时。

    第一次评估先遍历历史语料；历史里没有可用耗时样本时，才真的合成一小段文本。
    后续真实块合成的数据会自动修正这份校准。
    """
    try:
        asset = store.load(voice_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    try:
        if req.profile or req.format or req.bitrate is not None:
            profile = audio.resolve_profile(req.format, req.bitrate, req.profile)
        else:
            profile = audio.resolve_profile(profile_id=audio.DEFAULT_READER_PROFILE)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    engine_name = estimate_service.effective_engine_name(asset, req.engine)
    try:
        estimate_service.ensure_calibration(
            asset,
            engine_name=req.engine,
            speed=req.speed,
            profile_id=str(profile["id"]),
            allow_probe=True,
            force_probe=req.force,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"音色评估失败: {exc}") from exc
    state = estimate_service.calibration_state(
        asset.voice_id, engine_name, req.speed, profile
    )
    state.update(
        {
            "voice_id": asset.voice_id,
            "voice_name": asset.name,
            "engine": engine_name,
            "speed": float(req.speed),
            "profile": {
                "id": profile["id"],
                "format": profile["format"],
                "bitrate": int(profile.get("bitrate") or 0),
                "label": profile["label"],
            },
        }
    )
    return state


@router.delete("/api/v1/voices/{voice_id}")
def delete_voice(voice_id: str) -> dict:
    try:
        voice_service.delete(voice_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"deleted": voice_id}


@router.get("/api/v1/voices/{voice_id}/export")
def export_voice(voice_id: str) -> StreamingResponse:
    try:
        blob = store.export_zip(voice_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return StreamingResponse(
        io.BytesIO(blob),
        media_type="application/zip",
        headers={"content-disposition": f'attachment; filename="{voice_id}.zip"'},
    )


@router.post("/api/v1/voices/import")
def import_voice(audio_file: UploadFile = File(..., alias="file")) -> dict:
    blob = audio_file.file.read()
    if not blob:
        raise HTTPException(status_code=400, detail="空文件")
    try:
        asset = store.import_zip(blob)
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=f"导入失败: {exc}") from exc
    return {"voice": asset.summary()}
