"""卷名清洗：卷标题里混入了章标题时，删掉章标题部分，只保留卷名部分。

本文件继承 ``deal_e_book/_base.py`` 里的 PreprocessScript 抽象类，同时清洗
``title_level_1``（卷标题）和 ``title_level_2``（章标题）：每章一条数据，
以便确认「书里有没有单独的章标题」；只会修改卷标题。
"""

from __future__ import annotations

import re

from _base import (
    TITLE_LEVEL_1_TARGET,
    TITLE_LEVEL_2_TARGET,
    PreprocessScript,
    count_changed_lines,
)


_NUM = r"[0-9０-９零〇一二三四五六七八九十百千万萬两兩]+"
_VOLUME_PREFIX_RE = re.compile(rf"^\s*第\s*{_NUM}\s*卷")
_CHAPTER_MARKER_RE = re.compile(rf"第\s*{_NUM}\s*[章回节節话話]")
_CHAPTER_RE = re.compile(rf"^\s*第\s*{_NUM}\s*[章回节節话話]")
_SPECIAL_CHAPTER_RE = re.compile(
    r"^(?:序章|序言|序幕|楔子|引子|前言|序|后记|後記|尾声|尾聲|终章|終章"
    r"|番外(?:篇|章)?(?:[0-9０-９一二三四五六七八九十]+)?"
    r"|外传|外傳|前传|前傳|附录|附錄|作品相关|作品相關)"
    r"(?:[\s:：、.\-—–·].*)?$"
)
_ENGLISH_CHAPTER_RE = re.compile(r"^chapter\s+(?:\d+|[ivxlcdm]+)\b", re.IGNORECASE)


class CleanVolumeTitleScript(PreprocessScript):
    """卷标题里混入了章标题的部分删掉，只保留「第X卷 ...」的卷名。"""

    def get_docs(self) -> str:
        return (
            "清洗卷名：如果卷标题是「第X卷 卷名第Y章 章名」这样，"
            "卷名文字后面又混入了「第Y章」章标题，而且这本书也有单独的章标题，"
            "就把卷标题从「第Y章」开始的部分全部删掉，只保留前面的「第X卷 卷名」"
            "部分（例如「第十一卷真仙降世第兩千一百八十章 黑白雷球」改成"
            "「第十一卷真仙降世」）。没有混入章标题的卷标题、普通章标题保持原样；"
            "书里一条章标题都没有时不改动。"
        )

    def get_target(self) -> list[str]:
        return [TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET]

    def get_changed_line_count(self) -> int:
        return getattr(self, "_changed_line_count", 0)

    def do_clean(self, lines: list) -> list:
        if not isinstance(lines, list):
            raise TypeError("do_clean(lines) 需要传入列表。")

        if lines and all(isinstance(item, dict) for item in lines):
            return self._clean_records(lines)

        for line in lines:
            if not isinstance(line, str):
                raise TypeError("lines 中的每一项都必须是字符串。")

        has_chapter_title = any(
            _is_chapter_heading(line.strip()) for line in lines if line.strip()
        )
        cleaned: list = []
        for line in lines:
            if not line.strip():
                continue
            if has_chapter_title:
                line = _strip_embedded_chapter(line)
            cleaned.append(line)
        self._changed_line_count = count_changed_lines(lines, cleaned)
        return cleaned

    def _clean_records(self, records: list) -> list:
        for item in records:
            for field in (TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET):
                if field in item and not isinstance(item[field], str):
                    raise TypeError(f"数据对象的 {field} 必须是字符串。")
        has_chapter_title = any(
            _is_chapter_heading(str(item.get(TITLE_LEVEL_2_TARGET) or "").strip())
            for item in records
        )
        cleaned: list = []
        changed = 0
        for item in records:
            record = dict(item)
            volume_title = str(item.get(TITLE_LEVEL_1_TARGET) or "")
            if has_chapter_title:
                new_title = _strip_embedded_chapter(volume_title)
                if new_title != volume_title:
                    changed += 1
                record[TITLE_LEVEL_1_TARGET] = new_title
            cleaned.append(record)
        self._changed_line_count = changed
        return cleaned


def _strip_embedded_chapter(line: str) -> str:
    """卷标题的卷名后面如果还跟着章标题，就把章标题及其后的部分删掉。"""
    volume_match = _VOLUME_PREFIX_RE.match(line)
    if volume_match is None:
        return line
    chapter_match = _CHAPTER_MARKER_RE.search(line, volume_match.end())
    if chapter_match is None:
        return line
    # 「第X卷」和章标题之间必须有卷名文字；只有空白的「第X卷 第X章」是正常的
    # 卷章粘连，交给 normalize_volume_chapter.py 拆成两行，不在这里删。
    if not line[volume_match.end() : chapter_match.start()].strip():
        return line
    return line[: chapter_match.start()].rstrip()


def _is_chapter_heading(stripped: str) -> bool:
    """判断一行是不是单独的章标题。"""
    if not stripped:
        return False
    if _CHAPTER_RE.match(stripped):
        return True
    if _SPECIAL_CHAPTER_RE.match(stripped):
        return True
    return bool(_ENGLISH_CHAPTER_RE.match(stripped))
