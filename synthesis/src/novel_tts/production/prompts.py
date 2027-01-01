"""Read versioned recording defaults once per service process."""
import json
from functools import cache
from pathlib import Path


def load_defaults(path):
    try:
        config = json.loads(path.read_text(encoding="utf-8-sig"))
        items, directions = config["items"], config["directions"]
        slots = [f"{group}{i}" for group in "ABCD" for i in range(1, 4)]
        for values, keys, limit in ((items, slots, 500), (directions, "ABCD", 120)):
            if not isinstance(values, dict) or set(values) != set(keys):
                raise ValueError(f"需要以下键：{', '.join(keys)}")
            for key, value in values.items():
                if not isinstance(value, str) or not value.strip() or len(value) > limit:
                    raise ValueError(f"{key} 需填写 1–{limit} 字")
        return {key: items[key] for key in slots}, directions
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"录音题稿配置错误 {path}: {exc}") from exc


@cache
def defaults(version):
    return load_defaults(Path(__file__).with_name(f"prompts.v{version}.json"))
