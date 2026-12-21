"""L3 注音：pypinyin（软依赖，装不上就降级为空）。"""

from __future__ import annotations

from functools import lru_cache


@lru_cache(maxsize=1)
def _pypinyin():
    try:
        import pypinyin  # noqa: PLC0415

        return pypinyin
    except Exception:
        return None


def available() -> bool:
    return _pypinyin() is not None


def pinyin_list(text: str) -> list[dict]:
    """逐字注音；非汉字返回 pinyin=None。"""
    pp = _pypinyin()
    if pp is None:
        return [{"char": ch, "pinyin": None} for ch in text]
    out: list[dict] = []
    for ch in text:
        if not ("\u4e00" <= ch <= "\u9fff"):
            out.append({"char": ch, "pinyin": None})
            continue
        try:
            py = pp.lazy_pinyin(ch, style=pp.Style.TONE3, neutral_tone_with_five=True)[0]
        except Exception:
            py = None
        out.append({"char": ch, "pinyin": py})
    return out
