"""Qwen3-TTS 采样参数：官方推荐值、规范化序列化与请求级覆盖。

“不稳定”排查的前提是参数必须显式传入并被记录，不能依赖模型默认值。本模块
只负责参数本身；真正的 RNG seed 由引擎在合成前 best-effort 应用，并在日志里
标注是否可复现（参见 engines/qwen3tts.py）。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from typing import Any, Mapping

# 官方 Qwen3-TTS 推荐采样配置。repetition_penalty 对 CustomVoice 克隆音色
# 是必需项（去掉它，小参数量化模型可能陷入循环而不是正常结束）。
OFFICIAL_DEFAULTS: dict[str, Any] = {
    "temperature": 0.9,
    "top_k": 50,
    "top_p": 1.0,
    "repetition_penalty": 1.05,
    "repetition_window": -1,
    "seed": 42,
}


def _env(name: str, default: str) -> str:
    return (os.environ.get(name) or default).strip()


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return float(default)


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(_env(name, str(default))))
    except ValueError:
        return int(default)


def _env_seed() -> int | None:
    raw = (os.environ.get("NOVEL_TTS_SEED") or "").strip()
    if not raw:
        return int(OFFICIAL_DEFAULTS["seed"])
    if raw.lower() in {"none", "null", "off", "random"}:
        return None
    try:
        return int(float(raw))
    except ValueError:
        return int(OFFICIAL_DEFAULTS["seed"])


def greedy_enabled() -> bool:
    return (os.environ.get("NOVEL_TTS_GREEDY") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


@dataclass(frozen=True)
class SamplingParams:
    temperature: float = 0.9
    top_k: int = 50
    top_p: float = 1.0
    repetition_penalty: float = 1.05
    repetition_window: int = -1
    seed: int | None = 42

    @classmethod
    def defaults(cls) -> "SamplingParams":
        """当前部署的默认参数（环境变量优先，未配置时用官方推荐值）。"""
        values = dict(OFFICIAL_DEFAULTS)
        values["temperature"] = _env_float("NOVEL_TTS_TEMPERATURE", values["temperature"])
        values["top_k"] = _env_int("NOVEL_TTS_TOP_K", values["top_k"])
        values["top_p"] = _env_float("NOVEL_TTS_TOP_P", values["top_p"])
        values["repetition_penalty"] = _env_float(
            "NOVEL_TTS_REPETITION_PENALTY", values["repetition_penalty"]
        )
        values["repetition_window"] = _env_int(
            "NOVEL_TTS_REPETITION_WINDOW", values["repetition_window"]
        )
        values["seed"] = _env_seed()
        params = cls(**values)
        if greedy_enabled():
            params = replace(params, top_k=1)
        return params.validate()

    @classmethod
    def coerce(
        cls,
        value: "SamplingParams | Mapping[str, Any] | None" = None,
        *,
        base: "SamplingParams | None" = None,
    ) -> "SamplingParams":
        """把请求里的可选覆盖合并到 base（默认是当前部署默认值）。"""
        if isinstance(value, SamplingParams):
            return value.validate()
        params = base or cls.defaults()
        if value is None:
            return params.validate()
        if not isinstance(value, Mapping):
            raise ValueError("sampling_params 必须是对象")
        data = params.as_dict()
        for key, raw in value.items():
            if key not in data:
                # 不认识的字段直接忽略，但保留 greedy 这类便捷开关
                continue
            if key == "seed" and (raw is None or raw == ""):
                data[key] = None
                continue
            try:
                if key in {"top_k", "repetition_window"}:
                    data[key] = int(raw)
                elif key == "seed":
                    data[key] = int(raw)
                else:
                    data[key] = float(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"sampling_params.{key} 不是合法数字") from exc
        return cls(**data).validate()

    def validate(self) -> "SamplingParams":
        if not (0.0 < float(self.temperature) <= 5.0):
            raise ValueError("temperature 必须在 (0, 5] 之间")
        if int(self.top_k) < 1:
            raise ValueError("top_k 必须 >= 1")
        if not (0.0 < float(self.top_p) <= 1.0):
            raise ValueError("top_p 必须在 (0, 1] 之间")
        if float(self.repetition_penalty) < 1.0:
            raise ValueError("repetition_penalty 必须 >= 1.0")
        if int(self.repetition_window) < -1:
            raise ValueError("repetition_window 只能是 -1 或非负整数")
        if self.seed is not None and int(self.seed) < 0:
            raise ValueError("seed 必须是非负整数或 null")
        return SamplingParams(
            temperature=float(self.temperature),
            top_k=int(self.top_k),
            top_p=float(self.top_p),
            repetition_penalty=float(self.repetition_penalty),
            repetition_window=int(self.repetition_window),
            seed=None if self.seed is None else int(self.seed),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "temperature": float(self.temperature),
            "top_k": int(self.top_k),
            "top_p": float(self.top_p),
            "repetition_penalty": float(self.repetition_penalty),
            "repetition_window": int(self.repetition_window),
            "seed": None if self.seed is None else int(self.seed),
        }

    def canonical(self) -> dict[str, Any]:
        """键排序 + 数值类型归一后的可复现参数快照。"""
        return {
            "repetition_penalty": round(float(self.repetition_penalty), 6),
            "repetition_window": int(self.repetition_window),
            "seed": None if self.seed is None else int(self.seed),
            "temperature": round(float(self.temperature), 6),
            "top_k": int(self.top_k),
            "top_p": round(float(self.top_p), 6),
        }

    def canonical_json(self) -> str:
        return json.dumps(
            self.canonical(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )

    def generation_kwargs(self) -> dict[str, Any]:
        """传给 qwen_tts.generate_* 的参数（seed / repetition_window 另行处理）。"""
        return {
            "do_sample": True,
            "top_k": int(self.top_k),
            "top_p": float(self.top_p),
            "temperature": float(self.temperature),
            "repetition_penalty": float(self.repetition_penalty),
        }
