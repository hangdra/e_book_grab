"""章节序号清洗：按书籍顺序修正跳号 / 缺失的「第X章」编号。

本文件只清洗 ``title_level_2``（章标题），只改标题里的章节序号，不改标题
其它文字、也不改卷标题和正文。
"""

from __future__ import annotations

import re

from _base import (
    TITLE_LEVEL_2_TARGET,
    PreprocessScript,
    count_changed_lines,
)
from _numeral import format_number_like, parse_number


_CHAPTER_MARKER_RE = re.compile(
    r"(第\s*)(?P<num>[0-9０-９零〇一二三四五六七八九十百千万萬两兩"
    r"壹贰貳叁參肆伍陆陸柒捌玖拾佰仟]+)"
    r"(\s*[章回节節话話])"
)


class RenumberChaptersScript(PreprocessScript):
    """让标题里的章节序号连续：下一章应为上一章编号 + 1。"""

    def get_docs(self) -> str:
        return (
            "按电子书的章节顺序修正章节编号：标题里带有「第X章」这类表述时（X 支持"
            "中文简繁体数字、阿拉伯数字和全角数字），如果下一个编号比上一章小或者"
            "跳号，就改成上一章编号 + 1。例如上一章是 620，下一章写成 261，就改成"
            " 621；上一章是 620，下一章写成 622，就改成 621。第一个匹配到的章节编号"
            "保持不变，没有章节编号的标题（如楔子、番外）不会改动。"
        )

    def get_target(self) -> list[str]:
        return [TITLE_LEVEL_2_TARGET]

    def get_changed_line_count(self) -> int:
        return getattr(self, "_changed_line_count", 0)

    def do_clean(self, lines: list) -> list:
        if not isinstance(lines, list):
            raise TypeError("do_clean(lines) 需要传入列表。")

        if lines and all(isinstance(item, dict) for item in lines):
            return self._clean_records(lines)

        cleaned: list = []
        previous: int | None = None
        for line in lines:
            if not isinstance(line, str):
                raise TypeError("lines 中的每一项都必须是字符串。")
            if not line.strip():
                continue
            match = _CHAPTER_MARKER_RE.search(line)
            value = parse_number(match.group("num")) if match else None
            if match is None or value is None:
                cleaned.append(line)
                continue
            if previous is None:
                previous = value
                cleaned.append(line)
                continue
            expected = previous + 1
            if value != expected:
                raw = match.group("num")
                cleaned.append(
                    line[: match.start("num")]
                    + format_number_like(expected, raw)
                    + line[match.end("num") :]
                )
            else:
                cleaned.append(line)
            previous = expected
        self._changed_line_count = count_changed_lines(lines, cleaned)
        return cleaned

    def _clean_records(self, records: list) -> list:
        cleaned: list = []
        previous: int | None = None
        changed = 0
        for item in records:
            value_text = item.get(TITLE_LEVEL_2_TARGET)
            if not isinstance(value_text, str):
                raise TypeError(f"数据对象的 {TITLE_LEVEL_2_TARGET} 必须是字符串。")
            match = _CHAPTER_MARKER_RE.search(value_text)
            value = parse_number(match.group("num")) if match else None
            record = dict(item)
            if match is None or value is None:
                cleaned.append(record)
                continue
            if previous is None:
                previous = value
                cleaned.append(record)
                continue
            expected = previous + 1
            if value != expected:
                raw = match.group("num")
                record[TITLE_LEVEL_2_TARGET] = (
                    value_text[: match.start("num")]
                    + format_number_like(expected, raw)
                    + value_text[match.end("num") :]
                )
                changed += 1
            cleaned.append(record)
            previous = expected
        self._changed_line_count = changed
        return cleaned
