"""L2 分句：与前端 ``web/sentence-splitter.js`` 同一套规则。

这个模块是纯函数（不依赖模型 / 存储），主要规则见前端同名文件：
R1 引号括号内不切、R2 配对校验、R3 句末标点才切、R4 数字/文件名/缩写保护、
R5 连续句末标点、R6 自然停顿处软切、R7 带元数据返回。

逗号、顿号、冒号是句内停顿，不再单独成段；由 TTS 模型在整句里处理韵律。

后端 API 仍需对任意 ``/api/v1/tts`` 输入自行分句；把规则移植到这里是为了
让后端与阅读器前端在“哪些字算一句”上保持一致（缓存键与时间轴都依赖它）。
"""

from __future__ import annotations

from typing import Any, Iterable

DEFAULT_MAX_SEGMENT_CHARS = 160
MAX_LEN_DEFAULT = DEFAULT_MAX_SEGMENT_CHARS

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
_SYMMETRIC = {'"', "'"}
# R3：只在句末标点处切分。逗号/顿号/冒号留在句内，避免每个短停顿都重置语调。
_BOUNDARY = set(SENT_END)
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


def _next_part_start_ok(chars: list[str], k: int) -> bool:
    j = k
    while j < len(chars) and chars[j].isspace():
        j += 1
    return j >= len(chars) or _is_part_start(chars[j])


def _is_boundary(ch: str) -> bool:
    return ch in _BOUNDARY


def _is_apostrophe(chars: list[str], i: int, stack: list[dict[str, str]]) -> bool:
    ch = chars[i]
    prev = chars[i - 1] if i > 0 else None
    nxt = chars[i + 1] if i + 1 < len(chars) else None
    if ch == "’":
        if _is_ascii_alnum(prev) and _is_ascii_alnum(nxt):
            return True
        if stack and stack[-1]["ch"] == "‘":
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
    """扫描配对 / 嵌套关系并记录每个字符前后的引号括号深度。"""
    stack: list[dict[str, str]] = []
    depth_before = [0] * len(chars)
    depth_after = [0] * len(chars)
    max_depth = 0
    for i, ch in enumerate(chars):
        depth_before[i] = len(stack)
        if ch in _SYMMETRIC:
            if _is_apostrophe(chars, i, stack):
                depth_after[i] = len(stack)
                continue
            if stack and stack[-1]["ch"] == ch:
                stack.pop()
            else:
                stack.append({"ch": ch, "expected": ch})
        elif ch in _OPEN_TO_CLOSE:
            stack.append({"ch": ch, "expected": _OPEN_TO_CLOSE[ch]})
        elif ch in _CLOSERS:
            if ch == "’" and _is_apostrophe(chars, i, stack):
                depth_after[i] = len(stack)
                continue
            if not stack or stack[-1]["expected"] != ch:
                return {
                    "balanced": False,
                    "reason": "unexpected closer",
                    "depthBefore": depth_before,
                    "depthAfter": depth_after,
                    "maxDepth": max(max_depth, len(stack)),
                }
            stack.pop()
        depth_after[i] = len(stack)
        max_depth = max(max_depth, len(stack))
    if stack:
        return {
            "balanced": False,
            "reason": "unclosed opener",
            "depthBefore": depth_before,
            "depthAfter": depth_after,
            "maxDepth": max_depth,
        }
    return {
        "balanced": True,
        "depthBefore": depth_before,
        "depthAfter": depth_after,
        "maxDepth": max_depth,
    }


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


def _has_speakable(text: str) -> bool:
    return any(ch.isalnum() for ch in text)


def _soft_split_text(chars: list[str], max_chars: int) -> list[tuple[list[str], bool]]:
    if len(chars) <= max_chars:
        return [(chars, False)]
    parts: list[tuple[list[str], bool]] = []
    start = 0
    while len(chars) - start > max_chars:
        part = chars[start:]
        info = _scan_structure(part)
        limit = min(max_chars, len(part) - 1)
        cut = -1
        for k in range(limit, 0, -1):
            if not info["balanced"]:
                break
            if info["depthBefore"][k] != 0:
                continue
            next_char = part[k]
            prev_char = part[k - 1]
            if _is_whitespace(next_char):
                if _next_part_start_ok(part, k):
                    cut = k
                    break
            if prev_char in PARTICLES and _is_part_start(next_char):
                cut = k
                break
        if cut <= 0:
            break
        text = "".join(part[:cut]).strip()
        if text:
            parts.append((list(text), True))
        start += cut
    rest = "".join(chars[start:]).strip()
    if rest:
        parts.append((list(rest), bool(parts)))
    return parts or [(chars, False)]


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
    except (TypeError, ValueError):
        max_chars = DEFAULT_MAX_SEGMENT_CHARS
    if max_chars < 1:
        max_chars = DEFAULT_MAX_SEGMENT_CHARS
    text = "" if raw_text is None else str(raw_text)
    if not text.strip():
        return []
    chars = list(text)
    structure = _scan_structure(chars)

    if not structure["balanced"]:
        trimmed = text.strip()
        if not trimmed:
            return []
        return [_segment(trimmed, False, True, int(structure["maxDepth"]), 0)]

    raw_segments: list[str] = []
    buf: list[str] = []
    cursor = 0
    n = len(chars)
    while cursor < n:
        ch = chars[cursor]
        if ch in {"\n", "\r"} and structure["depthBefore"][cursor] == 0:
            if buf:
                raw_segments.append("".join(buf).strip())
                buf = []
            cursor += 1
            continue
        buf.append(ch)
        if (
            structure["depthBefore"][cursor] == 0
            and _is_boundary(ch)
            and not _is_protected_punctuation(chars, cursor)
        ):
            j = cursor + 1
            while (
                j < n
                and structure["depthBefore"][j] == 0
                and _is_boundary(chars[j])
                and not _is_protected_punctuation(chars, j)
            ):
                buf.append(chars[j])
                j += 1
            raw_segments.append("".join(buf).strip())
            buf = []
            cursor = j
            continue
        cursor += 1
    if buf:
        raw_segments.append("".join(buf).strip())

    result: list[dict[str, Any]] = []
    for raw in raw_segments:
        if not raw or not _has_speakable(raw):
            continue
        for part_chars, soft in _soft_split_text(list(raw), max_chars):
            part_text = "".join(part_chars).strip()
            if not part_text or not _has_speakable(part_text):
                continue
            info = _scan_structure(list(part_text))
            result.append(
                _segment(part_text, soft, False, int(info["maxDepth"]), len(result))
            )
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
    s = (sentence or "").rstrip("”’」』）)")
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
