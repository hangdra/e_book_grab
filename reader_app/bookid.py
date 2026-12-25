# -*- coding: utf-8 -*-
"""电子书内容指纹：分章 / 分句 + 三级 md5，与阅读器 ``ds2V2.html`` 逐字节一致。

为什么要在书库服务里再算一遍？

* 朗读服务（novel-tts）按**内容 md5**关联语料：电子书 md5 / 章节 md5 / 句子 md5。
* 消费端（本项目）只拿到电子书文件，要自己算出同样的 md5 才能命中同一批音色语料，
  而不是靠书名猜。
* 分句直接使用 TTS 后端；浏览器只在没有后端结果时使用共享 JS 实现。
  tests/test_sentence_limits.py 检查两端一致性。

计算规则（与 ``novel-tts/services/identity.py`` 一致，写进接口文档）：

- ``sentence_md5 = md5(utf-8(sentence.strip()))``
- ``chapter_md5  = md5(utf-8("\\n".join(s.strip() for s in sentences)))``
- ``book_md5     = md5(utf-8("\\n\\n".join(chapter_text)))``，``chapter_text = "\\n".join(sentences)``
- ``text_md5     = md5(utf-8(normalize(整本书解码后的文本)))``，normalize = 换行统一后 strip
- ``file_md5     = md5(文件原始字节)``

另外提供 ``book_id_for``：与阅读器的 ``bookIdFor`` 完全一致
（``bk_`` + 整书内容 md5，即 ``book_md5``），这样书库替用户登记到朗读服务时，
用的是阅读器本来会用的 book_id，不会多出一本重复的书。
"""

from __future__ import annotations

import hashlib
import re

from synthesis.src.novel_tts.frontend import segment as _segment
from synthesis.src.novel_tts.services.book_import import chapter_sentences, chapter_sentence_lines
from synthesis.src.novel_tts.services import identity as _identity
from synthesis.src.novel_tts.services.tts_cache import (
    normalize_sentence_text as cache_normalize_text,
    sentence_md5 as cache_sentence_md5,
)

MD5_VERSION = _identity.MD5_VERSION

#: 章 / 卷标题里允许的数字（与阅读器一致）
NUM = "0-9零一二三四五六七八九十百千万两〇"
_VOLUME_RE = re.compile(r"^(第[" + NUM + r"]{1,12}[卷集部篇]|[上中下序终]卷)([^\n]{0,30})\Z")
_CHAPTER_RE = re.compile(
    r"^(第[" + NUM + r"]{1,12}[章节回话幕]|序章|楔子|引子|前言|序言|后记|尾声|终章|番外|正文)"
    r"([^\n]{0,30})\Z"
)
#: 行首缩进（与 JS 的 trim 使用同一套空白字符）
_INDENT_RE = re.compile(
    r"^[\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]"
)
#: 缩进结构里顶格标题行的长度上限；更长的顶格行是漏了缩进的正文，
#: 不能当成章节标题（例如换行/引号排版产生的长句）。
_MAX_HEADING_CHARS = 60

#: JS 的 String.prototype.trim 去掉的字符集（比 Python str.strip 严格一点）
_JS_WS = (
    "\t\n\v\f\r \u00a0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000\ufeff"
)
_JS_SPACE_RE = re.compile(r"[\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+")

# 分句由 TTS 后端统一实现，不在阅读库维护第二套规则。
SPLITTER_VERSION = _segment.SPLITTER_VERSION
_CHAPTER_VERSION_RE = re.compile(r"\r\n|\r|\n")


# --------------------------------------------------------------------------- #
# md5 / 文本归一
# --------------------------------------------------------------------------- #
def md5_hex(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def md5_text(text: str) -> str:
    return md5_hex((text or "").encode("utf-8"))


def normalize_text(text: str) -> str:
    """换行统一成 ``\\n`` 后去掉首尾空白（服务端 identity.normalize_text）。"""
    return (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def sentence_md5(text: str) -> str:
    return md5_text((text or "").strip())


# L1 cache normalization is also imported from the authoritative TTS backend.
# Its key format is unchanged; only segmentation boundaries are versioned.
def chapter_md5(sentences) -> str:
    return md5_text("\n".join((item or "").strip() for item in (sentences or [])))


def book_md5_from_chapter_texts(texts) -> str:
    return md5_text("\n\n".join(texts or []))


def text_md5(text: str) -> str:
    return md5_text(normalize_text(text))


# --------------------------------------------------------------------------- #
# JS 兼容小工具
# --------------------------------------------------------------------------- #
def js_trim(text: str) -> str:
    return (text or "").strip(_JS_WS)


def utf16_units(text: str) -> list[int]:
    """把字符串拆成 UTF-16 code unit（对应 JS 的 charCodeAt / .length）。"""
    raw = (text or "").encode("utf-16-le", "surrogatepass")
    return [raw[i] | (raw[i + 1] << 8) for i in range(0, len(raw), 2)]


def utf16_len(text: str) -> int:
    return len((text or "").encode("utf-16-le", "surrogatepass")) // 2


# The reader uses the same content address and geometry digest implementation.
from synthesis.src.novel_tts.services.book_import import book_id_from_md5, book_md5_for, book_id_for


# --------------------------------------------------------------------------- #
# 解码（与阅读器 decodeBuffer 一致）
# --------------------------------------------------------------------------- #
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


def decode_book_bytes(data: bytes) -> str:
    """按阅读器同样的顺序识别编码：BOM → UTF-8 → GBK / UTF-8 打分。"""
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


# --------------------------------------------------------------------------- #
# 分章 / 分句（与阅读器 parseBook / splitSentences / chapterSentences 一致）
# --------------------------------------------------------------------------- #
def parse_book(text: str, *, body_starts=None, headings=None) -> dict:
    """返回 ``{"chapters": [{title, text, vol}], "volumes": [...]}``（同阅读器）。"""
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
                    cur = {"type": kind, "title": norm, "start": i + 1, "lines": []}
                    blocks.append(cur)
                    i += 1
                    continue
                if cur is None:
                    cur = {"type": "chap", "title": "", "start": i, "lines": []}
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
                    cur = {"type": "chap", "title": "", "start": i, "lines": []}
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
                cur = {"type": kind, "title": head, "start": j + 1, "lines": []}
                blocks.append(cur)
            i = end + 1
    else:
        for i, raw in enumerate(lines):
            t = js_trim(raw)
            if t and utf16_len(t) <= 40:
                norm = _JS_SPACE_RE.sub(" ", t)
                if _VOLUME_RE.match(norm):
                    cur = {"type": "vol", "title": norm, "start": i + 1, "lines": []}
                    blocks.append(cur)
                    continue
                if _CHAPTER_RE.match(norm):
                    cur = {"type": "chap", "title": norm, "start": i + 1, "lines": []}
                    blocks.append(cur)
                    continue
            if cur is None:
                cur = {"type": "chap", "title": "", "start": i, "lines": []}
                blocks.append(cur)
            cur["lines"].append(raw)

    chapters: list[dict] = []
    volumes: list[dict] = []
    drop_empty = use_indent
    for i, block in enumerate(blocks):
        if block["type"] == "vol":
            volume = {"title": block["title"], "from": len(chapters), "count": 0}
            if headings is not None:
                headings[("volume", len(volumes))] = block["start"] - 1
            volumes.append(volume)
            body = "\n".join(block["lines"])
            if js_trim(body):
                if body_starts is not None:
                    body_starts.append(block["start"])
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
            if headings is not None and block["title"]:
                headings[("chapter", len(chapters))] = block["start"] - 1
            if body_starts is not None:
                body_starts.append(block["start"])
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
        if body_starts is not None:
            body_starts.append(0)
        chapters.append({"title": "正文", "text": text, "vol": -1})
    return {"chapters": chapters, "volumes": volumes}


def split_sentences(text: str) -> list[str]:
    """兼容阅读库调用；分句规则以 TTS 后端为准。"""
    return _segment.split_sentences(text)


# --------------------------------------------------------------------------- #
# 对外：一本书的完整指纹
# --------------------------------------------------------------------------- #
def parse_book_identity(text: str, file_digest: str = "") -> dict:
    """算一本书的三级 md5，同时保留登记朗读服务需要的章节句子。

    返回：:

        {
          "summary": {book_md5, text_md5, file_md5, md5_version, chapters:[...], ...},
          "chapters": [{index, title, sentences}],   # 给服务端 PUT /books 用
          "parsed": {"chapters": [...], "volumes": [...]},
          "book_id": "bk_xxx",
        }
    """
    text = text or ""
    parsed = parse_book(text)
    chapter_rows: list[dict] = []
    register_rows: list[dict] = []
    chapter_texts: list[str] = []
    total_sentences = 0
    total_chars = 0
    for index, chapter in enumerate(parsed["chapters"]):
        sentences = chapter_sentences(chapter)
        chapter_text = "\n".join(sentences)
        chapter_texts.append(chapter_text)
        char_count = sum(len(item) for item in sentences)
        total_sentences += len(sentences)
        total_chars += char_count
        title = chapter.get("title") or ""
        volume_index = chapter.get("vol", -1)
        volume_title = ""
        volumes = parsed.get("volumes") or []
        if isinstance(volume_index, int) and 0 <= volume_index < len(volumes):
            volume_title = str(volumes[volume_index].get("title") or "")
        chapter_rows.append(
            {
                "index": index,
                "title": title,
                "md5": chapter_md5(sentences),
                "chars": char_count,
                "sentences": len(sentences),
                "text_chars": utf16_len(chapter.get("text") or ""),
                "vol": volume_index,
                "volume_title": volume_title,
            }
        )
        register_rows.append({"index": index, "title": title, "sentences": sentences})
    book_md5 = book_md5_from_chapter_texts(chapter_texts)
    summary = {
        "md5_version": MD5_VERSION,
        "splitter_version": SPLITTER_VERSION,
        "id_version": 2,
        "splitter_signature": _identity.splitter_signature(),
        "book_md5": book_md5,
        "file_md5": str(file_digest or ""),
        "text_md5": text_md5(text),
        "chapters": chapter_rows,
        "chapter_count": len(chapter_rows),
        "sentences": total_sentences,
        "chars": total_chars,
    }
    return {
        "summary": summary,
        "chapters": register_rows,
        "parsed": parsed,
        "book_id": book_id_from_md5(book_md5),
    }


def book_identity_for(text: str, name: str, file_digest: str = "") -> dict:
    """``parse_book_identity`` 的便利版本（book_id 由整书 MD5 加统一分句契约 v2 推导）。"""
    result = parse_book_identity(text, file_digest)
    result["summary"]["book_id"] = result["book_id"]
    result["book_id"] = result["summary"]["book_id"]
    return result
