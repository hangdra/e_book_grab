"""工坊辅助接口：候选/会话试听、录音引导文本、选项。"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, Response

from ..platform import audio
from ..platform import paths
from ..studio import attributes as attrs_mod
from ..studio import candidates, sessions

router = APIRouter(tags=["studio"])

_NO_STORE = {"cache-control": "no-store"}


@router.get("/api/v1/studio/options")
def studio_options() -> dict:
    script_path = paths.assets_dir() / "prompts" / "recording_script.txt"
    script = script_path.read_text(encoding="utf-8").strip() if script_path.exists() else ""
    return {
        "attributes": attrs_mod.options(),
        "preview_text": candidates.PREVIEW_TEXT,
        "recording_script": script,
    }


def _serve_audio(path, fmt: str):
    """按请求格式返回单段音频；wav 直接原样给，其它格式现场转码。"""
    try:
        fmt = audio.normalize_format(fmt, default="wav")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if fmt == "wav":
        return FileResponse(path, media_type="audio/wav", headers=_NO_STORE)
    try:
        data, sample_rate = audio.load_wav(path)
        body, media = audio.encode_bytes(data, sample_rate, fmt)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"转码失败: {exc}") from exc
    return Response(
        content=body,
        media_type=media,
        headers={**_NO_STORE, "x-audio-format": fmt, "x-ai-generated": "true"},
    )


@router.get("/api/v1/studio/candidates/{candidate_id}")
def candidate_audio(
    candidate_id: str,
    fmt: str = Query(default="wav", alias="format", description="wav/mp3/opus/flac/aac(m4a)"),
):
    try:
        wav = candidates.wav_path(candidate_id)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _serve_audio(wav, fmt)


@router.get("/api/v1/studio/sessions/{session_id}")
def session_audio(
    session_id: str,
    fmt: str = Query(default="wav", alias="format", description="wav/mp3/opus/flac/aac(m4a)"),
):
    try:
        wav = sessions.wav_path(session_id)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _serve_audio(wav, fmt)
