"""引擎注册表：mock 永远可用；qwen3tts 在模型就位时自动启用。"""

from __future__ import annotations

import os
import threading

_BOOTSTRAP_LOCK = threading.RLock()
_BOOTSTRAPPED = False

from .base import TTSEngine
from .mock import MockEngine

_ENGINES: dict[str, TTSEngine] = {}


def register(engine: TTSEngine) -> None:
    _ENGINES[engine.name] = engine


def _bootstrap() -> None:
    global _BOOTSTRAPPED
    with _BOOTSTRAP_LOCK:
        if _BOOTSTRAPPED:
            return
        if not _ENGINES:
            register(MockEngine())
        try:
            from .qwen3tts import Qwen3TTSEngine  # noqa: PLC0415

            _ENGINES.setdefault("qwen3tts", Qwen3TTSEngine())
        except Exception:
            pass
        try:
            from .mlx_engine import MLXEngine, available as mlx_available  # noqa: PLC0415

            if mlx_available():
                _ENGINES.setdefault("mlx", MLXEngine())
        except Exception:
            pass
        _BOOTSTRAPPED = True


def get_engine(name: str | None = None) -> TTSEngine:
    _bootstrap()
    if name and name in _ENGINES and _ENGINES[name].available():
        return _ENGINES[name]
    # 显式指定但不可用 → 回退 mock，保证服务可用
    if "mock" in _ENGINES:
        return _ENGINES["mock"]
    return next(iter(_ENGINES.values()))


def default_engine_name() -> str:
    """auto：模型与依赖都在就用 qwen3tts，否则 mock。"""
    _bootstrap()
    choice = os.environ.get("NOVEL_TTS_ENGINE", "auto").strip().lower()
    if choice in {"qwen", "qwen3tts"}:
        return "qwen3tts" if _ENGINES.get("qwen3tts") and _ENGINES["qwen3tts"].available() else "mock"
    if choice == "mlx":
        return "mlx" if _ENGINES.get("mlx") and _ENGINES["mlx"].available() else "mock"
    if choice == "mock":
        return "mock"
    if _ENGINES.get("mlx") and _ENGINES["mlx"].available():
        return "mlx"
    if _ENGINES.get("qwen3tts") and _ENGINES["qwen3tts"].available():
        return "qwen3tts"
    return "mock"


def list_engines() -> list[dict]:
    _bootstrap()
    return [e.describe() for e in _ENGINES.values()]
