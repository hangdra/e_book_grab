"""正文内容清洗：去掉每章正文第一个非空行开头的章节编号（及章节标题）。

本文件继承 ``deal_e_book/_base.py`` 里的 PreprocessScript 抽象类，只清洗
``content``（正文）。如果调用方在数据对象里另外给了 ``title_level_2``（章
标题），会用它来更准确地判断正文里哪一段是重复的章节标题；没有章标题
时按行里的章节编号和标题文字判断，同样只改正文。

规则：

* 只看正文的第一个有字符数据的非空行，后面的行不改；
* 这一行开头有「第X章」这类章节编号时（X 支持中文简繁体数字、阿拉伯数字
  和全角数字，编号和「章」之间可以有空格），把章节编号去掉；
* 如果编号后面还跟着这一章的标题（不管中间有没有空格，也不管繁体、简体
  或正文里被拆开的引号 / 空白），连标题一起去掉；
* 去掉后这一行不剩其它文字，就删除这一行；还有其它文字（例如行首的
  书名 / 卷名残留或同一行后面还有正文），只删掉编号 / 标题，其它文字保留；
* 章节标题前面已经带有标点符号或长句子的（正文里顺带提到某个章节号），
  不当作重复标题处理。
"""

from __future__ import annotations

import re
import unicodedata

from _base import (
    CONTENT_TARGET,
    TITLE_LEVEL_2_TARGET,
    PreprocessScript,
    count_changed_lines,
)
from ebook_crawler.t2s_converter import traditional_to_simplified


_NUMBER = (
    r"[0-9０-９零〇一二三四五六七八九十百千万萬两兩"
    r"壹贰貳叁參肆伍陆陸柒捌玖拾佰仟]+"
)
# 「第X章」这类章节编号（卷 / 部 / 篇 / 集是卷标题，不在这里处理）。
_CHAPTER_MARKER_RE = re.compile(rf"第\s*{_NUMBER}\s*[章回节節话話]")
_IGNORABLE_CHARACTERS = "\u200b\u200c\u200d\ufeff"
_SENTENCE_PUNCTUATION = set("，,。.！!？?；;…")
_OPENING_QUOTES = ("「", "『", "“", "‘", '"', "'")
# 去掉章节编号后，这些字符只是分隔符，不算正文标题文字。
_SEPARATOR_CHARACTERS = " \t\u3000:：、.．-—"
# 猜测「标题」时，出现这些符号就认为后面已经是正文（正常章节标题由
# ``title_level_2`` 精确判断，只有拿不到章标题时才走这个猜测）。
_TITLE_BREAK_PUNCTUATION = set("，,。.！!？?；;：:…")
_MAX_GUESSED_TITLE_LENGTH = 30


def _fold(text: str, *, alnum_only: bool) -> tuple[str, list[int]]:
    """把文本折叠成方便比较的形式，并记录每个字符在原文中的下标。

    - NFKC + casefold：忽略全角 / 半角、大小写差异；
    - 去掉空白和零宽字符；
    - ``alnum_only=True`` 时只保留字母 / 数字（汉字也算），顺便忽略
      正文里被插进来的引号、括号等标点。
    """
    characters: list[str] = []
    indices: list[int] = []
    for index, character in enumerate(text):
        normalized = unicodedata.normalize("NFKC", character).casefold()
        for item in normalized:
            if item.isspace() or item in _IGNORABLE_CHARACTERS:
                continue
            if alnum_only and not item.isalnum():
                continue
            characters.append(item)
            indices.append(index)
    return "".join(characters), indices


def _has_character_data(line: str) -> bool:
    """这一行是否含有真正的字符数据（字母 / 数字 / 汉字，不是标点空白）。"""
    if not isinstance(line, str):
        return False
    folded, _ = _fold(line, alnum_only=True)
    return bool(folded)


def _prefix_is_safe(prefix: str) -> bool:
    """章节编号前面的文字是否像书名 / 卷名残留，而不是正文句子。"""
    stripped = prefix.strip()
    if not stripped:
        return True
    if not any(character.isalnum() for character in stripped):
        # 只有引号 / 括号 / 冒号这类装饰符号，可以当作标题的包装。
        return True
    if len(re.sub(r"\s+", "", stripped)) > 30:
        return False
    if any(character in _SENTENCE_PUNCTUATION for character in stripped):
        return False
    return not stripped.startswith(_OPENING_QUOTES)


def _last_chapter_part(title: str) -> str:
    starts = [match.start() for match in _CHAPTER_MARKER_RE.finditer(title or "")]
    if not starts:
        return title or ""
    return title[starts[-1]:]


def _chapter_title_text(title: str) -> str:
    """取章标题里章节编号后面的标题文字。"""
    title = (title or "").strip()
    matches = list(_CHAPTER_MARKER_RE.finditer(title))
    if not matches:
        return title
    return title[matches[-1].end():].strip()


def _full_title_variants(title: str) -> list[str]:
    """整个章标题（带章节编号）的折叠变体：原文 / 简体、整行 / 最后一段。"""
    title = (title or "").strip()
    if not title:
        return []
    variants: list[str] = []
    for part in (title, _last_chapter_part(title)):
        for candidate in (part, traditional_to_simplified(part)):
            folded, _ = _fold(candidate, alnum_only=True)
            if folded and folded not in variants:
                variants.append(folded)
    return variants


def _title_text_variants(title: str) -> list[str]:
    """章标题去掉编号后的标题文字的折叠变体（原文 / 简体）。"""
    text = _chapter_title_text(title)
    if not text:
        return []
    variants: list[str] = []
    for candidate in (text, traditional_to_simplified(text)):
        folded, _ = _fold(candidate, alnum_only=True)
        if folded and folded not in variants:
            variants.append(folded)
    return variants


def _remove_span(line: str, start: int, end: int) -> str | None:
    """删除 line[start:end]，只剩空白 / 标点时返回 None（整行删除）。"""
    before = line[:start]
    after = line[end:]
    if not before.strip() and not after.strip():
        return None
    if not before.strip():
        remaining = after.lstrip()
    elif not after.strip():
        remaining = before.rstrip()
    else:
        remaining = before + after
    if not _has_character_data(remaining):
        return None
    return remaining


def _find_title_span(line: str, title: str) -> tuple[int, int] | None:
    """在正文行里找到「第X章 + 这一章的标题」的原文区间。"""
    folded_line, line_indices = _fold(line, alnum_only=True)
    if not folded_line:
        return None

    # 1) 整个标题（带章节编号）都能在正文里找到：和 clean_chapters.py 一致，
    #    忽略空白 / 全半角 / 繁简差异。
    for variant in _full_title_variants(title):
        position = folded_line.find(variant)
        if position < 0:
            continue
        start = line_indices[position]
        end = line_indices[position + len(variant) - 1] + 1
        if not _prefix_is_safe(line[:start]):
            continue
        return start, end

    # 2) 正文里的章节编号和章标题的编号不一致（原站常见），但编号后面的
    #    标题文字仍然能对上：从正文里的编号开始，删到标题文字结束。
    text_variants = _title_text_variants(title)
    if not text_variants:
        return None
    marker_found = False
    for match in _CHAPTER_MARKER_RE.finditer(line):
        if not _prefix_is_safe(line[: match.start()]):
            continue
        marker_found = True
        after = line[match.end():]
        folded_after, after_indices = _fold(after, alnum_only=True)
        if not folded_after:
            continue
        for variant in sorted(text_variants, key=len, reverse=True):
            if folded_after.startswith(variant):
                end = match.end() + after_indices[len(variant) - 1] + 1
                return match.start(), end
    if marker_found:
        # 正文里只有标题文字的一部分（标题比正文长），只要还能对上标题的
        # 开头，也把编号后面这一整段当作重复的标题去掉。
        for match in _CHAPTER_MARKER_RE.finditer(line):
            if not _prefix_is_safe(line[: match.start()]):
                continue
            after = line[match.end():]
            folded_after, _ = _fold(after, alnum_only=True)
            if not folded_after:
                continue
            for variant in text_variants:
                if variant.startswith(folded_after) and len(folded_after) >= 2:
                    return match.start(), len(line)
    return None


def _looks_like_guessed_title(tail: str) -> bool:
    """拿不到章标题时，判断编号后面这一小段像不像标题。"""
    stripped = tail.strip().lstrip(_SEPARATOR_CHARACTERS)
    if not stripped:
        return True
    compact = re.sub(r"\s+", "", stripped)
    if len(compact) > _MAX_GUESSED_TITLE_LENGTH:
        return False
    if any(character in _TITLE_BREAK_PUNCTUATION for character in compact):
        return False
    if _CHAPTER_MARKER_RE.search(stripped):
        return False
    return True


def _guess_title_end(line: str, match: re.Match[str]) -> int | None:
    """没有章标题可比对时，从带句末标点的一行里猜出标题结束的位置。

    例如「第一章 初来 接下来是正文。」里编号后面的第一个词「初来」是标题，
    后面的「接下来是正文。」是正文。只接受：编号前面的前缀很短（或本身就是
    卷名 / 书名残留）、编号后面的标题词长度合理，而且标题词里没有另一个
    章节编号。
    """
    prefix = line[: match.start()]
    stripped_prefix = prefix.strip()
    if any(character.isalnum() for character in stripped_prefix):
        if len(re.sub(r"\s+", "", stripped_prefix)) > 12:
            return None
    tail = line[match.end():]
    start = 0
    while start < len(tail) and (
        tail[start].isspace() or tail[start] in _SEPARATOR_CHARACTERS
    ):
        start += 1
    body = tail[start:]
    token_end = 0
    while (
        token_end < len(body)
        and not body[token_end].isspace()
        and body[token_end] not in _TITLE_BREAK_PUNCTUATION
    ):
        token_end += 1
    token = body[:token_end]
    if not token:
        return None
    if _CHAPTER_MARKER_RE.search(token):
        return None
    compact = re.sub(r"\s+", "", token)
    if len(compact) < 2 or len(compact) > _MAX_GUESSED_TITLE_LENGTH:
        return None
    return match.end() + start + token_end


def _clean_first_line(line: str, title: str | None) -> str | None:
    """清洗一行；返回清洗后的行，整行删除时返回 None。"""
    # 找出这一行里的章节编号。
    matches = [
        match
        for match in _CHAPTER_MARKER_RE.finditer(line)
        if _prefix_is_safe(line[: match.start()])
    ]
    if not matches:
        return line
    match = matches[0]

    if title:
        span = _find_title_span(line, title)
        if span is not None:
            return _remove_span(line, span[0], span[1])

    tail = line[match.end():]
    stripped_tail = tail.strip()

    # 只有章节编号（编号后可能只剩冒号 / 空格等分隔符）：删掉编号。
    if not stripped_tail or not _has_character_data(
        stripped_tail.lstrip(_SEPARATOR_CHARACTERS)
    ):
        return _remove_span(line, match.start(), match.end())

    if _looks_like_guessed_title(tail):
        # 章标题对不上（或者没有章标题可比对）时，编号后面这一小段短文字
        # 仍然按章节标题去掉，兼容原站编号 / 标题写错的情况。
        return _remove_span(line, match.start(), len(line))

    guessed_end = _guess_title_end(line, match)
    if guessed_end is not None:
        return _remove_span(line, match.start(), guessed_end)

    # 后面的文字不像标题（例如正文句子）：保持原样，避免把正文里提到的
    # 章节号误删掉。
    return line


def _clean_chapter_lines(lines: list[str], title: str | None = None) -> list[str]:
    """清洗一章正文的行列表（只处理第一个有字符数据的非空行）。"""
    indexed = list(enumerate(lines))
    for position, line in indexed:
        if not isinstance(line, str):
            raise TypeError("正文行必须是字符串。")
        if not _has_character_data(line):
            continue
        cleaned = _clean_first_line(line, title)
        if cleaned is None:
            return [item for index, item in indexed if index != position]
        if cleaned != line:
            return [
                cleaned if index == position else item for index, item in indexed
            ]
        return list(lines)
    return list(lines)


class CleanContentTitleScript(PreprocessScript):
    """去掉每章正文第一个非空行里重复的章节编号 / 章节编号+标题。"""

    def get_docs(self) -> str:
        return (
            "清洗每章正文的第一个有字符数据的非空行：这一行开头的「第X章」"
            "这类章节编号（X 支持中文简繁体数字、阿拉伯数字和全角数字，"
            "编号和「章」之间可以有空格），以及编号后面紧跟着的本章标题"
            "（不管编号和标题、标题字之间有没有空格，也忽略繁简和标点差异），"
            "都会被删掉；如果这一行只有这些内容，就删除这一行，检测到后面"
            "还有其它文字时只删章节编号 / 标题。只看第一个非空行，后面的行"
            "不改；章节标题前已经带句子标点（正文里顺带提到章节号）的不处理。"
        )

    def get_target(self) -> list[str]:
        return [CONTENT_TARGET]

    def get_changed_line_count(self) -> int:
        return getattr(self, "_changed_line_count", 0)

    def do_clean(self, lines: list) -> list:
        if not isinstance(lines, list):
            raise TypeError("do_clean(lines) 需要传入列表。")

        if lines and all(isinstance(item, dict) for item in lines):
            records: list = []
            changed = 0
            for item in lines:
                record = dict(item)
                content = record.get(CONTENT_TARGET)
                if content is None:
                    content = []
                if not isinstance(content, list) or any(
                    not isinstance(line, str) for line in content
                ):
                    raise TypeError("数据对象的 content 必须是字符串列表。")
                title = record.get(TITLE_LEVEL_2_TARGET, "")
                if not isinstance(title, str):
                    raise TypeError(f"数据对象的 {TITLE_LEVEL_2_TARGET} 必须是字符串。")
                cleaned = _clean_chapter_lines(list(content), title)
                record[CONTENT_TARGET] = cleaned
                if cleaned != content:
                    changed += count_changed_lines(content, cleaned)
                records.append(record)
            self._changed_line_count = changed
            return records

        cleaned_lines = _clean_chapter_lines(list(lines), None)
        self._changed_line_count = count_changed_lines(lines, cleaned_lines)
        return cleaned_lines
