"""模型管理：下载 Qwen3-TTS 权重到项目 data/models 内。"""

from __future__ import annotations

import os
from pathlib import Path

from ..platform import paths

MODELS = {
    "qwen3tts": ("Qwen/Qwen3-TTS-12Hz-0.6B-Base", "qwen3tts-0.6b-base"),
    "qwen3tts-base": ("Qwen/Qwen3-TTS-12Hz-0.6B-Base", "qwen3tts-0.6b-base"),
    "qwen3tts-custom": ("Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice", "qwen3tts-0.6b-custom"),
}


def target_dir(engine: str) -> Path:
    if engine not in MODELS:
        raise ValueError(f"未知模型: {engine}（可选 {', '.join(sorted(MODELS))}）")
    return paths.models_dir() / MODELS[engine][1]


def is_present(engine: str) -> bool:
    root = target_dir(engine)
    return (root / "config.json").exists() and (root / "model.safetensors").exists()


def download(engine: str = "qwen3tts", proxy: str | None = None, workers: int = 4) -> int:
    if engine == "all":
        rc = 0
        for name in ("qwen3tts", "qwen3tts-custom"):
            rc = download(name, proxy=proxy, workers=workers) or rc
        return rc
    if engine not in MODELS:
        print(f"未知模型: {engine}")
        return 2
    repo, _name = MODELS[engine]
    dest = target_dir(engine)
    if is_present(engine):
        print(f"模型已存在: {dest}")
        return 0
    if proxy:
        for key in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
            os.environ.setdefault(key, proxy)
        os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
    try:
        from huggingface_hub import snapshot_download  # noqa: PLC0415
    except Exception as exc:
        print(f"需要 huggingface_hub: {exc}")
        return 1
    print(f"下载 {repo} -> {dest}")
    try:
        snapshot_download(repo_id=repo, local_dir=str(dest), max_workers=workers)
    except Exception as exc:
        print(f"下载失败: {exc}")
        return 1
    size = sum(f.stat().st_size for f in dest.rglob("*") if f.is_file()) / (1024**3)
    print(f"完成: {dest}（{size:.2f} GB）")
    return 0
