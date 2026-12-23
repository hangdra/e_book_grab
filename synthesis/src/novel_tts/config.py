"""全局配置（环境变量优先，默认监听 0.0.0.0 以便局域网访问）。"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .platform import net, paths


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _env_flag(name: str, default: bool = False) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _default_batch_size() -> int:
    """按显存自动选默认批大小；显式 NOVEL_TTS_BATCH_SIZE 优先。

    与 start.bat --fast 的档位保持一致，但读取 nvidia-smi 而不是 import torch，
    保持主服务不加载 torch 的约束。没有 NVIDIA GPU / 查询失败时回退旧的默认 6。
    """
    raw = os.environ.get("NOVEL_TTS_BATCH_SIZE")
    if raw not in (None, "", "auto"):
        return max(1, min(48, _env_int("NOVEL_TTS_BATCH_SIZE", 6)))
    try:
        device = os.getenv("CUDA_VISIBLE_DEVICES", "0").split(",")[0]
        out = subprocess.run(
            ["nvidia-smi", "-i", device, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=2, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
        name, memory = out.strip().rsplit(",", 1)
        vram_mb = int(float(memory))
        if raw == "auto":
            from .batch_tuning import latest
            profile = latest(name, vram_mb)
            if profile and profile["recommended"]:
                return profile["recommended"]
    except Exception:  # noqa: BLE001
        return 6
    if vram_mb >= 14000:
        return 32
    if vram_mb >= 10000:
        return 16
    if vram_mb >= 8000:
        return 8
    return 6


@dataclass(frozen=True)
class Settings:
    # 默认监听所有网卡：局域网其它机器（如 http://192.168.0.120:8111/）才能访问。
    # 只想本机用就设 NOVEL_TTS_HOST=127.0.0.1。
    host: str = field(default_factory=lambda: net.normalize_host(os.environ.get("NOVEL_TTS_HOST")))
    port: int = field(default_factory=lambda: _env_int("NOVEL_TTS_PORT", 8111))
    sample_rate: int = field(default_factory=lambda: _env_int("NOVEL_TTS_SAMPLE_RATE", 24000))
    engine: str = field(default_factory=lambda: os.environ.get("NOVEL_TTS_ENGINE", "auto"))
    max_chars: int = field(default_factory=lambda: _env_int("NOVEL_TTS_MAX_CHARS", 4096))
    # 一次前向合成几句。0.6B 自回归在 Windows 上是「CPU 发射内核」瓶颈：
    # 批 4~6 的墙上时间几乎等于批 1，所以批量是这里最划算的加速手段。
    # CUDA Graph 下 16 GB 卡批 32 实测仍比批 16 快（配合按长度分桶和足够图预算）。
    # 未显式设置 NOVEL_TTS_BATCH_SIZE 时按显存自动选档（16 GB → 32）。
    batch_size: int = field(default_factory=_default_batch_size)
    # 预生成朗读数据的落盘格式：opus(默认，约 1/17 体积) / m4a / mp3 / flac / wav。
    # 都基于 24kHz 单声道 16-bit PCM 再编码，opus 24kbps 对 TTS 语音基本无感。
    reader_format: str = field(
        default_factory=lambda: (os.environ.get("NOVEL_TTS_READER_FORMAT") or "opus").strip().lower()
    )
    reader_bitrate: int = field(
        default_factory=lambda: max(0, _env_int("NOVEL_TTS_READER_BITRATE", 24000))
    )
    # 预生成时是否顺带写一份合成缓存。分块文件本身就是持久化结果，
    # 默认不再复制一份：同样内容存两遍等于白占一倍空间。
    reader_use_cache: bool = field(
        default_factory=lambda: _env_flag("NOVEL_TTS_READER_USE_CACHE", False)
    )
    cors_origins: tuple[str, ...] = ("http://127.0.0.1", "http://localhost")

    @property
    def root(self) -> Path:
        return paths.PROJECT_ROOT

    @property
    def data_dir(self) -> Path:
        return paths.data_dir()

    @property
    def local_host(self) -> str:
        """本机浏览器该打开的地址（监听 0.0.0.0 时是 127.0.0.1）。"""
        return net.local_host(self.host)

    @property
    def local_url(self) -> str:
        return f"http://{self.local_host}:{self.port}/"

    def lan_urls(self) -> tuple[str, ...]:
        """局域网其它机器可用的地址；仅本机监听时为空。"""
        return net.lan_urls(self.port, self.host)


settings = Settings()
