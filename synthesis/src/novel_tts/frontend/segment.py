"""L2 分句：与前端 ``web/sentence-splitter.js`` 同一套规则。

这个模块是纯函数（不依赖模型 / 存储），主要规则见前端同名文件：
仅保护已配对的区间。超长时优先句末、次级标点、空白和助词，最后按码点硬切。

后端 API 仍需对任意 ``/api/v1/tts`` 输入自行分句；把规则移植到这里是为了
让后端与阅读器前端在“哪些字算一句”上保持一致（缓存键与时间轴都依赖它）。
"""

from __future__ import annotations

from typing import Any

DEFAULT_MAX_SEGMENT_CHARS = 160
MAX_LEN_DEFAULT = DEFAULT_MAX_SEGMENT_CHARS
# Separate from the MD5 formula version: invalidate derived segmentation only.
SPLITTER_VERSION = 5

SENT_END = "。！？!?…‥；;."
CLOSERS = "”’」』）)"
SECONDARY = "，,、：:"
PARTICLES = "的了着"
_PART_START_OPENERS = set("“”‘’\"'「」『』《》〈〉【〔（([{")

#: 句末停顿（毫秒）按“去掉句尾闭引号 / 闭括号后的最后一个字符”分别配置。
#: ``default`` 是未列出的结束符，``empty`` 是去掉闭引号后没有剩余文字的情况。
PAUSE_SYMBOLS: tuple[str, ...] = (
    "。", "！", "？", "!", "?", "…", "‥", "；", ";",
    "，", ",", "、", "：", ":", ".",
)
DEFAULT_PAUSE_MS: dict[str, int] = {
    "。": 420,
    "！": 380,
    "？": 380,
    "!": 380,
    "?": 380,
    "…": 600,
    "‥": 220,
    "；": 350,
    ";": 350,
    "，": 180,
    ",": 180,
    "、": 180,
    "：": 180,
    ":": 180,
    ".": 220,
    "default": 220,
    "empty": 200,
}

_OPEN_TO_CLOSE = {
    "“": "”",
    "‘": "’",
    "「": "」",
    "『": "』",
    "《": "》",
    "〈": "〉",
    "【": "】",
    "〔": "〕",
    "（": "）",
    "(": ")",
    "[": "]",
    "{": "}",
}
_CLOSERS = {v: k for k, v in _OPEN_TO_CLOSE.items()}
_ABBREVIATIONS = {
    "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc",
    "fig", "no", "vol", "inc", "ltd", "co", "corp", "e.g", "i.e", "a.m", "p.m",
}


def _is_ascii_alnum(ch: str | None) -> bool:
    return bool(ch) and ch.isascii() and ch.isalnum()


def _is_digit(ch: str | None) -> bool:
    return bool(ch) and "0" <= ch <= "9"


def _is_whitespace(ch: str | None) -> bool:
    return bool(ch) and ch.isspace()


def _is_part_start(ch: str | None) -> bool:
    """句子（软切子段）不能以逗号/句号等符号开头；只允许文字或引号/括号开头。"""
    return bool(ch) and (ch.isalnum() or ch in _PART_START_OPENERS)


def _is_apostrophe(chars: list[str], i: int, stack: list[dict[str, str]]) -> bool:
    ch = chars[i]
    prev = chars[i - 1] if i > 0 else None
    nxt = chars[i + 1] if i + 1 < len(chars) else None
    if ch == "’":
        if _is_ascii_alnum(prev) and _is_ascii_alnum(nxt):
            return True
        if stack and stack[-1]["expected"] == "’":
            return False
        return _is_ascii_alnum(prev) or _is_ascii_alnum(nxt)
    if ch != "'":
        return False
    if _is_ascii_alnum(prev) and _is_ascii_alnum(nxt):
        return True
    if stack and stack[-1]["ch"] == "'":
        return False
    return _is_ascii_alnum(prev) and not stack


def _scan_structure(chars: list[str]) -> dict[str, Any]:
    # 只给成功配对的区间累计深度，漏掉一个引号不会屏蔽后文。
    stack = []
    delta = [0] * (len(chars) + 1)
    balanced = True
    aliases = {'"': '”', "'": '’', '＂': '”', '＇': '’'}
    for i, ch in enumerate(chars):
        if ch in {"'", "’"} and _is_apostrophe(chars, i, stack):
            continue
        if ch in _OPEN_TO_CLOSE:
            stack.append(dict(ch=ch, expected=_OPEN_TO_CLOSE[ch], start=i))
        elif ch in aliases or ch in _CLOSERS:
            expected = aliases.get(ch, ch)
            if stack and stack[-1]["expected"] == expected:
                delta[stack.pop()["start"] + 1] += 1
                delta[i + 1] -= 1
            elif ch in aliases:
                stack.append(dict(ch=ch, expected=expected, start=i))
            else:
                balanced = False
    for i in range(1, len(delta)):
        delta[i] += delta[i - 1]
    return {"balanced": balanced and not stack, "depthBefore": delta,
            "depthAfter": delta[1:], "maxDepth": max(delta)}


def _word_before(chars: list[str], dot_index: int) -> str:
    i = dot_index - 1
    out = ""
    while i >= 0 and (chars[i].isascii() and (chars[i].isalpha() or chars[i] == ".")):
        out = chars[i] + out
        i -= 1
    return out


def _is_abbreviation(chars: list[str], i: int) -> bool:
    if chars[i] != "." or i == 0:
        return False
    word = _word_before(chars, i)
    if not word:
        return False
    if word.lower() in _ABBREVIATIONS:
        return True
    import re

    if re.fullmatch(r"([A-Za-z]\.)+[A-Za-z]", word):
        return True
    if re.fullmatch(r"[A-Z]", word):
        nxt = chars[i + 1] if i + 1 < len(chars) else None
        return not nxt or _is_whitespace(nxt) or nxt in {'"', "“"}
    return False


def _is_protected_punctuation(chars: list[str], i: int) -> bool:
    ch = chars[i]
    prev = chars[i - 1] if i > 0 else None
    nxt = chars[i + 1] if i + 1 < len(chars) else None
    if ch == ".":
        if _is_ascii_alnum(prev) and _is_ascii_alnum(nxt):
            return True
        if _is_digit(nxt) and (not prev or _is_whitespace(prev) or prev in {"(", "（"}):
            return True
        if _is_abbreviation(chars, i):
            return True
    if ch == "," and _is_digit(prev) and _is_digit(nxt):
        return True
    if ch == ":" and _is_digit(prev) and _is_digit(nxt):
        return True
    if ch == ":" and nxt == "/" and i + 2 < len(chars) and chars[i + 2] == "/":
        return True
    if ch == ":" and _is_ascii_alnum(prev) and nxt in {"\\", "/"}:
        return True
    return False


def _soft_split_text(chars: list[str], max_chars: int) -> list[tuple[list[str], bool]]:
    if len(chars) <= max_chars:
        return [(chars, False)]
    depth = _scan_structure(chars)["depthBefore"]
    # Consider the end of a whole punctuation/closer cluster, never the middle
    # of e.g. ？！”. Only a hard cut with no usable earlier boundary can break it.
    pauses = {}
    rank = 0
    first = 0
    for j, ch in enumerate(chars):
        if ch in SENT_END + SECONDARY and not _is_protected_punctuation(chars, j):
            if not rank:
                first = j
            rank = max(rank, 5 if ch in SENT_END else 3)
        elif rank and (ch in _CLOSERS or depth[j + 1] < depth[j]):
            continue
        else:
            if rank:
                pauses[j] = (first, rank)
            rank = 0
    if rank:
        pauses[len(chars)] = (first, rank)
    parts = []
    start = 0
    while len(chars) - start > max_chars:
        cut = start + max_chars
        best = 0
        for k in range(cut, start, -1):
            prev = chars[k - 1]
            pause = pauses.get(k)
            if pause and pause[0] >= start:
                rank = pause[1]
            elif (prev.isspace() or prev in PARTICLES) and _is_part_start(chars[k]):
                rank = 1
            else:
                continue
            rank += int(depth[k] == 0)
            if rank > best:
                best, cut = rank, k
        parts.append((chars[start:cut], True))
        start = cut
    parts.append((chars[start:], True))
    return parts


def _segment(
    text: str,
    soft_split: bool,
    unbalanced: bool,
    quote_depth: int,
    index: int,
) -> dict[str, Any]:
    # 键名与前端返回结构保持一致，便于 JS/Python 对拍
    return {
        "text": text,
        "index": index,
        "softSplit": bool(soft_split),
        "unbalanced": bool(unbalanced),
        "quoteDepth": quote_depth,
    }


def split_text_to_segments(
    raw_text: str,
    *,
    max_segment_chars: int = DEFAULT_MAX_SEGMENT_CHARS,
) -> list[dict[str, Any]]:
    """按 R1–R7 分句，返回带元数据的 segment 列表。"""
    try:
        max_chars = int(max_segment_chars)
    except (TypeError, ValueError, OverflowError):
        max_chars = DEFAULT_MAX_SEGMENT_CHARS
    if max_chars < 1:
        max_chars = DEFAULT_MAX_SEGMENT_CHARS
    text = "" if raw_text is None else str(raw_text)
    chars = list(text)
    structure = _scan_structure(chars)
    depth = structure["depthBefore"]
    result = []
    start = i = 0
    n = len(chars)
    while i < n:
        ch = chars[i]
        i += 1
        if ch in SENT_END and not _is_protected_punctuation(chars, i - 1):
            while i < n:
                c = chars[i]
                if c in SENT_END and not _is_protected_punctuation(chars, i):
                    i += 1
                elif c in _CLOSERS or depth[i + 1] < depth[i]:
                    i += 1
                else:
                    break
        elif ch not in "\r\n" and i < n:
            continue
        if depth[i]:
            continue
        while i < n and chars[i].isspace():
            i += 1
        for part, soft in _soft_split_text(chars[start:i], max_chars):
            info = _scan_structure(part)
            result.append(_segment("".join(part), soft, not structure["balanced"],
                                   info["maxDepth"], len(result)))
        start = i
    # A final protected interval or OCR anomaly must never drop a suffix.
    if start < n:
        for part, soft in _soft_split_text(chars[start:], max_chars):
            info = _scan_structure(part)
            result.append(_segment("".join(part), soft, not structure["balanced"],
                                   info["maxDepth"], len(result)))
    return result


def split_sentences(text: str, max_len: int = MAX_LEN_DEFAULT) -> list[str]:
    """兼容旧调用：返回 segment 文本列表。"""
    return [
        item["text"]
        for item in split_text_to_segments(text, max_segment_chars=max_len)
    ]


def pause_after_ms(sentence: str, pauses: dict[str, int] | None = None) -> int:
    """句末标点 → 停顿时长（毫秒）。``pauses`` 可传自定义的“符号 → 毫秒”表。"""
    config = pauses if pauses is not None else DEFAULT_PAUSE_MS
    s = (sentence or "").rstrip().rstrip(CLOSERS + "】〕》〉]}＂＇\"'")
    if not s:
        return max(0, int(config.get("empty", DEFAULT_PAUSE_MS["empty"])))
    last = s[-1]
    if last in config:
        value = config[last]
    else:
        value = config.get("default", DEFAULT_PAUSE_MS["default"])
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return int(DEFAULT_PAUSE_MS.get(last, DEFAULT_PAUSE_MS["default"]))
