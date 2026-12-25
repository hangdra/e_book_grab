"""模型管理：下载 Qwen3-TTS 权重到项目 data/models 内。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from ..platform import net, paths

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
    if proxy is not None:
        print("模型下载不支持代理；本项目仅允许网页爬取使用代理。请去掉 --proxy 后直连。")
        return 2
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
    # Hugging Face and its native transfer helpers may consult inherited
    # proxies internally. Give only this dedicated child a direct environment,
    # never mutate the crawler/server's process environment.
    code = (
        "import sys\n"
        "try:\n"
        " from huggingface_hub import snapshot_download\n"
        " snapshot_download(repo_id=sys.argv[1],local_dir=sys.argv[2],max_workers=int(sys.argv[3]))\n"
        "except Exception as exc:\n"
        " print(f'下载失败: {exc}',file=sys.stderr)\n"
        " sys.exit(1)\n"
    )
    print(f"直连下载 {repo} -> {dest}",flush=True)
    try:
        result = subprocess.run([sys.executable,"-c",code,repo,str(dest),str(workers)],
                                env=net.direct_child_env(),check=False)
    except OSError as exc:
        print(f"启动直连下载失败: {exc}")
        return 1
    if result.returncode:
        return 1
    size = sum(f.stat().st_size for f in dest.rglob("*") if f.is_file()) / (1024**3)
    print(f"完成: {dest}（{size:.2f} GB）")
    return 0
