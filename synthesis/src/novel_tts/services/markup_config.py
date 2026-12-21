"""按引擎持久化的内联标记 / 对白识别能力配置。

配置文件存放在 ``data/readaloud/inline-markup.json``，内容形如::

    {
      "version": 2,
      "engines": {"qwen3tts": false, "mlx": false, "mock": true},
      "default": true,
      "quote_aware": {"qwen3tts": true, "mlx": true, "mock": true},
      "quote_default": true,
      "updated_at": "2026-..."
    }

- ``engines[engine_name]``：该引擎是否启用内联情绪标记（即是否把情绪转成
  ``instruct``、是否按标记切分片段）。为 ``false`` 时语气处理阶段整体跳过：
  不自动分析对白、不按标记切分、不生成 instruct，只剥离已知标签。
- ``quote_aware[engine_name]``：该引擎是否能把双引号内的一段完整对白当作
  一个连续语句处理。为 ``true`` 且文本没有内联标签时，合成前会按对白 / 旁白
  边界切成完整片段（对白引号不被拆开）；为 ``false`` 时沿用原来的长度逻辑。

未列出的引擎分别使用 ``default`` / ``quote_default``。
默认值按当前模型能力给出：0.6B Qwen3-TTS CustomVoice / Base 不支持 instruct，
MLX 0.6B 也按不支持处理；但当前语音模型都能把完整双引号内容作为普通文本
读出来，所以 quote-aware 默认开启，后续遇到不能识别的引擎可在配置里关掉。
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..platform import paths

_FILE_NAME = "inline-markup.json"
_CONFIG_VERSION = 2
_DEFAULT_ENGINES: dict[str, bool] = {
    "qwen3tts": False,
    "mlx": False,
    "mock": True,
}
_DEFAULT_FOR_UNLISTED = True
_DEFAULT_QUOTE_AWARE: dict[str, bool] = {
    "qwen3tts": True,
    "mlx": True,
    "mock": True,
}
_DEFAULT_QUOTE_FOR_UNLISTED = True
_LOCK = threading.RLock()
_CACHE: (
    tuple[
        tuple[str, int, int],
        dict[str, bool],
        bool,
        dict[str, bool],
        bool,
        str,
    ]
    | None
) = None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def path() -> Path:
    return paths.readaloud_dir() / _FILE_NAME


def _defaults() -> dict[str, Any]:
    return {
        "version": _CONFIG_VERSION,
        "engines": dict(_DEFAULT_ENGINES),
        "default": bool(_DEFAULT_FOR_UNLISTED),
        "quote_aware": dict(_DEFAULT_QUOTE_AWARE),
        "quote_default": bool(_DEFAULT_QUOTE_FOR_UNLISTED),
    }


def _normalize_map(
    raw: Any,
    defaults: dict[str, bool],
    *,
    field: str,
    strict: bool,
) -> dict[str, bool]:
    out = dict(defaults)
    if raw is None:
        return out
    if not isinstance(raw, dict):
        if strict:
            raise ValueError(f"{field} 必须是 {{引擎名: true/false}} 对象")
        return out
    for key, value in raw.items():
        name = str(key or "").strip().lower()
        if not name:
            if strict:
                raise ValueError("引擎名不能为空")
            continue
        if isinstance(value, bool):
            out[name] = value
            continue
        if strict:
            raise ValueError(f"{name} 的 {field} 开关必须是 true 或 false")
    return out


def _normalize(
    raw: Any, *, strict: bool
) -> tuple[dict[str, bool], bool, dict[str, bool], bool]:
    """把文件内容收敛成完整的引擎开关表；非法值按默认处理或拒绝。"""
    engines = dict(_DEFAULT_ENGINES)
    default = bool(_DEFAULT_FOR_UNLISTED)
    quote_aware = dict(_DEFAULT_QUOTE_AWARE)
    quote_default = bool(_DEFAULT_QUOTE_FOR_UNLISTED)
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("配置必须是 JSON 对象")
        return engines, default, quote_aware, quote_default

    value_default = raw.get("default")
    if isinstance(value_default, bool):
        default = value_default
    elif value_default is not None and strict:
        raise ValueError("default 必须是 true 或 false")
    value_quote_default = raw.get("quote_default")
    if isinstance(value_quote_default, bool):
        quote_default = value_quote_default
    elif value_quote_default is not None and strict:
        raise ValueError("quote_default 必须是 true 或 false")

    engines = _normalize_map(
        raw.get("engines"), _DEFAULT_ENGINES, field="engines", strict=strict
    )
    quote_aware = _normalize_map(
        raw.get("quote_aware"),
        _DEFAULT_QUOTE_AWARE,
        field="quote_aware",
        strict=strict,
    )
    return engines, default, quote_aware, quote_default


def _read_file() -> tuple[dict[str, bool], bool, dict[str, bool], bool, str]:
    fp = path()
    try:
        stat = fp.stat()
        sig = (str(fp), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (
            dict(_DEFAULT_ENGINES),
            bool(_DEFAULT_FOR_UNLISTED),
            dict(_DEFAULT_QUOTE_AWARE),
            bool(_DEFAULT_QUOTE_FOR_UNLISTED),
            "",
        )
    global _CACHE
    with _LOCK:
        cached = _CACHE
        if cached and cached[0] == sig:
            return dict(cached[1]), cached[2], dict(cached[3]), cached[4], cached[5]
        try:
            raw = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        engines, default, quote_aware, quote_default = _normalize(raw, strict=False)
        updated_at = str(raw.get("updated_at") or "") if isinstance(raw, dict) else ""
        _CACHE = (sig, engines, default, quote_aware, quote_default, updated_at)
        return dict(engines), default, dict(quote_aware), quote_default, updated_at


def _lookup(
    mapping: dict[str, bool],
    default: bool,
    engine_name: str | None,
) -> bool:
    name = str(engine_name or "").strip().lower()
    if not name:
        return bool(default)
    if name in mapping:
        return bool(mapping[name])
    return bool(default)


def enabled(engine_name: str | None) -> bool:
    """该引擎是否启用内联标记（情绪 instruct / 按标记切分）。"""
    engines, default, _quote, _quote_default, _updated = _read_file()
    return _lookup(engines, default, engine_name)


def quote_aware(engine_name: str | None) -> bool:
    """该引擎是否能把双引号内的一段内容识别为连续对白并单独成段。"""
    _engines, _default, quote_map, quote_default, _updated = _read_file()
    return _lookup(quote_map, quote_default, engine_name)


def _write(
    engines: dict[str, bool],
    default: bool,
    quote_aware: dict[str, bool],
    quote_default: bool,
) -> None:
    global _CACHE
    fp = path()
    fp.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": _CONFIG_VERSION,
        "engines": dict(sorted(engines.items())),
        "default": bool(default),
        "quote_aware": dict(sorted(quote_aware.items())),
        "quote_default": bool(quote_default),
        "updated_at": now_iso(),
    }
    with _LOCK:
        tmp = fp.with_name(fp.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(fp)
        _CACHE = None


def ensure_file() -> Path:
    """配置文件不存在（或还是旧格式）时落盘一份当前默认配置。"""
    fp = path()
    with _LOCK:
        if not fp.exists():
            _write(
                dict(_DEFAULT_ENGINES),
                bool(_DEFAULT_FOR_UNLISTED),
                dict(_DEFAULT_QUOTE_AWARE),
                bool(_DEFAULT_QUOTE_FOR_UNLISTED),
            )
            return fp
        try:
            raw = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
        if not isinstance(raw, dict) or raw.get("version") != _CONFIG_VERSION:
            engines, default, quote, quote_default = _normalize(raw, strict=False)
            _write(engines, default, quote, quote_default)
    return fp


def describe() -> dict[str, Any]:
    """给 API/页面查看当前配置；缺失字段按默认值补齐。"""
    fp = ensure_file()
    engines, default, quote_aware, quote_default, updated_at = _read_file()
    return {
        "version": _CONFIG_VERSION,
        "engines": engines,
        "default": default,
        "quote_aware": quote_aware,
        "quote_default": quote_default,
        "defaults": {
            "engines": dict(_DEFAULT_ENGINES),
            "default": bool(_DEFAULT_FOR_UNLISTED),
            "quote_aware": dict(_DEFAULT_QUOTE_AWARE),
            "quote_default": bool(_DEFAULT_QUOTE_FOR_UNLISTED),
        },
        "path": str(fp),
        "updated_at": updated_at,
    }


def _validate_map_update(values: dict[str, bool] | None, field: str) -> None:
    if values is None:
        return
    if not isinstance(values, dict):
        raise ValueError(f"{field} 必须是 {{引擎名: true/false}} 对象")
    for key, value in values.items():
        name = str(key or "").strip().lower()
        if not name:
            raise ValueError("引擎名不能为空")
        if not isinstance(value, bool):
            raise ValueError(f"{name} 的 {field} 开关必须是 true 或 false")


def update(
    engines: dict[str, bool] | None = None,
    *,
    default: bool | None = None,
    quote_aware: dict[str, bool] | None = None,
    quote_default: bool | None = None,
) -> dict[str, Any]:
    """部分更新引擎开关并原子写回文件。"""
    current_engines, current_default, current_quote, current_quote_default, _u = (
        _read_file()
    )
    merged = dict(current_engines)
    if engines is not None:
        _validate_map_update(engines, "engines")
        for key, value in engines.items():
            merged[str(key).strip().lower()] = bool(value)
    if default is not None:
        if not isinstance(default, bool):
            raise ValueError("default 必须是 true 或 false")
        current_default = default
    merged_quote = dict(current_quote)
    if quote_aware is not None:
        _validate_map_update(quote_aware, "quote_aware")
        for key, value in quote_aware.items():
            merged_quote[str(key).strip().lower()] = bool(value)
    if quote_default is not None:
        if not isinstance(quote_default, bool):
            raise ValueError("quote_default 必须是 true 或 false")
        current_quote_default = quote_default
    _write(
        merged,
        bool(current_default),
        merged_quote,
        bool(current_quote_default),
    )
    return describe()


def reset() -> dict[str, Any]:
    """恢复默认配置（重新写回默认开关表）。"""
    _write(
        dict(_DEFAULT_ENGINES),
        bool(_DEFAULT_FOR_UNLISTED),
        dict(_DEFAULT_QUOTE_AWARE),
        bool(_DEFAULT_QUOTE_FOR_UNLISTED),
    )
    return describe()
