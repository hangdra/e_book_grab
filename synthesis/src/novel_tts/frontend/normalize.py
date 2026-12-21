"""L1 文本规范化（最小实现）。

Mock 引擎不需要读数字，但真实引擎需要。这里先做保守替换，
后续接 WeTextProcessing/wetext 时替换本模块即可。
"""

from __future__ import annotations

import re

_SYMBOLS = {
    "&": "和",
    "@": "艾特",
    "→": "箭头",
    "←": "箭头",
    "℃": "摄氏度",
    "km/h": "公里每小时",
    "cm": "厘米",
    "mm": "毫米",
    "kg": "千克",
}

_DIGITS = "零一二三四五六七八九"


def _int_to_chinese(num: int) -> str:
    if num < 0:
        return "负" + _int_to_chinese(-num)
    if num < 10:
        return _DIGITS[num]
    if num < 20:
        return "十" + (_DIGITS[num % 10] if num % 10 else "")
    if num < 100:
        return _DIGITS[num // 10] + "十" + (_DIGITS[num % 10] if num % 10 else "")
    if num < 1000:
        rest = num % 100
        return _DIGITS[num // 100] + "百" + (_int_to_chinese(rest) if rest else "")
    if num < 10000:
        rest = num % 1000
        return _DIGITS[num // 1000] + "千" + (_int_to_chinese(rest) if rest else "")
    return str(num)


def normalize_for_speech(text: str) -> str:
    out = text
    for src, dst in _SYMBOLS.items():
        out = out.replace(src, dst)
    out = re.sub(r"(?<!\d)(\d{1,4})(?!\d)", lambda m: _int_to_chinese(int(m.group(1))), out)
    out = out.replace("%", "百分之")
    return out
