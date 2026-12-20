"""卷序号清洗：卷号不能比之前出现过的最大卷号小，也不能跳号。

本文件只清洗 ``title_level_1``（卷标题），只改标题里的卷序号，不改标题
其它文字、也不改章标题和正文。
"""

from __future__ import annotations

import re

from _base import (
    TITLE_LEVEL_1_TARGET,
    PreprocessScript,
    count_changed_lines,
)
from _numeral import format_number_like, parse_number


_VOLUME_MARKER_RE = re.compile(
    r"(第\s*)(?P<num>[0-9０-９零〇一二三四五六七八九十百千万萬两兩"
    r"壹贰貳叁參肆伍陆陸柒捌玖拾佰仟]+)(\s*卷)"
)


class RenumberVolumesScript(PreprocessScript):
    """让卷标题的序号不能倒退、也不能跳号。"""

    def get_docs(self) -> str:
        return (
            "按电子书的章节顺序修正卷序号：如果下一个「第X卷」比之前出现过的"
            "最大卷号小（例如第一卷出现在第二卷后面），就改成之前最大的卷号；"
            "如果比之前最大卷号大超过 1（例如前面是 1，后面直接是 3，少了 2），"
            "就改成最大卷号 + 1（变成第 2 卷）。只修改带「第X卷」的标题，"
            "X 支持中文简繁体数字、阿拉伯数字和全角数字；第一个卷号保持不变。"
        )

    def get_target(self) -> list[str]:
        return [TITLE_LEVEL_1_TARGET]

    def get_changed_line_count(self) -> int:
        return getattr(self, "_changed_line_count", 0)

    def do_clean(self, lines: list) -> list:
        if not isinstance(lines, list):
            raise TypeError("do_clean(lines) 需要传入列表。")

        if lines and all(isinstance(item, dict) for item in lines):
            return self._clean_records(lines)

        cleaned: list = []
        highest: int | None = None
        for line in lines:
            if not isinstance(line, str):
                raise TypeError("lines 中的每一项都必须是字符串。")
            if not line.strip():
                continue
            match = _VOLUME_MARKER_RE.search(line)
            value = parse_number(match.group("num")) if match else None
            if match is None or value is None:
                cleaned.append(line)
                continue
            if highest is None:
                highest = value
                cleaned.append(line)
                continue
            if value < highest:
                expected = highest
            elif value > highest + 1:
                expected = highest + 1
            else:
                expected = value
            if expected != value:
                raw = match.group("num")
                cleaned.append(
                    line[: match.start("num")]
                    + format_number_like(expected, raw)
                    + line[match.end("num") :]
                )
            else:
                cleaned.append(line)
            highest = max(highest, expected)
        self._changed_line_count = count_changed_lines(lines, cleaned)
        return cleaned

    def _clean_records(self, records: list) -> list:
        cleaned: list = []
        highest: int | None = None
        changed = 0
        for item in records:
            title = item.get(TITLE_LEVEL_1_TARGET)
            if not isinstance(title, str):
                raise TypeError(f"数据对象的 {TITLE_LEVEL_1_TARGET} 必须是字符串。")
            match = _VOLUME_MARKER_RE.search(title)
            value = parse_number(match.group("num")) if match else None
            record = dict(item)
            if match is None or value is None:
                cleaned.append(record)
                continue
            if highest is None:
                highest = value
                cleaned.append(record)
                continue
            if value < highest:
                expected = highest
            elif value > highest + 1:
                expected = highest + 1
            else:
                expected = value
            if expected != value:
                raw = match.group("num")
                record[TITLE_LEVEL_1_TARGET] = (
                    title[: match.start("num")]
                    + format_number_like(expected, raw)
                    + title[match.end("num") :]
                )
                changed += 1
            cleaned.append(record)
            highest = max(highest, expected)
        self._changed_line_count = changed
        return cleaned
