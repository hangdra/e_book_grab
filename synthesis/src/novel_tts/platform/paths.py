"""跨平台路径解析：默认全部落在项目目录内，拒绝 C 盘。"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

_THIS = Path(__file__).resolve()


def _detect_root() -> Path:
    env = os.environ.get("NOVEL_TTS_HOME")
    if env:
        return Path(env).expanduser().resolve()
    for cand in _THIS.parents:
        if (cand / "pyproject.toml").exists() or (cand / "PLAN.md").exists():
            return cand
    return Path.cwd().resolve()


PROJECT_ROOT = _detect_root()

_SERVER_ID: str | None = None


def _env_path(name: str, default: Path) -> Path:
    raw = os.environ.get(name)
    if raw:
        return Path(raw).expanduser().resolve()
    return default.resolve()


def data_dir() -> Path:
    return _env_path("NOVEL_TTS_DATA_DIR", PROJECT_ROOT / "data")


def server_id() -> str:
    """这个朗读服务实例的稳定 ID（存在 data/server-id.txt，重启不变）。"""
    global _SERVER_ID
    if _SERVER_ID:
        return _SERVER_ID
    path = data_dir() / "server-id.txt"
    value = ""
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        value = ""
    if not value:
        value = uuid.uuid4().hex
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value + "\n", encoding="utf-8")
        except OSError:
            pass
    _SERVER_ID = value
    return value


def cache_dir() -> Path:
    return _env_path("NOVEL_TTS_CACHE_DIR", PROJECT_ROOT / ".cache")


def tmp_dir() -> Path:
    return _env_path("NOVEL_TTS_TMP", PROJECT_ROOT / ".tmp")


def web_dir() -> Path:
    return PROJECT_ROOT / "web"


def assets_dir() -> Path:
    return PROJECT_ROOT / "assets"


def voices_dir() -> Path:
    return data_dir() / "voices"


def models_dir() -> Path:
    return data_dir() / "models"


def dict_dir() -> Path:
    return data_dir() / "dict"


def audio_cache_dir() -> Path:
    return data_dir() / "cache" / "audio"


def tts_cache_dir() -> Path:
    """句子级 SQLite 内容寻址缓存（新链路）。"""
    return data_dir() / "cache" / "tts"


def readaloud_dir() -> Path:
    """整本书预生成朗读数据的根目录（书在服务端有源文件时优先存到书旁边）。"""
    return data_dir() / "readaloud"


def logs_dir() -> Path:
    return data_dir() / "logs"


def run_dir() -> Path:
    return data_dir() / "run"


def exports_dir() -> Path:
    return _env_path("NOVEL_TTS_EXPORTS", PROJECT_ROOT / "exports")


def backups_dir() -> Path:
    return _env_path("NOVEL_TTS_BACKUPS", PROJECT_ROOT / "backups")


def sessions_dir() -> Path:
    return tmp_dir() / "sessions"


def candidates_dir() -> Path:
    return tmp_dir() / "candidates"


_REQUIRED = (
    data_dir,
    voices_dir,
    models_dir,
    dict_dir,
    audio_cache_dir,
    tts_cache_dir,
    readaloud_dir,
    logs_dir,
    run_dir,
    exports_dir,
    backups_dir,
    cache_dir,
    tmp_dir,
    sessions_dir,
    candidates_dir,
)


def ensure_dirs() -> list[Path]:
    created: list[Path] = []
    for fn in _REQUIRED:
        p = fn()
        if not p.exists():
            p.mkdir(parents=True, exist_ok=True)
            created.append(p)
    return created


def is_on_c_drive(path: Path) -> bool:
    if os.name != "nt":
        return False
    try:
        drive = path.resolve().drive.upper()
    except OSError:
        return False
    return drive == "C:"


def named_paths() -> list[tuple[str, Path]]:
    return [
        ("data", data_dir()),
        ("tmp", tmp_dir()),
        ("cache", cache_dir()),
        ("tts_cache", tts_cache_dir()),
        ("readaloud", readaloud_dir()),
        ("models", models_dir()),
        ("voices", voices_dir()),
        ("logs", logs_dir()),
        ("run", run_dir()),
        ("exports", exports_dir()),
        ("backups", backups_dir()),
    ]


def c_drive_paths() -> list[tuple[str, Path]]:
    return [(name, p) for name, p in named_paths() if is_on_c_drive(p)]


def strict_no_c() -> bool:
    return os.environ.get("NOVEL_TTS_STRICT_NO_C", "0").lower() in {"1", "true", "yes", "on"}


def assert_no_c_paths() -> None:
    bad = c_drive_paths()
    if bad and strict_no_c():
        detail = ", ".join(f"{n}={p}" for n, p in bad)
        raise RuntimeError(
            f"strict-no-c 模式下拒绝启动：以下路径在 C 盘（{detail}）。"
            "请先执行 scripts/env.ps1 或修正环境变量。"
        )
