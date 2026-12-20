"""章节正文清洗与批量应用。

当前清洗规则：如果章节标题出现在正文的**第一个非空行**里，就把这一行出现的
章节标题去掉；如果这一行只有章节标题，则整行删除，只保留后面的正文。

匹配时会忽略空白差异（例如标题是「第二十三章 棺中」、正文第一行是
「第二十三章棺中」），并兼容标题为繁体、正文为简体的情况，以及标题前面
带有卷名的情况。
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Sequence

from .book_text import render_book_text
from .database import Database
from .t2s_converter import is_simplified_text, traditional_to_simplified


logger = logging.getLogger(__name__)

_CHAPTER_MARKER_RE = re.compile(
    r"第[0-9０-９零〇一二三四五六七八九十百千万萬两兩]+[章回节節]"
)
_IGNORABLE_CHARACTERS = "\u200b\u200c\u200d\ufeff"
_SENTENCE_PUNCTUATION = set("，,。.！!？?；;…")
_OPENING_QUOTES = ("「", "『", "“", "‘", '"', "'")
_SIMPLIFIED_CHECKPOINT_NAMES = (
    ".simplified.partial.txt",
    ".simplified.checkpoint.json",
)


class ChapterCleaningError(RuntimeError):
    """清洗任务无法继续时抛出的错误。"""


class UnknownBookError(ChapterCleaningError):
    """按书名筛选时，有书名在当前书库中找不到。"""

    def __init__(self, missing: Sequence[str], available: Sequence[str]) -> None:
        self.missing = list(missing)
        self.available = list(available)
        missing_text = "、".join(self.missing)
        available_text = "、".join(self.available) or "（书库为空）"
        super().__init__(
            f"未找到书名：{missing_text}。当前书库中的书名：{available_text}"
        )


class CleaningBlockedError(ChapterCleaningError):
    """有爬取或转换任务未结束时，拒绝修改书库。"""

    def __init__(self, active_tasks: Sequence[dict[str, Any]]) -> None:
        self.active_tasks = list(active_tasks)
        super().__init__(
            "当前有未结束的爬取或简体转换任务，请等任务结束后再执行清洗"
            f"（共 {len(self.active_tasks)} 个任务）。"
        )


@dataclass(frozen=True)
class ChapterCleanChange:
    """一章正文的清洗结果。"""

    idx: int
    title: str
    old_content: str
    new_content: str
    old_word_count: int
    new_word_count: int


@dataclass
class BookCleanPlan:
    """一本书的清洗计划（同时记录实际执行结果）。"""

    book_id: str
    title: str
    scanned_chapters: int
    changes: list[ChapterCleanChange] = field(default_factory=list)

    @property
    def changed_chapters(self) -> int:
        return len(self.changes)


@dataclass
class CleanReport:
    """一次批量清洗的整体结果。"""

    data_dir: Path
    dry_run: bool
    books: list[BookCleanPlan]
    backup_dir: Path | None = None
    original_txt_written: list[str] = field(default_factory=list)
    simplified_invalidated: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def scanned_chapters(self) -> int:
        return sum(plan.scanned_chapters for plan in self.books)

    @property
    def changed_chapters(self) -> int:
        return sum(plan.changed_chapters for plan in self.books)

    @property
    def changed_books(self) -> int:
        return sum(1 for plan in self.books if plan.changes)


def _normalize_with_indices(text: str) -> tuple[str, list[int]]:
    """把文本归一成可对照的形式，并记录每个归一字符来自原文的下标。"""
    characters: list[str] = []
    indices: list[int] = []
    for index, character in enumerate(text):
        normalized = unicodedata.normalize("NFKC", character).casefold()
        for item in normalized:
            if item.isspace() or item in _IGNORABLE_CHARACTERS:
                continue
            characters.append(item)
            indices.append(index)
    return "".join(characters), indices


def _last_chapter_part(title: str) -> str:
    """从带有卷名的长标题里取出最后一个「第X章 …」部分。"""
    starts = [match.start() for match in _CHAPTER_MARKER_RE.finditer(title)]
    if not starts:
        return title
    return title[starts[-1] :]


@lru_cache(maxsize=None)
def _title_match_variants(title: str) -> tuple[str, ...]:
    """生成章节标题的归一化匹配变体，越长的排在越前面。"""
    stripped = (title or "").strip()
    if not stripped:
        return ()
    bases = [stripped]
    chapter_part = _last_chapter_part(stripped)
    if chapter_part != stripped:
        bases.append(chapter_part)
    variants: set[str] = set()
    for base in bases:
        for candidate in (base, traditional_to_simplified(base)):
            normalized, _ = _normalize_with_indices(candidate)
            if normalized:
                variants.add(normalized)
    return tuple(sorted(variants, key=len, reverse=True))


def _find_title_span(line: str, title: str) -> tuple[int, int] | None:
    """在正文的一行里找到章节标题，返回原文中的 [start, end) 区间。"""
    normalized_line, indices = _normalize_with_indices(line)
    if not normalized_line:
        return None
    matches: list[tuple[int, int]] = []
    for variant in _title_match_variants(title):
        position = normalized_line.find(variant)
        if position < 0:
            continue
        matches.append((position, -len(variant)))
    if not matches:
        return None
    # 先取最靠前的匹配；同一位置优先取更长的标题变体。章节标题通常出现在
    # 行首，前面只可能带少量站点广告或书名 / 卷名残留；如果匹配前面已经
    # 是带逗号、句号的正常句子，就不能把它当成标题，避免误删正文里提到的
    # 章节名（例如「……，莫非是第两千三百九十章绿灵族」）。
    for position, negative_length in sorted(set(matches)):
        prefix = line[: indices[position]].strip()
        if prefix and (
            len(re.sub(r"\s+", "", prefix)) > 30
            or any(char in _SENTENCE_PUNCTUATION for char in prefix)
            or prefix.startswith(_OPENING_QUOTES)
        ):
            continue
        end = position + (-negative_length)
        return indices[position], indices[end - 1] + 1
    return None


def _strip_leading_blank_lines(text: str) -> str:
    return re.sub(r"^(?:[^\S\r\n]*(?:\r\n|\r|\n))+", "", text)


def clean_chapter_content(content: str, title: str) -> str:
    """去掉正文第一个非空行里重复出现的章节标题。

    - 这一行只有章节标题：删除这一行（以及它后面的空行分隔）。
    - 这一行还有其他文字：只删除匹配到的章节标题，保留其余文字。
    - 标题没有出现在第一个非空行：原样返回，不检查后面的行。
    """
    if not isinstance(content, str) or not content:
        return content
    if not (title or "").strip():
        return content

    lines = content.splitlines(keepends=True)
    for index, raw_line in enumerate(lines):
        if not raw_line.strip():
            continue
        body = raw_line.rstrip("\r\n")
        newline = raw_line[len(body) :]
        span = _find_title_span(body, title)
        if span is None:
            return content
        start, end = span
        before = body[:start]
        after = body[end:]

        if not before.strip() and not after.strip():
            # 整行只有章节标题：删除该行，并把开头的空白行一起清掉，
            # 避免正文头部留下一个空行。
            remaining = "".join(lines[:index] + lines[index + 1 :])
            return _strip_leading_blank_lines(remaining)

        if not before.strip():
            remaining = after.lstrip()
        elif not after.strip():
            remaining = before.rstrip()
        else:
            remaining = before + after

        if not remaining.strip():
            remaining = ""
            remaining_content = "".join(lines[:index] + lines[index + 1 :])
            return _strip_leading_blank_lines(remaining_content)

        lines[index] = remaining + newline
        return "".join(lines)
    return content


def _word_count(content: str) -> int:
    return len(re.sub(r"\s", "", content))


def build_book_plan(
    book: dict[str, Any], chapters: Sequence[dict[str, Any]]
) -> BookCleanPlan:
    """根据一本书的章节列表，算出需要清洗的章节，不写任何数据。"""
    changes: list[ChapterCleanChange] = []
    scanned = 0
    for chapter in chapters:
        # 卷标题没有正文，不参与清洗；只处理真正的章节。
        if (chapter.get("kind") or "chapter") == "volume":
            continue
        content = chapter.get("content")
        if content is None:
            continue
        scanned += 1
        title = str(chapter.get("title") or "")
        cleaned = clean_chapter_content(str(content), title)
        if cleaned == content:
            continue
        changes.append(
            ChapterCleanChange(
                idx=int(chapter["idx"]),
                title=title,
                old_content=str(content),
                new_content=cleaned,
                old_word_count=int(chapter.get("word_count") or 0),
                new_word_count=_word_count(cleaned),
            )
        )
    return BookCleanPlan(
        book_id=str(book["id"]),
        title=str(book.get("title") or ""),
        scanned_chapters=scanned,
        changes=changes,
    )


def _safe_data_path(data_dir: Path, relative: str) -> Path:
    root = data_dir.resolve()
    path = (root / relative).resolve()
    if path != root and root not in path.parents:
        raise ChapterCleaningError(f"文件路径不合法：{relative}")
    return path


def _select_books(
    all_books: Sequence[dict[str, Any]], titles: Sequence[str] | None
) -> list[dict[str, Any]]:
    wanted: list[str] = []
    for raw in titles or []:
        title = str(raw).strip()
        if title and title not in wanted:
            wanted.append(title)
    if not wanted:
        return list(all_books)

    available = [str(book.get("title") or "") for book in all_books]
    selected: list[dict[str, Any]] = []
    missing: list[str] = []
    for title in wanted:
        matches = [
            book
            for book in all_books
            if str(book.get("title") or "").strip() == title
        ]
        if matches:
            selected.extend(matches)
        else:
            missing.append(title)
    if missing:
        raise UnknownBookError(missing, available)
    return selected


def _create_backup(
    data_dir: Path,
    db_path: Path,
    db: Database,
    plans: Sequence[BookCleanPlan],
) -> Path:
    """写入真实书库前，备份数据库和受影响书籍的 TXT。"""
    base = data_dir / "backups" / "chapter_cleaner"
    base.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = base / stamp
    suffix = 1
    while backup_dir.exists():
        backup_dir = base / f"{stamp}-{suffix}"
        suffix += 1
    backup_dir.mkdir(parents=False, exist_ok=False)

    source = sqlite3.connect(str(db_path), timeout=15.0)
    destination = sqlite3.connect(str(backup_dir / "library.sqlite3"))
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()

    copied_files: set[str] = set()
    books_manifest: list[dict[str, Any]] = []
    for plan in plans:
        book = db.get_book(plan.book_id)
        if not book:
            continue
        relative_files: list[str] = []
        for key in ("original_file", "simplified_file"):
            relative = book.get(key)
            if relative and relative not in relative_files:
                relative_files.append(str(relative))
        for name in _SIMPLIFIED_CHECKPOINT_NAMES:
            relative_files.append(f"books/{plan.book_id}/{name}")

        for relative in relative_files:
            source_path = _safe_data_path(data_dir, relative)
            if not source_path.is_file():
                continue
            destination_path = backup_dir / relative
            # 备份目录里也校验一次，避免异常路径把文件写到备份目录之外。
            destination_path = _safe_data_path(backup_dir, relative)
            destination_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_path, destination_path)
            copied_files.add(relative)

        books_manifest.append(
            {
                "id": plan.book_id,
                "title": plan.title,
                "changed_chapters": [
                    {"idx": change.idx, "title": change.title}
                    for change in plan.changes
                ],
            }
        )

    manifest = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "source_data_dir": str(data_dir),
        "books": books_manifest,
        "files": sorted(copied_files),
        "restore": (
            "先停止服务，再把本目录的 library.sqlite3 和 books/ 覆盖回数据目录。"
            "覆盖前请备份当前数据。"
        ),
    }
    (backup_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return backup_dir


def _ensure_no_active_tasks(db: Database) -> None:
    active_tasks = db.list_active_tasks()
    if active_tasks:
        raise CleaningBlockedError(active_tasks)


def _invalidate_simplified(
    data_dir: Path, db: Database, book: dict[str, Any]
) -> bool:
    """照后台修改章节时的规则，让旧的简体版失效，避免显示未清洗的旧文本。"""
    book_id = str(book["id"])
    db.clear_simplified_contents(book_id)
    db.clear_simplified_checkpoint(book_id)
    simplified_file = book.get("simplified_file")

    had_simplified = bool(
        simplified_file
        or book.get("simplified_status") not in (None, "none")
        or book.get("simplified_error")
        or book.get("simplified_progress")
        or book.get("simplified_provider")
    )
    if had_simplified:
        db.update_book(
            book_id,
            simplified_status="none",
            simplified_file=None,
            simplified_error=None,
            simplified_progress=0,
            simplified_provider=None,
        )
    if book.get("original_simplified"):
        # 原文本来就是简体的书没有单独存一份简体正文。清洗后重新判断：
        # 仍是简体就恢复「已就绪」，不要留下一个不该出现的「转为简体」。
        current = db.get_book(book_id)
        chapters = db.get_all_chapters(book_id, include_content=True)
        text = render_book_text(current or book, chapters)
        if text.strip() and is_simplified_text(text):
            db.update_book(
                book_id,
                original_simplified=1,
                simplified_status="done",
                simplified_file=None,
                simplified_error=None,
                simplified_progress=1.0,
                simplified_provider=None,
            )
            return False
        db.update_book(book_id, original_simplified=0)
    return had_simplified


def run_chapter_cleaning(
    data_dir: str | Path,
    titles: Sequence[str] | None = None,
    *,
    dry_run: bool = False,
    backup: bool = True,
) -> CleanReport:
    """清洗整个书库，或只清洗指定书名的书。"""
    root = Path(data_dir).expanduser().resolve()
    db_path = root / "library.sqlite3"
    if not db_path.is_file():
        raise ChapterCleaningError(f"找不到书库数据库：{db_path}")

    db = Database(db_path)
    all_books = db.list_books()
    selected = _select_books(all_books, titles)

    plans: list[BookCleanPlan] = []
    for book in selected:
        chapters = db.get_all_chapters(str(book["id"]), include_content=True)
        plans.append(build_book_plan(book, chapters))
    report = CleanReport(data_dir=root, dry_run=dry_run, books=plans)

    changed_plans = [plan for plan in plans if plan.changes]
    if dry_run or not changed_plans:
        return report

    _ensure_no_active_tasks(db)
    if backup:
        report.backup_dir = _create_backup(root, db_path, db, changed_plans)
        # 备份可能耗时；写库前再确认一次没有新启动的任务。
        _ensure_no_active_tasks(db)

    for plan in changed_plans:
        db.save_chapter_cleaning_results(
            plan.book_id,
            [
                (change.idx, change.new_content, change.new_word_count)
                for change in plan.changes
            ],
        )

    for plan in changed_plans:
        book = db.get_book(plan.book_id)
        if not book:
            continue
        if _invalidate_simplified(root, db, book):
            report.simplified_invalidated.append(plan.title)

    return report
