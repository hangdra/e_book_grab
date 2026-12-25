"""健康检查与系统信息（不 import torch）。"""

from __future__ import annotations

import platform
import sys

from fastapi import APIRouter, HTTPException, Request

from .. import __version__
from ..config import settings
from ..engines import default_engine_name, list_engines
from ..platform import audio, paths
from ..services import markup_config
from ..services import voices as voice_service
from ..studio import pool

router = APIRouter(tags=["system"])


def _local(request: Request):
    hosts = {"127.0.0.1", "::1", "localhost"}
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
    return bool(request.client and request.client.host in hosts and (not forwarded or forwarded in hosts))


def _performance_local(request: Request) -> bool:
    from urllib.parse import urlsplit

    origin = request.headers.get("origin")
    try:
        return _local(request) and (not origin or urlsplit(origin).hostname in {"127.0.0.1", "::1", "localhost"})
    except ValueError:
        return False


def _performance_lock_reason(active_scopes: int) -> str | None:
    from ..services import library

    # Called inside lifecycle.configuration_guard; do not acquire reader job
    # locks here (a start request holds those locks while reserving its slot).
    if library.generation_slot_reserved():
        return "合成任务或语料维护正在运行/收尾，等待完全结束后可调整优化开关。"
    if active_scopes:
        return "当前有朗读、预览、预热或引擎任务正在运行/收尾，等待完全结束后可调整优化开关。"
    return None


@router.post("/api/v1/system/performance")
def set_performance(request: Request, body: dict):
    from ..engines import lifecycle
    from ..engines.performance import FLAGS, configure, enabled

    if not _performance_local(request):
        raise HTTPException(403, "仅允许本机调整合成开关")
    key, value = body.get("key"), body.get("value")
    if key not in FLAGS or type(value) is not bool:
        raise HTTPException(400, "无效开关")
    # Reader reservations and engine task entry use this same guard. The
    # busy check and mutation are atomic with both, not a UI/GET precheck.
    with lifecycle.configuration_guard() as active_scopes:
        if enabled(key) != value:
            reason = _performance_lock_reason(active_scopes)
            if reason:
                raise HTTPException(409, reason)
            configure(key, value)
        # Idempotent submissions do not reset metrics, even during a task.
        return {flag: enabled(flag) for flag in FLAGS}


@router.get("/api/v1/system/performance")
def performance(request: Request):
    from ..engines.performance import gpu_sample, snapshot

    from ..batch_tuning import latest

    from ..engines import lifecycle
    gpu = gpu_sample() or {}
    lifecycle_status = lifecycle.info()
    qwen = next((e for e in list_engines() if e.get("name") == "qwen3tts"), {})
    lifecycle_status.update(loaded=qwen.get("loaded", {}), load_ms=qwen.get("load_ms", {}),
                            graph_used_bytes=(qwen.get("graph") or {}).get("used_bytes", 0))
    # Do not import torch or initialize a CUDA context for polling.
    torch = sys.modules.get("torch")
    process_vram = {"torch_allocated_mb": 0, "torch_reserved_mb": 0}
    if torch is not None and torch.cuda.is_initialized():
        process_vram = {"torch_allocated_mb": torch.cuda.memory_allocated() // 1024**2,
                        "torch_reserved_mb": torch.cuda.memory_reserved() // 1024**2}
    # Snapshot the flags and edit permission together, after any expensive
    # driver/model inspection; never hold the admission guard across those.
    with lifecycle.configuration_guard() as active_scopes:
        reason = ("仅允许本机调整合成开关" if not _performance_local(request)
                  else _performance_lock_reason(active_scopes))
        data = snapshot()
    return {**data, "gpu": gpu, "editable": reason is None, "editable_reason": reason,
            "lifecycle": lifecycle_status, "vram": process_vram,
            "batch_size": settings.batch_size,
            "tuning": latest(gpu.get("name"), gpu.get("total"))}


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
