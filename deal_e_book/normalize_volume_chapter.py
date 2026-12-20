"""规范卷和章的关系：拆开粘连的「第X卷第X章」，并去除重复的卷标题。

本文件继承 ``deal_e_book/_base.py`` 里的 PreprocessScript 抽象类。它会拆分 /
删除标题行，属于结构变化，所以仍使用旧的字符串协议
（``get_target()`` 返回 "title"，一次接收整本书的全部卷 / 章标题），在
拆章之前的文本上执行。
"""

from __future__ import annotations

import re

from _base import PreprocessScript, count_changed_lines


_NUM = r"[0-9０-９零〇一二三四五六七八九十百千万萬两兩]+"
_VOLUME_RE = re.compile(rf"^\s*第\s*(?P<num>{_NUM})\s*卷")
_VOLUME_CHAPTER_RE = re.compile(
    rf"^\s*(?P<volume>第\s*{_NUM}\s*卷)\s*"
    rf"(?P<chapter>第\s*{_NUM}\s*[章回节節话話].*)$"
)
_CHAPTER_RE = re.compile(rf"^\s*第\s*{_NUM}\s*[章回节節话話]")
_SPECIAL_CHAPTER_RE = re.compile(
    r"^(?:序章|序言|序幕|楔子|引子|前言|序|后记|後記|尾声|尾聲|终章|終章"
    r"|番外(?:篇|章)?(?:[0-9０-９一二三四五六七八九十]+)?"
    r"|外传|外傳|前传|前傳|附录|附錄|作品相关|作品相關)"
    r"(?:[\s:：、.\-—–·].*)?$"
)
_ENGLISH_CHAPTER_RE = re.compile(r"^chapter\s+(?:\d+|[ivxlcdm]+)\b", re.IGNORECASE)

_DIGITS = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "兩": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_SMALL_UNITS = {"十": 10, "百": 100, "千": 1000}
_BIG_UNITS = {"万": 10000, "萬": 10000}
_FULL_WIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")


class NormalizeVolumeChapterScript(PreprocessScript):
    """规范卷 / 章标题：拆开粘连的卷章，并让同一个卷号只保留一次。"""

    def get_docs(self) -> str:
        return (
            "规范卷和章的关系。\n"
            "1. 如果一行开头是「第X卷」并紧跟着「第X章」（例如「第一卷第一章 初来」，"
            "卷和章之间没有换行），就在卷和章之间插入换行，拆成两行。\n"
            "2. 「第X卷」每本书只保留第一次出现。再次遇到同一个卷号时，删除这个卷标题，"
            "并删除它后面直到下一个章节标题之前的内容（通常只有卷标题这一行）；"
            "下一个章节标题及其正文保留。"
        )

    def get_target(self) -> str:
        return "title"

    def get_changed_line_count(self) -> int:
        return getattr(self, "_changed_line_count", 0)

    def do_clean(self, lines: list) -> list:
        if not isinstance(lines, list):
            raise TypeError("do_clean(lines) 需要传入字符串列表。")

        split_lines: list = []
        for line in lines:
            if not isinstance(line, str):
                raise TypeError("lines 中的每一项都必须是字符串。")
            if not line.strip():
                continue
            match = _VOLUME_CHAPTER_RE.match(line)
            if match is None:
                split_lines.append(line)
                continue
            split_lines.append(match.group("volume").strip())
            split_lines.append(match.group("chapter").strip())

        cleaned: list = []
        seen_volumes: set = set()
        skipping_duplicate_volume = False
        for line in split_lines:
            stripped = line.strip()
            volume_key = _volume_key(stripped)
            # 重复卷标题后面、下一个标题之前的说明文字一并删掉。
            if skipping_duplicate_volume:
                if (
                    volume_key is not None
                    or _is_chapter_heading(stripped)
                    or _looks_like_chapter_title(stripped)
                ):
                    skipping_duplicate_volume = False
                else:
                    continue
            if volume_key is not None:
                if volume_key in seen_volumes:
                    skipping_duplicate_volume = True
                    continue
                seen_volumes.add(volume_key)
            cleaned.append(line)
        self._changed_line_count = count_changed_lines(lines, cleaned)
        return cleaned


def _number_key(raw: str) -> tuple:
    """把「一」「十二」「１２」这类卷号规范成可比较的值。"""
    text = raw.translate(_FULL_WIDTH_DIGITS).strip()
    if text.isdigit():
        return ("number", int(text))

    total = 0
    section = 0
    number = 0
    seen = False
    for char in text:
        if char in _DIGITS:
            number = _DIGITS[char]
            seen = True
        elif char in _SMALL_UNITS:
            if number == 0:
                number = 1
            section += number * _SMALL_UNITS[char]
            number = 0
            seen = True
        elif char in _BIG_UNITS:
            section += number
            if section == 0:
                section = 1
            total += section * _BIG_UNITS[char]
            section = 0
            number = 0
            seen = True
        else:
            # 不认识的写法，退回按去掉空白的原文比较。
            return ("text", re.sub(r"\s+", "", text))
    if not seen:
        return ("text", re.sub(r"\s+", "", text))
    return ("number", total + section + number)


def _volume_key(stripped: str):
    match = _VOLUME_RE.match(stripped)
    if match is None:
        return None
    return _number_key(match.group("num"))


def _is_chapter_heading(stripped: str) -> bool:
    """判断一行是不是章节标题，用来确定重复卷标题要删到哪里。"""
    if not stripped:
        return False
    if _CHAPTER_RE.match(stripped):
        return True
    if _SPECIAL_CHAPTER_RE.match(stripped):
        return True
    return bool(_ENGLISH_CHAPTER_RE.match(stripped))


def _looks_like_chapter_title(stripped: str) -> bool:
    """判断一行像不像原站写得不规范的章节标题。

    有些书的章节标题不是标准的「第X章 章名」（例如「两千两百零八章天书阁」，
    或者原站把正文句子当成了标题）。重复卷标题后面的这种行可能是带正文的
    章节标题，不能当成「说明文字」跳过；只跳过很短的普通说明文字。
    """
    if _is_chapter_heading(stripped):
        return True
    if re.search(r"[章回节節话話]", stripped):
        return True
    if re.match(rf"^\s*第\s*{_NUM}", stripped):
        return True
    if any(char in stripped for char in "。！？!?"):
        return True
    return len(stripped) >= 20
