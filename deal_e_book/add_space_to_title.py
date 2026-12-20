"""标题空格清洗：在「第X卷」「第X章」等标记和后面的标题文字之间补一个空格。

本文件继承 ``deal_e_book/_base.py`` 里的 PreprocessScript 抽象类，清洗
``title_level_1``（卷标题）和 ``title_level_2``（章标题）。
"""

from __future__ import annotations

import re

from _base import (
    TITLE_LEVEL_1_TARGET,
    TITLE_LEVEL_2_TARGET,
    PreprocessScript,
    count_changed_lines,
)


_NUM = (
    r"[0-9０-９零〇一二三四五六七八九十百千万萬两兩"
    r"壹贰貳叁參肆伍陆陸柒捌玖拾佰仟]+"
)
# 卷类标记（卷 / 部 / 篇 / 集）和章类标记（章 / 回 / 节 / 话）都算标题标记。
_HEADING_MARKER_RE = re.compile(
    rf"第\s*{_NUM}\s*[卷部篇集章回节節话話]"
)


class AddSpaceToTitleScript(PreprocessScript):
    """卷 / 章标题里，标题标记和后面的文字之间没有空格时补一个空格。"""

    def get_docs(self) -> str:
        return (
            "清洗卷和章的标题：标题以「第X卷」「第X部」「第X篇」「第X集」或"
            "「第X章」「第X回」「第X节」「第X话」这类标记开头时（X 支持中文简繁体"
            "数字、阿拉伯数字和全角数字），如果标记和后面的标题文字之间没有空格，"
            "就补一个空格。例如「第一卷斜阳如雪」改成「第一卷 斜阳如雪」，"
            "「第一章初来」改成「第一章 初来」；已经有空格的不重复添加，"
            "后面没有标题文字的、以及标记后紧跟标点符号的保持不变。"
        )

    def get_target(self) -> list[str]:
        return [TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET]

    def get_changed_line_count(self) -> int:
        return getattr(self, "_changed_line_count", 0)

    def do_clean(self, lines: list) -> list:
        if not isinstance(lines, list):
            raise TypeError("do_clean(lines) 需要传入列表。")

        if lines and all(isinstance(item, dict) for item in lines):
            # 新协议：一章一条数据（卷标题在这一卷的每一章里重复出现）。
            cleaned_records: list = []
            changed_fields = 0
            for item in lines:
                record: dict = {}
                for field in (TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET):
                    if field not in item:
                        continue
                    value = item[field]
                    if not isinstance(value, str):
                        raise TypeError(f"数据对象的 {field} 必须是字符串。")
                    new_value = _add_space_after_marker(value)
                    if new_value != value:
                        changed_fields += 1
                    record[field] = new_value
                cleaned_records.append(record)
            self._changed_line_count = changed_fields
            return cleaned_records

        cleaned: list = []
        for line in lines:
            if not isinstance(line, str):
                raise TypeError("lines 中的每一项都必须是字符串。")
            if not line.strip():
                continue
            cleaned.append(_add_space_after_marker(line))
        self._changed_line_count = count_changed_lines(lines, cleaned)
        return cleaned


def _add_space_after_marker(line: str) -> str:
    """在标题标记和后面的文字之间补空格。

    只处理位于行首（允许前面有空白）或紧接在另一个标题标记后面的标记，
    避免把标题里普通文字中出现的「第X章」也改掉。
    """
    result: list = []
    index = 0
    previous_marker_end = -1
    while index < len(line):
        if _is_heading_marker_start(line, index, previous_marker_end):
            match = _HEADING_MARKER_RE.match(line, index)
            if match is not None:
                end = match.end()
                result.append(line[index:end])
                if end < len(line) and line[end].isalnum():
                    result.append(" ")
                index = end
                previous_marker_end = end
                continue
        result.append(line[index])
        index += 1
    return "".join(result)


def _is_heading_marker_start(line: str, index: int, previous_marker_end: int) -> bool:
    if line[index] != "第":
        return False
    if index == 0 or line[index - 1].isspace():
        return True
    return index == previous_marker_end
