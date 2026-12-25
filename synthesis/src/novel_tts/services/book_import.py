"""TXT 电子书导入：分章 / 分句 / 书籍 book_id。

规则与阅读器（ebook-library/ds2V2.html）以及 ebook-library/bookid.py 保持一致：
章节顺序、章节标题、句子边界、book_md5 / chapter_md5 才能与服务端已有语料对齐。
"""

from __future__ import annotations

import hashlib
import re

from ..frontend import segment

NUM = "0-9零一二三四五六七八九十百千万两〇"
_VOLUME_RE = re.compile(r"^(第[" + NUM + r"]{1,12}[卷集部篇]|[上中下序终]卷)([^\n]{0,30})\Z")
_CHAPTER_RE = re.compile(
    r"^(第[" + NUM + r"]{1,12}[章节回话幕]|序章|楔子|引子|前言|序言|后记|尾声|终章|番外|正文)"
    r"([^\n]{0,30})\Z"
)
_INDENT_RE = re.compile(
    r"^[\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]"
)
#: 缩进结构里顶格标题行的长度上限；更长的顶格行是漏了缩进的正文，
#: 不能当成章节标题（例如换行/引号排版产生的长句）。
_MAX_HEADING_CHARS = 60
_CHAPTER_VERSION_RE = re.compile(r"\r\n|\r|\n")

#: 与 JS String.prototype.trim 对齐的字符集
_JS_WS = (
    "\t\n\v\f\r \u00a0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000\ufeff"
)
_JS_SPACE_RE = re.compile(
    r"[\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+"
)


def js_trim(text: str) -> str:
    return (text or "").strip(_JS_WS)


def utf16_units(text: str) -> list[int]:
    raw = (text or "").encode("utf-16-le", "surrogatepass")
    return [raw[i] | (raw[i + 1] << 8) for i in range(0, len(raw), 2)]


def utf16_len(text: str) -> int:
    return len((text or "").encode("utf-16-le", "surrogatepass")) // 2


# Content ID policy lives in one backend helper, also used by reader/crawler.
from .identity import book_id_from_md5


def book_md5_for(name: str, chapters: list[dict]) -> str:
    """Backward-compatible fingerprint of the actual chapter/sentence geometry."""
    texts = ["\n".join(chapter_sentences(chapter)) for chapter in (chapters or [])]
    return hashlib.md5("\n\n".join(texts).encode("utf-8")).hexdigest()


def book_id_for(name: str, chapters: list[dict]) -> str:
    """Current content address includes splitter rule signature, not the name."""
    return book_id_from_md5(book_md5_for(name, chapters))


def _score_text(text: str) -> float:
    if not text:
        return 0.0
    units = utf16_units(text)
    good = 0.0
    bad = 0.0
    step = max(1, len(units) // 200000)
    for i in range(0, len(units), step):
        code = units[i]
        if code == 0xFFFD:
            bad += 3
        elif code in (9, 10, 13):
            good += 0.1
        elif code < 128:
            good += 0.2
        elif 0x4E00 <= code <= 0x9FFF:
            good += 1
        elif 0x3000 <= code <= 0x303F:
            good += 1
        elif 0xFF00 <= code <= 0xFFEF:
            good += 1
        elif 0x0400 <= code <= 0x04FF:
            bad += 0.5
        else:
            bad += 0.15
    return good - bad * 2


def decode_book_text(data: bytes) -> str:
    """按阅读器顺序识别编码：BOM → UTF-8 → GB18030 / UTF-8 打分。"""
    data = data or b""
    if len(data) > 3 and data[0] == 0xEF and data[1] == 0xBB and data[2] == 0xBF:
        return data[3:].decode("utf-8", "replace")
    if len(data) > 1 and data[0] == 0xFF and data[1] == 0xFE:
        return data[2:].decode("utf-16-le", "replace")
    if len(data) > 1 and data[0] == 0xFE and data[1] == 0xFF:
        return data[2:].decode("utf-16-be", "replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    gbk = None
    try:
        gbk = data.decode("gb18030", "replace")
    except (UnicodeDecodeError, LookupError):
        gbk = None
    utf8 = data.decode("utf-8", "replace")
    if gbk is not None and utf8:
        return gbk if _score_text(gbk) >= _score_text(utf8) else utf8
    return gbk if gbk is not None else utf8


def parse_book(text: str) -> dict:
    """返回 ``{"chapters": [{title, text, vol}], "volumes": [...]}``（与阅读器一致）。"""
    text = text or ""
    lines = _CHAPTER_VERSION_RE.split(text)
    blocks: list[dict] = []
    cur: dict | None = None

    # 判断是否采用“正文缩进、标题顶格”的结构：
    # 只有缩进正文占全书字符量足够多时才启用；否则继续按“第x卷 / 第x章”识别，
    # 避免把顶格排版的普通段落误当成章节标题。
    indented_lines = 0
    indented_chars = 0
    unindented_lines = 0
    unindented_chars = 0
    long_unindented = 0
    for raw in lines:
        t = js_trim(raw)
        if not t:
            continue
        if _INDENT_RE.match(raw):
            indented_lines += 1
            indented_chars += utf16_len(t)
        else:
            unindented_lines += 1
            unindented_chars += utf16_len(t)
            if utf16_len(t) > 60:
                long_unindented += 1
    use_indent = indented_lines > 0 and (
        indented_chars * 2 >= unindented_chars
        or (long_unindented == 0 and indented_lines * 2 >= unindented_lines)
    )

    if use_indent:
        i = 0
        while i < len(lines):
            raw = lines[i]
            t = js_trim(raw)
            if not t:
                if cur is not None:
                    cur["lines"].append(raw)
                i += 1
                continue
            indented = bool(_INDENT_RE.match(raw))
            norm = _JS_SPACE_RE.sub(" ", t)
            if indented:
                # 默认的“第x卷 / 第x章”标题即使被缩进也仍按标题识别
                # （例如“后记”这类标题行偶尔会带缩进）。
                if utf16_len(t) <= 40 and (
                    _VOLUME_RE.match(norm) or _CHAPTER_RE.match(norm)
                ):
                    kind = "vol" if _VOLUME_RE.match(norm) else "chap"
                    cur = {"type": kind, "title": norm, "lines": []}
                    blocks.append(cur)
                    i += 1
                    continue
                if cur is None:
                    cur = {"type": "chap", "title": "", "lines": []}
                    blocks.append(cur)
                cur["lines"].append(raw)
                i += 1
                continue
            # A short unindented prose line is not an inferred volume/chapter
            # heading merely because a real chapter heading immediately follows.
            def prose_line(value):
                title = _JS_SPACE_RE.sub(" ", js_trim(value))
                return (not (_VOLUME_RE.match(title) or _CHAPTER_RE.match(title))
                        and bool(re.search(r"""[。！？!?；;][”’"'）)】\]」』》]*$""", title)))
            if utf16_len(t) > _MAX_HEADING_CHARS or prose_line(raw):
                # 顶格但明显是正文长句（排版漏了缩进）：归入当前章正文。
                if cur is None:
                    cur = {"type": "chap", "title": "", "lines": []}
                    blocks.append(cur)
                cur["lines"].append(raw)
                i += 1
                continue
            # 连续顶格的若干行是一组标题：最后一行是章，前面的行是卷；
            # 只有一行时就是章。标题一律保留原文（第x卷 / 第x章 仍按原规则识别）。
            end = i
            while end + 1 < len(lines):
                nxt = lines[end + 1]
                if (
                    not js_trim(nxt)
                    or _INDENT_RE.match(nxt)
                    or utf16_len(js_trim(nxt)) > _MAX_HEADING_CHARS
                    or prose_line(nxt)
                ):
                    break
                end += 1
            for j in range(i, end + 1):
                head = _JS_SPACE_RE.sub(" ", js_trim(lines[j]))
                if _VOLUME_RE.match(head):
                    kind = "vol"
                elif _CHAPTER_RE.match(head):
                    kind = "chap"
                elif j < end:
                    kind = "vol"
                else:
                    kind = "chap"
                cur = {"type": kind, "title": head, "lines": []}
                blocks.append(cur)
            i = end + 1
    else:
        for raw in lines:
            t = js_trim(raw)
            if t and utf16_len(t) <= 40:
                norm = _JS_SPACE_RE.sub(" ", t)
                if _VOLUME_RE.match(norm):
                    cur = {"type": "vol", "title": norm, "lines": []}
                    blocks.append(cur)
                    continue
                if _CHAPTER_RE.match(norm):
                    cur = {"type": "chap", "title": norm, "lines": []}
                    blocks.append(cur)
                    continue
            if cur is None:
                cur = {"type": "chap", "title": "", "lines": []}
                blocks.append(cur)
            cur["lines"].append(raw)

    chapters: list[dict] = []
    volumes: list[dict] = []
    drop_empty = use_indent
    for i, block in enumerate(blocks):
        if block["type"] == "vol":
            volume = {"title": block["title"], "from": len(chapters), "count": 0}
            volumes.append(volume)
            body = "\n".join(block["lines"])
            if js_trim(body):
                next_is_chap = i + 1 < len(blocks) and blocks[i + 1]["type"] == "chap"
                chapters.append(
                    {
                        "title": "卷首" if next_is_chap else block["title"],
                        "text": body,
                        "vol": len(volumes) - 1,
                    }
                )
                volume["count"] += 1
        else:
            body = "\n".join(block["lines"])
            if drop_empty and not js_trim(body):
                continue
            chapters.append(
                {
                    "title": block["title"] or ("正文" if not chapters else "卷首"),
                    "text": body,
                    "vol": len(volumes) - 1 if volumes else -1,
                }
            )
            if volumes:
                volumes[-1]["count"] += 1
    if not chapters:
        chapters.append({"title": "正文", "text": text, "vol": -1})
    return {"chapters": chapters, "volumes": volumes}


def chapter_sentence_lines(chapter: dict) -> list[list[str]]:
    """Authoritative per-paragraph sentences for hashes, rendering and time axes."""
    rows: list[list[str]] = []
    # Python str.strip is also applied when corpus sentences are registered.
    # Include both JS trim characters and Python-only whitespace in one pass.
    trim_chars = _JS_WS + "\x1c\x1d\x1e\x1f\x85"
    for line in _CHAPTER_VERSION_RE.split((chapter or {}).get("text") or ""):
        t = line.strip(trim_chars)
        if not t:
            continue
        parts = [sentence.strip(trim_chars) for sentence in segment.split_sentences(t)]
        parts = [part for part in parts if part]
        if parts:
            rows.append(parts)
    return rows


def chapter_sentences(chapter: dict) -> list[str]:
    return [sentence for row in chapter_sentence_lines(chapter) for sentence in row]


def chapters_for_register(parsed: dict) -> list[dict]:
    """把 parse_book 结果转成 /api/v1/reader/books/{id} 的 chapters 结构。"""
    out: list[dict] = []
    for index, chapter in enumerate((parsed or {}).get("chapters") or []):
        out.append(
            {
                "index": index,
                "title": str(chapter.get("title") or ""),
                "sentences": chapter_sentences(chapter),
            }
        )
    return out


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data or b"").hexdigest()
