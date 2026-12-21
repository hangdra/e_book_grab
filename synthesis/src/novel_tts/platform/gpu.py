"""GPU 探测：只在 doctor / 引擎子进程里 import torch，主服务不加载 torch。"""

from __future__ import annotations

from functools import lru_cache
from typing import Any


@lru_cache(maxsize=1)
def detect() -> dict[str, Any]:
    info: dict[str, Any] = {
        "torch": None,
        "cuda": False,
        "device": None,
        "capability": None,
        "vram_gb": None,
        "mps": False,
        "tier": "cpu",
        "error": None,
    }
    try:
        import torch  # noqa: PLC0415  (延迟导入是有意的)
    except Exception as exc:  # pragma: no cover - 取决于环境
        info["error"] = f"import torch failed: {exc}"
        return info

    info["torch"] = torch.__version__
    try:
        info["mps"] = bool(getattr(torch.backends, "mps", None) and torch.backends.mps.is_available())
    except Exception:
        info["mps"] = False

    try:
        if torch.cuda.is_available():
            props = torch.cuda.get_device_properties(0)
            info.update(
                cuda=True,
                device=torch.cuda.get_device_name(0),
                capability=torch.cuda.get_device_capability(0),
                vram_gb=round(props.total_memory / (1024**3), 1),
            )
    except Exception as exc:  # pragma: no cover
        info["error"] = f"cuda probe failed: {exc}"

    if info["cuda"]:
        vram = info["vram_gb"] or 0
        info["tier"] = "cuda-high" if vram >= 12 else ("cuda-mid" if vram >= 8 else "cuda-low")
    elif info["mps"]:
        info["tier"] = "mps"
    else:
        info["tier"] = "cpu"
    return info


def default_engine_for_tier(tier: str) -> str:
    """当前只有 mock；真引擎接入后在这里按档位路由。"""
    return "mock"
