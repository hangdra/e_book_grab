"""L0 清洗：全半角、零宽字符、引号、空白。"""

from __future__ import annotations

import re

_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_MULTI_BLANK = re.compile(r"\n{3,}")
_MULTI_SPACE = re.compile(r"[ \t\u3000]{2,}")


def clean_text(text: str) -> str:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = _ZERO_WIDTH.sub("", text)
    text = text.replace("“", "“").replace("”", "”").replace("‘", "‘").replace("’", "’")
    text = text.replace("——", "——").replace("...", "……")
    text = _MULTI_SPACE.sub(" ", text)
    text = _MULTI_BLANK.sub("\n\n", text)
    return text.strip()


def paragraph_split(text: str) -> list[str]:
    return [p.strip() for p in clean_text(text).split("\n") if p.strip()]
