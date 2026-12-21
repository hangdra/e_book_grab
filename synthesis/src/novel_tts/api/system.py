"""健康检查与系统信息（不 import torch）。"""

from __future__ import annotations

import platform
import sys

from fastapi import APIRouter

from .. import __version__
from ..config import settings
from ..engines import default_engine_name, list_engines
from ..platform import audio, paths
from ..services import markup_config
from ..services import voices as voice_service
from ..studio import pool

router = APIRouter(tags=["system"])


@router.get("/healthz")
def healthz() -> dict:
    return {
        "status": "ok",
        "version": __version__,
        # 同一个朗读服务无论用 127.0.0.1 还是局域网 IP 访问，server_id 都一样，
        # 消费端（ebook-library）靠它识别"两个地址其实是同一个服务"。
        "server_id": paths.server_id(),
        "readaloud": str(paths.readaloud_dir()),
    }


@router.get("/readyz")
def readyz() -> dict:
    try:
        paths.ensure_dirs()
        probe = paths.tmp_dir() / ".ready"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
    except Exception as exc:
        return {"status": "not-ready", "reason": str(exc)}
    return {"status": "ready", "voices": len(voice_service.list_voices()), "preset_pool": pool.pool_size()}


@router.get("/api/v1/system/info")
def info() -> dict:
    bad = [name for name, _ in paths.c_drive_paths()]
    device: dict = {}
    try:
        from ..engines.qwen3tts import describe_device  # noqa: PLC0415  仅在需要时 import torch

        device = describe_device()
    except Exception as exc:  # pragma: no cover
        device = {"available": False, "error": str(exc)}
    vram: dict = {"available": False}
    try:
        from ..engines.qwen3tts import vram_info  # noqa: PLC0415

        vram = vram_info()
    except Exception as exc:  # pragma: no cover
        vram = {"available": False, "error": str(exc)}
    return {
        "version": __version__,
        "server_id": paths.server_id(),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "strict_no_c": paths.strict_no_c(),
        "c_drive_paths": bad,
        "paths": {name: str(p) for name, p in paths.named_paths()},
        "ffmpeg": audio.find_ffmpeg(),
        "sample_rate": settings.sample_rate,
        "max_chars": settings.max_chars,
        "batch_size": settings.batch_size,
        "device": device,
        "vram": vram,
        "default_engine": default_engine_name(),
        "engines": list_engines(),
        "inline_markup": markup_config.describe(),
        "voices": len(voice_service.list_voices()),
        "preset_pool": pool.pool_size(),
        "port": settings.port,
    }
