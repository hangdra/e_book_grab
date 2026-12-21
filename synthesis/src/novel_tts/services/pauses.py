"""服务端句末停顿配置（毫秒）。

配置只影响合成时写入 manifest 的 ``segments[].pause_after_ms``（以及交互合成音频
自己的句末停顿）；预生成语料不再把句末静音写进音频，由消费者按 manifest 自行停顿。
配置存 ``data/readaloud/pauses.json``，页面通过 ``/api/v1/reader/pauses`` 读写。
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..frontend.segment import DEFAULT_PAUSE_MS, PAUSE_SYMBOLS
from ..platform import paths

_FILE_NAME = "pauses.json"
_MIN_MS = 0
_MAX_MS = 10000
_LOCK = threading.RLock()
_CACHE: tuple[tuple[str, int, int], dict[str, int], str] | None = None

PAUSE_LABELS: dict[str, str] = {
    "。": "句号 。",
    "！": "感叹号 ！",
    "？": "问号 ？",
    "!": "英文感叹号 !",
    "?": "英文问号 ?",
    "…": "省略号 …",
    "‥": "两点省略 ‥",
    "；": "分号 ；",
    ";": "英文分号 ;",
    "，": "逗号 ，",
    ",": "英文逗号 ,",
    "、": "顿号 、",
    "：": "冒号 ：",
    ":": "英文冒号 :",
    ".": "英文句点 .",
    "default": "其他结束符（默认）",
    "empty": "空 / 仅闭引号",
}


def _path() -> Path:
    return paths.readaloud_dir() / _FILE_NAME


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_file() -> tuple[dict[str, int], str]:
    fp = _path()
    try:
        stat = fp.stat()
        sig = (str(fp), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return {}, ""
    global _CACHE
    with _LOCK:
        cached = _CACHE
        if cached and cached[0] == sig:
            return dict(cached[1]), cached[2]
        try:
            raw = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        pauses_raw = raw.get("pauses") if isinstance(raw, dict) else {}
        pauses = _normalize(pauses_raw, strict=False)
        updated_at = str(raw.get("updated_at") or "") if isinstance(raw, dict) else ""
        _CACHE = (sig, pauses, updated_at)
        return dict(pauses), updated_at


def _normalize(raw: Any, *, strict: bool) -> dict[str, int]:
    """把输入收敛成完整的“所有已知符号 + default + empty”表。"""
    if raw is not None and not isinstance(raw, dict):
        if strict:
            raise ValueError("pauses 必须是 {符号: 毫秒} 对象")
        raw = {}
    out = {key: int(value) for key, value in DEFAULT_PAUSE_MS.items()}
    if isinstance(raw, dict):
        for key, value in raw.items():
            if key not in DEFAULT_PAUSE_MS:
                if strict:
                    raise ValueError(f"不支持的句末符号: {key!r}")
                continue
            if isinstance(value, bool) or value is None:
                if strict:
                    raise ValueError(f"{key} 的停顿时长必须是毫秒整数")
                continue
            try:
                number = int(value)
            except (TypeError, ValueError) as exc:
                if strict:
                    raise ValueError(f"{key} 的停顿时长必须是毫秒整数") from exc
                continue
            if number < _MIN_MS or number > _MAX_MS:
                if strict:
                    raise ValueError(f"{key} 的停顿时长必须在 {_MIN_MS}~{_MAX_MS} 毫秒之间")
                number = max(_MIN_MS, min(_MAX_MS, number))
            out[key] = number
    return out


def current() -> dict[str, int]:
    """当前生效的“符号 → 毫秒”表（含 default / empty）。"""
    pauses, _updated = _read_file()
    return _normalize(pauses, strict=False)


def describe() -> dict:
    pauses, updated_at = _read_file()
    effective = _normalize(pauses, strict=False)
    symbols = [
        {"key": key, "label": PAUSE_LABELS.get(key, key), "default_ms": int(DEFAULT_PAUSE_MS[key])}
        for key in (*PAUSE_SYMBOLS, "default", "empty")
    ]
    return {
        "pauses": effective,
        "defaults": dict(DEFAULT_PAUSE_MS),
        "symbols": symbols,
        "updated_at": updated_at,
    }


def update(raw: Any) -> dict:
    """保存页面提交的符号 → 毫秒表；只接受已知符号与 0~10000 的整数。"""
    global _CACHE
    pauses = _normalize(raw, strict=True)
    fp = _path()
    fp.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "pauses": pauses, "updated_at": now_iso()}
    with _LOCK:
        tmp = fp.with_name(fp.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(fp)
        _CACHE = None
    return describe()


def reset() -> dict:
    """恢复默认停顿配置。"""
    return update(dict(DEFAULT_PAUSE_MS))
