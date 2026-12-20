#!/usr/bin/env python3
"""批量清洗章节正文里重复出现的章节标题。

用法（不传书名时处理书库里所有已下载的电子书）：
    python clean_chapters.py
    python clean_chapters.py 遮天
    python clean_chapters.py 遮天 英雄志
    python clean_chapters.py --book 遮天
    python clean_chapters.py --dry-run
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Sequence

from ebook_crawler.chapter_cleaner import (
    ChapterCleaningError,
    CleanReport,
    CleaningBlockedError,
    UnknownBookError,
    run_chapter_cleaning,
)


def _default_data_dir() -> Path:
    root = Path(__file__).resolve().parent
    raw = os.environ.get("EBOOK_DATA_DIR", "").strip()
    return Path(raw).expanduser().resolve() if raw else (root / "data").resolve()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "清洗章节正文：如果章节标题出现在正文第一个非空行，就把标题去掉；"
            "这一行只有标题时整行删除。"
        ),
        epilog=(
            "示例：\n"
            "  python clean_chapters.py              # 全部已下载电子书\n"
            "  python clean_chapters.py 遮天          # 只清洗《遮天》\n"
            "  python clean_chapters.py --dry-run     # 只预览，不写数据\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "titles",
        nargs="*",
        metavar="书名",
        help="要清洗的书名（可多个）；不传时处理所有已下载的电子书",
    )
    parser.add_argument(
        "-b",
        "--book",
        action="append",
        default=[],
        metavar="书名",
        help="按书名选择要清洗的书，可重复多次",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只统计将要清洗的章节，不修改数据库",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        help="数据目录（默认读取 EBOOK_DATA_DIR，否则为项目下的 data/）",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="写入前不备份数据库",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="逐章列出被清洗的章节",
    )
    return parser


def _print_report(report: CleanReport, *, verbose: bool) -> None:
    print(f"数据目录：{report.data_dir}")
    if not report.books:
        print("书库里还没有电子书。")
        return

    for plan in report.books:
        if plan.changes:
            print(
                f"《{plan.title}》检查 {plan.scanned_chapters} 章，"
                f"清洗 {plan.changed_chapters} 章"
            )
            if verbose:
                for change in plan.changes:
                    print(f"  - 第 {change.idx} 条：{change.title}")
        else:
            print(
                f"《{plan.title}》检查 {plan.scanned_chapters} 章，无需清洗"
            )

    print(
        f"合计：{len(report.books)} 本书、{report.scanned_chapters} 章，"
        f"需要清洗 {report.changed_books} 本、{report.changed_chapters} 章。"
    )

    if report.dry_run:
        print("预览模式（--dry-run）：没有修改数据库或任何文件。")
        return
    if not report.changed_chapters:
        print("没有发现需要清洗的章节，未修改任何数据。")
        return
    if report.backup_dir:
        print(f"备份目录：{report.backup_dir}")
    print(
        f"已更新 {report.changed_books} 本书的 {report.changed_chapters} 章正文"
        f"，旧简体版失效 {len(report.simplified_invalidated)} 本。"
    )
    if report.simplified_invalidated:
        print(
            "旧简体版需要时请在页面里重新点击「转为简体」："
            + "、".join(f"《{title}》" for title in report.simplified_invalidated)
        )
    if report.errors:
        print("以下操作出错：", file=sys.stderr)
        for message in report.errors:
            print(f"  - {message}", file=sys.stderr)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    titles = [*args.titles, *args.book]
    data_dir = (
        args.data_dir.expanduser().resolve()
        if args.data_dir is not None
        else _default_data_dir()
    )
    try:
        report = run_chapter_cleaning(
            data_dir,
            titles,
            dry_run=args.dry_run,
            backup=not args.no_backup,
        )
    except UnknownBookError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except CleaningBlockedError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (ChapterCleaningError, OSError) as exc:
        print(f"清洗失败：{exc}", file=sys.stderr)
        return 1

    _print_report(report, verbose=args.verbose)
    return 1 if report.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
