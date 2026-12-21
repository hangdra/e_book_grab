"""预置音色池 + 随机抽样（seed 可复现、按属性过滤、去重）。"""

from __future__ import annotations

import json
import random
from functools import lru_cache
from pathlib import Path

from ..assets.model import VoiceAttributes
from ..platform import paths
from . import attributes as attrs_mod


def _pool_path() -> Path:
    return paths.assets_dir() / "voices_preset" / "pool.json"


@lru_cache(maxsize=1)
def _load_cached(mtime: float) -> list[dict]:
    path = _pool_path()
    data = json.loads(path.read_text(encoding="utf-8"))
    items = data.get("voices", data) if isinstance(data, dict) else data
    out: list[dict] = []
    for item in items:
        design = dict(item.get("design") or {})
        if item.get("speaker"):
            design["speaker"] = item["speaker"]
        if item.get("instruct"):
            design["instruct"] = item["instruct"]
        out.append(
            {
                "preset_id": item.get("preset_id") or item.get("id"),
                "name": item.get("name", "未命名"),
                "description": item.get("description", ""),
                "attributes": VoiceAttributes.from_dict(item.get("attributes")).to_dict(),
                "design": design,
                "tags": item.get("tags", []),
            }
        )
    return out


def pool_items() -> list[dict]:
    path = _pool_path()
    if not path.exists():
        return []
    return list(_load_cached(path.stat().st_mtime))


def pool_size() -> int:
    return len(pool_items())


def _score(item: dict, wanted: dict) -> int:
    a = item["attributes"]
    score = 0
    if wanted.get("gender"):
        score += 4 if a.get("gender") == wanted["gender"] else -10
    if wanted.get("age"):
        score += 2 if a.get("age") == wanted["age"] else -2
    if wanted.get("pitch"):
        score += 2 if a.get("pitch") == wanted["pitch"] else 0
    if wanted.get("pace"):
        score += 1 if a.get("pace") == wanted["pace"] else 0
    if wanted.get("use"):
        score += 1 if a.get("use") == wanted["use"] else 0
    wanted_timbre = set(wanted.get("timbre") or [])
    if wanted_timbre:
        score += 2 * len(wanted_timbre & set(a.get("timbre") or []))
    return score


def sample(wanted: dict | None, seed: int | None, count: int = 3) -> list[dict]:
    items = pool_items()
    if not items:
        return []
    rng = random.Random(seed)
    wanted = wanted or {}
    scored = [( _score(i, wanted), i) for i in items]
    scored.sort(key=lambda pair: pair[0], reverse=True)
    if wanted.get("gender"):
        filtered = [(s, i) for s, i in scored if i["attributes"].get("gender") == wanted["gender"]]
        if filtered:
            scored = filtered
    # 同分内部打乱，保证"换一批"能换
    groups: dict[int, list[dict]] = {}
    for score, item in scored:
        groups.setdefault(score, []).append(item)
    ordered: list[dict] = []
    for score in sorted(groups, reverse=True):
        group = groups[score][:]
        rng.shuffle(group)
        ordered.extend(group)

    picked: list[dict] = []
    seen: set[tuple] = set()
    for item in ordered:
        key = (item["attributes"].get("gender"), round(float(item["design"].get("f0", 0)), 0), item["name"])
        if key in seen:
            continue
        seen.add(key)
        attrs = VoiceAttributes.from_dict(item["attributes"])
        design = attrs_mod.design_for(attrs, seed=rng.randrange(0, 1 << 30))
        design.update({k: v for k, v in item["design"].items() if k != "seed"})
        picked.append(
            {
                "preset_id": item["preset_id"],
                "name": item["name"],
                "description": item["description"],
                "attributes": attrs.to_dict(),
                "design": design,
                "tags": item.get("tags", []),
            }
        )
        if len(picked) >= max(1, count):
            break

    # 池子太小就允许重复补足
    while 0 < len(picked) < count and ordered:
        base = ordered[len(picked) % len(ordered)]
        attrs = VoiceAttributes.from_dict(base["attributes"])
        picked.append(
            {
                "preset_id": base["preset_id"],
                "name": base["name"],
                "description": base["description"],
                "attributes": attrs.to_dict(),
                "design": attrs_mod.design_for(attrs, seed=rng.randrange(0, 1 << 30)),
                "tags": base.get("tags", []),
            }
        )
    return picked
