"""Readings shared by capture and later candidate review."""
from difflib import SequenceMatcher
import re
import unicodedata

import numpy as np

from ..services import sense_check

READING_RULE = 3
_ALIASES = str.maketrans({
    "〇":"零", "幺":"一", "壹":"一", "贰":"二", "貳":"二", "叁":"三", "參":"三",
    "肆":"四", "伍":"五", "陆":"六", "陸":"六", "柒":"七", "捌":"八", "玖":"九",
    "拾":"十", "佰":"百", "仟":"千", "萬":"万", "億":"亿", "點":"点",
})
_DIGITS = "零一二三四五六七八九"
_SERIAL = re.compile(r"[零一二三四五六七八九]{2,}")
_NUMERIC_TOKEN = re.compile(r"[〇幺壹贰貳叁參肆伍陆陸柒捌玖拾佰仟萬億零一二三四五六七八九十百千万亿两兩]+")


def reading(text):
    """Return a spoken form and source interval for each expanded character."""
    chars, spans = [], []
    for i, char in enumerate(text):
        for c in unicodedata.normalize("NFKC", char).casefold():
            chars.append(c)
            spans.append((i, i+1))
    raw = "".join(chars)
    raw = re.sub(r"(?<![第零〇一二三四五六七八九十百千万亿点])[两兩]", "二", raw)
    words, offsets = [], []
    for m in re.finditer(r"[0-9]+(?:\.[0-9]+)?(?:[ \t]*%)?|.", raw, re.S):
        token = m[0]
        if token[0] in "0123456789":
            percent = token.endswith("%")
            number = token.rstrip("% \t")
            token = ("百分之" if percent else "") + sense_check._numbers(number, "")
        words.append(token)
        offsets.extend([(spans[m.start()][0], spans[m.end()-1][1])] * len(token))
    return "".join(words), offsets


def numeric_reading(text, other):
    integers = set(re.findall(r"[0-9]+", unicodedata.normalize("NFKC", other)))
    def normalize(match):
        token = match[0]
        normalized = token.translate(_ALIASES)
        if len(token)==1 and token in "伍陆陸參拾":
            value = "10" if normalized=="十" else str(_DIGITS.index(normalized))
            if value not in integers or token in other:
                return token
        return normalized

    spoken, spans = reading(_NUMERIC_TOKEN.sub(normalize,text).replace("點","点"))
    for match in reversed(list(re.finditer(r"(?<![零一二三四五六七八九十百千万亿点])一十",spoken))):
        start = match.start()
        spans[start:start+2] = [(spans[start][0],spans[start+1][1])]
        spoken = spoken[:start]+spoken[start+1:]
    # Only expand digit-by-digit readings backed by an Arabic integer in the other line.
    for match in reversed(list(_SERIAL.finditer(spoken))):
        start, end = match.span()
        if start and spoken[start-1] in "点十百千万亿":
            continue
        digits = "".join(str(_DIGITS.index(c)) for c in match[0])
        if digits not in integers:
            continue
        words = sense_check._numbers(digits, "")
        if words != match[0]:
            spoken = spoken[:start]+words+spoken[end:]
            spans[start:end] = [(spans[start][0], spans[end-1][1])] * len(words)
    return spoken, spans


def compare(expected, heard):
    if re.search(r"\d",expected+heard):
        a, oa = numeric_reading(expected,heard)
        b, ob = numeric_reading(heard,expected)
    else:
        a, oa = reading(expected)
        b, ob = reading(heard)
    result = dict(expected=expected, heard=heard, reading=a, actual=b, differences=[], rule=READING_RULE)
    if not any(c.isalnum() for c in b):
        return dict(result, verdict="无结果")
    if not expected.strip():
        return dict(result, verdict="自由转写，未核对")
    if sense_check.matches(a, b):
        return dict(result, verdict="读法一致")

    def units(text, offsets):
        return [(c, span) for c, span in zip(text, offsets) if c.isalnum()]

    left, right = units(a, oa), units(b, ob)

    def interval(items, start, end, length):
        # An insertion inside an expanded number belongs to the whole source token.
        if start == end and 0 < start < len(items) and items[start-1][1] == items[start][1]:
            return list(items[start][1])
        lo = items[start][1][0] if start < len(items) else length
        return [lo, items[end-1][1][1] if end > start else lo]

    matcher = SequenceMatcher(None, [c for c,_ in left], [c for c,_ in right], autojunk=False)
    for op, i, j, k, l in matcher.get_opcodes():
        if op == "equal":
            continue
        src = interval(left, i, j, len(expected))
        dst = interval(right, k, l, len(heard))
        if op == "replace" and sense_check.matches("".join(c for c,_ in left[i:j]), "".join(c for c,_ in right[k:l])):
            continue
        result["differences"].append(dict(kind={"replace":"疑似错读","insert":"疑似多读","delete":"疑似漏读"}[op],
                                          source=src, target=dst, text=expected[slice(*src)], transcript=heard[slice(*dst)]))
    return dict(result, verdict="请听音复核")


def transcribe(x, rate, expected):
    if not x.size or np.max(np.abs(x)) < .001:
        return dict(verdict="无有效电平，请检查麦克风后重录", heard=None)
    try:
        heard = sense_check.recognize(x, rate)
    except Exception:
        return dict(verdict="识别失败，请检查模型和音频后重新运行", heard=None)
    return compare(expected, heard)
