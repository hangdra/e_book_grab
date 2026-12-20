"""中文 / 阿拉伯数字解析和按原样式格式化的小工具（公共模块）。"""

from __future__ import annotations


_FULL_WIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")
_TO_FULL_WIDTH = str.maketrans("0123456789", "０１２３４５６７８９")

_DIGITS = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "壹": 1,
    "二": 2,
    "两": 2,
    "兩": 2,
    "贰": 2,
    "貳": 2,
    "三": 3,
    "叁": 3,
    "參": 3,
    "四": 4,
    "肆": 4,
    "五": 5,
    "伍": 5,
    "六": 6,
    "陆": 6,
    "陸": 6,
    "七": 7,
    "柒": 7,
    "八": 8,
    "捌": 8,
    "九": 9,
    "玖": 9,
}
_SMALL_UNITS = {"十": 10, "拾": 10, "百": 100, "佰": 100, "千": 1000, "仟": 1000}
_BIG_UNITS = {"万": 10000, "萬": 10000}
_CHINESE_DIGITS = "零一二三四五六七八九"
_SMALL_UNIT_NAMES = ("", "十", "百", "千")


def parse_number(raw: str) -> int | None:
    """把「620」「１２３」「一千二百三十四」「一〇一」解析成整数。"""
    text = (raw or "").translate(_FULL_WIDTH_DIGITS).strip().replace(" ", "")
    if not text:
        return None
    if text.isdigit():
        return int(text)
    if any(char in _SMALL_UNITS or char in _BIG_UNITS for char in text):
        total = 0
        section = 0
        number = 0
        for char in text:
            if char in _DIGITS:
                number = _DIGITS[char]
            elif char in _SMALL_UNITS:
                unit = _SMALL_UNITS[char]
                if number == 0:
                    number = 1
                section += number * unit
                number = 0
            elif char in _BIG_UNITS:
                section += number
                if section == 0:
                    section = 1
                total += section * _BIG_UNITS[char]
                section = 0
                number = 0
            else:
                return None
        return total + section + number
    if all(char in _DIGITS for char in text):
        # 「一〇一」这种不用单位、逐位写的数字。
        value = 0
        for char in text:
            value = value * 10 + _DIGITS[char]
        return value
    return None


def _section_to_chinese(number: int) -> str:
    """0 ~ 9999 转中文小写数字。"""
    if number <= 0:
        return ""
    parts: list[str] = []
    pending_zero = False
    for power, unit in ((1000, "千"), (100, "百"), (10, "十"), (1, "")):
        digit = (number // power) % 10
        if digit == 0:
            if parts:
                pending_zero = True
            continue
        if pending_zero:
            parts.append("零")
            pending_zero = False
        parts.append(_CHINESE_DIGITS[digit] + unit)
    text = "".join(parts)
    if text.startswith("一十"):
        text = text[1:]
    return text


def to_chinese(number: int, *, traditional: bool = False) -> str:
    big = "萬" if traditional else "万"
    if number < 0:
        return str(number)
    if number == 0:
        return "零"
    if number < 10000:
        return _section_to_chinese(number)
    if number < 100000000:
        high = number // 10000
        low = number % 10000
        text = _section_to_chinese(high) + big
        if low:
            if low < 1000:
                text += "零"
            text += _section_to_chinese(low)
        return text
    return str(number)


def format_number_like(value: int, original: str) -> str:
    """按原数字的写法（阿拉伯 / 全角 / 中文，简繁万）格式化新数字。"""
    text = (original or "").strip()
    if text and all(char in "0123456789" for char in text):
        return str(value)
    if text and all(char in "０１２３４５６７８９" for char in text):
        return str(value).translate(_TO_FULL_WIDTH)
    return to_chinese(value, traditional=("萬" in text))
