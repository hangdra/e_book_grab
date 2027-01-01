"""novel-tts: 本地中文小说朗读服务（音色工坊 + 朗读台）。

设计约束（见 PLAN.md §1.5）：
- 所有可变文件都在项目目录内，默认不写 C 盘；
- 主服务进程不 import torch，重活交给 engines 子进程（当前为 mock）。
"""

import os
from pathlib import Path

__version__ = "0.1.0"


def configure_gpu_cache() -> Path:
    """Set process-local compiler paths before importing torch or CUDA."""
    source = Path(__file__).resolve()
    project = source.parents[3] if source.parent.parent.name == "src" else Path.cwd()
    default = project / ".cache" / "tts-gpu"
    root = Path(os.environ.get("EBOOK_TTS_GPU_CACHE") or default).expanduser().resolve()
    if root.drive.upper() == "C:":
        root = default.resolve()
    folders = {
        "CUDA_CACHE_PATH": "cuda",
        "TORCHINDUCTOR_CACHE_DIR": "torchinductor",
        "TORCH_EXTENSIONS_DIR": "torch_ext",
        "TRITON_CACHE_DIR": "triton",
        "TRITON_HOME": "triton-home",
        "PYTORCH_KERNEL_CACHE_PATH": "kernels",
        "NUMBA_CACHE_DIR": "numba",
    }
    paths = {key: (root / folder).resolve() for key, folder in folders.items()}
    if any(path.drive.upper() == "C:" for path in paths.values()):
        raise RuntimeError("请将 EBOOK_TTS_GPU_CACHE 指向非 C 盘的可写目录")
    os.environ.update({key: str(path) for key, path in paths.items()})
    return root


configure_gpu_cache()
