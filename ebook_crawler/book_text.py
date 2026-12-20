"""整本 TXT 的纯文本渲染。

这里的函数不依赖数据库或网络，供后台下载和简繁转换共用，
保证几处导出的 TXT 使用完全相同的章节标题、缩进和空行格式。
"""

from __future__ import annotations

from typing import Any


BODY_PARAGRAPH_INDENT = "    "


def indent_body_paragraphs(content: str) -> str:
    """正文每个段落固定缩进 4 个半角空格，空行仍作为段间分隔。"""
    lines: list[str] = []
    for line in content.splitlines():
        paragraph = line.strip()
        lines.append(f"{BODY_PARAGRAPH_INDENT}{paragraph}" if paragraph else "")
    return "\n".join(lines)


def _volume_titles_by_id(chapters: list[dict[str, Any]]) -> dict[int, str]:
    """卷行 id → 卷标题。章节的 volume_id 指向这里（分表后的卷归属关系）。"""
    titles: dict[int, str] = {}
    for chapter in chapters:
        if (chapter.get("kind") or "chapter") != "volume":
            continue
        raw_id = chapter.get("id")
        if raw_id is None:
            continue
        try:
            titles[int(raw_id)] = str(chapter.get("title") or "").strip()
        except (TypeError, ValueError):
            continue
    return titles


def _effective_volume_title(
    chapter: dict[str, Any],
    volume_titles_by_id: dict[int, str],
    adjacent_volume: str,
) -> str:
    """取这一章所属的卷名。

    新数据用 chapters.volume_id 这个关系字段；旧数据（以及测试里手工构造的
    行）没有 volume_id 时，才退回按目录顺序「前面最近的卷行」。单章手填的
    volume_title_override 优先级最高。
    """
    override = chapter.get("volume_title_override")
    if override is not None:
        return str(override).strip()
    if "volume_id" in chapter:
        raw_id = chapter.get("volume_id")
        if raw_id is None:
            return ""
        try:
            title = volume_titles_by_id.get(int(raw_id))
        except (TypeError, ValueError):
            title = None
        if title is not None:
            return title
        # 关系 id 找不到卷行时（例如旧接口整理出的行），再看查询带的卷名。
        return str(chapter.get("volume_title") or "").strip()
    return adjacent_volume


def render_book_segments(
    chapters: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], str]]:
    """按章节切分导出文本，返回 (章节, 该章节负责的文本段)。

    各段直接拼接后必须和 ``render_book_text`` 的整本输出完全一致，
    这样简体转换才能以章节为断点保存进度，并在中断后从下一章继续。

    只有已经下载到正文的章节（包括字数不足的不合规章节）会进入导出文本；
    还没有下载的失败章节会被跳过。卷标题只在该卷下面至少有一章可导出时
    才会保留，避免整卷都失败时留下孤立的卷标题。
    """
    blocks: list[tuple[dict[str, Any], str]] = []
    volume_titles_by_id = _volume_titles_by_id(chapters)
    adjacent_volume = ""
    current_heading = ""
    for index, chapter in enumerate(chapters):
        title = (chapter.get("title") or "").strip() or f"第{chapter['idx']}章"
        if (chapter.get("kind") or "chapter") == "volume":
            adjacent_volume = (chapter.get("title") or "").strip()
            following = chapters[index + 1 :]
            has_downloaded_chapter = False
            for next_chapter in following:
                if (next_chapter.get("kind") or "chapter") == "volume":
                    break
                if next_chapter.get("content") is not None:
                    has_downloaded_chapter = True
                    break
            if not has_downloaded_chapter or not adjacent_volume:
                continue
            # 卷标题顶头写，紧接着的下一行就是它下面第一章的标题。
            blocks.append((chapter, title))
            current_heading = title
            continue
        content = chapter.get("content")
        if content is None:
            continue
        # 按章节自己的卷归属写卷标题（卷可以跨章节重复出现，也可以只作用于
        # 插入的一章）；连续的相同卷名只写一次。
        effective_volume = _effective_volume_title(
            chapter, volume_titles_by_id, adjacent_volume
        )
        if effective_volume != current_heading:
            if effective_volume:
                blocks.append((chapter, effective_volume))
            current_heading = effective_volume
        block = "\n".join(
            [title, "", indent_body_paragraphs(content.strip()), ""]
        )
        blocks.append((chapter, block))
    segments: list[tuple[dict[str, Any], str]] = []
    for index, (chapter, block) in enumerate(blocks):
        if index < len(blocks) - 1:
            segments.append((chapter, block + "\n"))
        else:
            segments.append((chapter, block.rstrip() + "\n"))
    return segments


def render_book_text(
    book: dict[str, Any], chapters: list[dict[str, Any]]
) -> str:
    """生成正文 TXT：只写章节标题和正文，不写书名、来源等信息头。"""
    return "".join(text for _, text in render_book_segments(chapters)) or "\n"
