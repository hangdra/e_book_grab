"""预处理脚本的公共基类（以下划线开头的文件不会出现在设置列表里）。

所有清洗脚本都必须继承这里的 ``PreprocessScript``，并实现：

    get_docs() -> str              这个文件做了什么
    get_target() -> list[str]      要清洗的字段（见下）
    do_clean(lines: list) -> list  清洗数据，返回同结构、同样数量的列表
    get_changed_line_count() -> int  最近一次 do_clean 修改了多少行 / 字段

新协议的字段来自数据库的卷 / 章 / 正文：

    TITLE_LEVEL_1_TARGET = "title_level_1"  卷标题
    TITLE_LEVEL_2_TARGET = "title_level_2"  章标题
    CONTENT_TARGET = "content"              正文（字符串行组成的列表）

``get_target()`` 返回这些字段组成的列表，``do_clean`` 每条数据是一个 dict：

    {"title_level_1": "...", "title_level_2": "...", "content": ["第一段", ...]}

只包含 ``get_target()`` 点名的字段。只清洗卷
（``get_target() == ["title_level_1"]``）时，一卷一条数据；只要包含章标题
或正文，就是一章一条数据，卷标题为这一卷下面的每一章重复一次，保证卷 /
章 / 正文连在一起时是 1:1。``do_clean`` 必须返回同样数量的数据。

旧的 ``get_target()`` 返回字符串（"title" / "content"）的脚本仍然兼容：
标题脚本一次接收整本书的全部卷 / 章标题；正文脚本每次只接收一章正文的
非空文本行。

``count_changed_lines(before, after)`` 是计算修改行数的公共工具，可以在
``do_clean`` 里写 ``self._changed = count_changed_lines(lines, result)``。
新协议的数据对象（dict）同样可以用它比较。
"""

from __future__ import annotations

import sys
from pathlib import Path


_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from ebook_crawler.preprocess import (  # noqa: E402
    CONTENT_TARGET,
    PreprocessScript,
    TITLE_LEVEL_1_TARGET,
    TITLE_LEVEL_2_TARGET,
    count_changed_lines,
)


__all__ = [
    "PreprocessScript",
    "count_changed_lines",
    "TITLE_LEVEL_1_TARGET",
    "TITLE_LEVEL_2_TARGET",
    "CONTENT_TARGET",
]
