from __future__ import annotations

import io
import re
import sqlite3
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from ebook_crawler.book_text import render_book_text
from ebook_crawler.chapter_cleaner import (
    ChapterCleaningError,
    CleaningBlockedError,
    UnknownBookError,
    clean_chapter_content,
    run_chapter_cleaning,
)
from ebook_crawler.database import Database


def _word_count(text: str) -> int:
    return len(re.sub(r"\s", "", text))


class CleanChapterContentTests(unittest.TestCase):
    def test_removes_heading_line_when_whitespace_differs(self) -> None:
        content = "第二十三章棺中\n\n黑暗中有人在輕聲哭泣。\n\n下一段。"
        self.assertEqual(
            clean_chapter_content(content, "第二十三章 棺中"),
            "黑暗中有人在輕聲哭泣。\n\n下一段。",
        )

    def test_only_removes_heading_and_keeps_other_text(self) -> None:
        content = "第二十三章 棺中 黑暗中有人在輕聲哭泣。\n\n下一段。"
        self.assertEqual(
            clean_chapter_content(content, "第二十三章 棺中"),
            "黑暗中有人在輕聲哭泣。\n\n下一段。",
        )

    def test_removes_heading_at_end_of_line(self) -> None:
        content = "正文内容 第二十三章 棺中\n\n下一段。"
        self.assertEqual(
            clean_chapter_content(content, "第二十三章 棺中"),
            "正文内容\n\n下一段。",
        )

    def test_removes_heading_after_other_prefix_text(self) -> None:
        content = "正文]第一千零三十五章神胎——\n\n石谷下。"
        self.assertEqual(
            clean_chapter_content(content, "第一千零三十五章 神胎"),
            "正文]——\n\n石谷下。",
        )

    def test_traditional_title_matches_simplified_content(self) -> None:
        content = "第一章星空中的青铜巨棺\n\n生命是世间最伟大的奇迹。"
        self.assertEqual(
            clean_chapter_content(content, "第一章 星空中的青銅巨棺"),
            "生命是世间最伟大的奇迹。",
        )

    def test_volume_prefix_in_title_matches_last_chapter_part(self) -> None:
        content = "第九百九十一章紫霧\n\n正文"
        self.assertEqual(
            clean_chapter_content(
                content, "第五卷 名震一方 第六卷 通天靈寶 第九百九十一章 紫霧"
            ),
            "正文",
        )

    def test_traditional_numeral_in_volume_prefixed_title_matches(self) -> None:
        content = "第十卷魔界之戰第兩千一百三十一章得晶\n\n正文"
        self.assertEqual(
            clean_chapter_content(
                content,
                "第十三卷 第十卷 魔界之戰 第兩千一百三十一章 得晶",
            ),
            "第十卷魔界之戰\n\n正文",
        )

    def test_prose_mention_of_title_in_first_line_is_not_removed(self) -> None:
        content = "「綠靈族，莫非是第兩千三百九十章綠靈族\n\n正文"
        self.assertEqual(
            clean_chapter_content(
                content,
                "第十三卷 第十一卷 真仙降世 第兩千三百九十章 綠靈族",
            ),
            content,
        )

    def test_title_only_line_without_newline_becomes_empty(self) -> None:
        self.assertEqual(
            clean_chapter_content("第二十三章 棺中", "第二十三章 棺中"), ""
        )

    def test_leading_blank_lines_are_removed_after_heading_line(self) -> None:
        content = "\n \n第一回 测试\n\n正文"
        self.assertEqual(clean_chapter_content(content, "第一回 测试"), "正文")

    def test_crlf_heading_line_is_removed(self) -> None:
        content = "第二十三章 棺中\r\n\r\n正文"
        self.assertEqual(clean_chapter_content(content, "第二十三章 棺中"), "正文")

    def test_full_width_digits_match_ascii_title(self) -> None:
        content = "第１章 开始\n\n正文"
        self.assertEqual(clean_chapter_content(content, "第1章 开始"), "正文")

    def test_first_line_without_title_is_not_checked_further(self) -> None:
        content = "这一行没有章节标题。\n\n第二十三章 棺中\n\n正文"
        self.assertEqual(
            clean_chapter_content(content, "第二十三章 棺中"), content
        )

    def test_different_chapter_name_is_left_alone(self) -> None:
        content = "第二百四十九章雲斷\n\n正文"
        self.assertEqual(
            clean_chapter_content(content, "第二百四十六章 雲斷"), content
        )

    def test_empty_title_or_content_is_left_alone(self) -> None:
        self.assertEqual(clean_chapter_content("第一回 测试\n正文", " "), "第一回 测试\n正文")
        self.assertEqual(clean_chapter_content("", "第一回 测试"), "")

    def test_cleaning_is_idempotent(self) -> None:
        once = clean_chapter_content(
            "第二章 開始\n\n正文\n\n第二段", "第二章 開始"
        )
        self.assertEqual(clean_chapter_content(once, "第二章 開始"), once)


class _BookFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tempdir = TemporaryDirectory()
        self.addCleanup(self._tempdir.cleanup)
        self.data_dir = Path(self._tempdir.name)
        self.db = Database(self.data_dir / "library.sqlite3")

    def add_book(
        self,
        book_id: str,
        title: str,
        chapters: list[tuple[int, str, str, str] | tuple[int, str, str]],
    ) -> dict:
        rows = []
        for item in chapters:
            idx, chapter_title, content = item[0], item[1], item[2]
            kind = item[3] if len(item) == 4 else "chapter"
            rows.append(
                {
                    "index": idx,
                    "title": chapter_title,
                    "url": f"https://example.test/{book_id}/{idx}",
                    "kind": kind,
                }
            )
        original_file = f"books/{book_id}/{title}.txt"
        self.db.create_book(
            book_id=book_id,
            source_url=f"https://example.test/{book_id}",
            directory_url=f"https://example.test/{book_id}/index",
            title=title,
            author="",
            status="completed",
            original_file=original_file,
            chapters=rows,
        )
        for item in chapters:
            idx, chapter_title, content = item[0], item[1], item[2]
            if content is not None:
                self.db.save_chapter(
                    book_id,
                    idx,
                    title=chapter_title,
                    content=content,
                    word_count=_word_count(content),
                )
        book = self.db.get_book(book_id)
        text = render_book_text(
            book, self.db.get_all_chapters(book_id, include_content=True)
        )
        path = self.data_dir / original_file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8-sig")
        return book


class RunChapterCleaningTests(_BookFixture):
    def test_default_cleans_all_books_updates_db_without_rewriting_txt(self) -> None:
        self.add_book(
            "a" * 32,
            "遮天",
            [
                (1, "第一章 开端", "第一章开端\n\n正文一"),
                (2, "第二章 继续", "第二章 继续\n\n正文二\n\n更多"),
                (3, "第三章 原样", "没有重复标题的正文。"),
                (4, "第一卷 卷名", "第一卷 卷名", "volume"),
            ],
        )
        self.add_book(
            "b" * 32,
            "英雄志",
            [(1, "第一回 江湖", "第一回江湖\n\n正文")],
        )
        old_a = self.db.get_chapter("a" * 32, 1, include_content=True)
        old_crawled_at = old_a["crawled_at"]
        old_txts = {
            book["id"]: (self.data_dir / book["original_file"]).read_text(
                encoding="utf-8-sig"
            )
            for book in self.db.list_books()
        }

        report = run_chapter_cleaning(self.data_dir)

        self.assertEqual(report.changed_books, 2)
        self.assertEqual(report.changed_chapters, 3)
        self.assertEqual(report.scanned_chapters, 4)
        self.assertEqual(report.errors, [])
        self.assertIsNotNone(report.backup_dir)
        self.assertTrue(report.backup_dir.is_dir())
        self.assertEqual(report.original_txt_written, [])

        chapter = self.db.get_chapter("a" * 32, 1, include_content=True)
        self.assertEqual(chapter["content"], "正文一")
        self.assertEqual(chapter["word_count"], 3)
        self.assertEqual(chapter["crawled_at"], old_crawled_at)
        self.assertEqual(
            self.db.get_chapter("a" * 32, 2, include_content=True)["content"],
            "正文二\n\n更多",
        )
        self.assertEqual(
            self.db.get_chapter("a" * 32, 3, include_content=True)["content"],
            "没有重复标题的正文。",
        )
        volume = self.db.get_chapter("a" * 32, 4, include_content=True)
        # 卷只保留标题（现在存在 volumes 表），不再有「正文」。
        self.assertEqual(volume["kind"], "volume")
        self.assertEqual(volume["content"], "")
        self.assertEqual(
            self.db.get_chapter("b" * 32, 1, include_content=True)["content"],
            "正文",
        )

        for book in self.db.list_books():
            chapters = self.db.get_all_chapters(book["id"], include_content=True)
            self.assertEqual(
                book["word_count"],
                sum(
                    int(item["word_count"])
                    for item in chapters
                    if item["kind"] != "volume"
                ),
            )
            # 清洗只改数据库；旧的原文 TXT 不再被当成正文来源，也不会重写。
            legacy_txt = (self.data_dir / book["original_file"]).read_text(
                encoding="utf-8-sig"
            )
            self.assertEqual(legacy_txt, old_txts[book["id"]])

        a_book = self.db.get_book("a" * 32)
        a_text = render_book_text(
            a_book,
            self.db.get_all_chapters("a" * 32, include_content=True),
        )
        self.assertEqual(a_text.count("第一章 开端"), 1)
        self.assertNotIn("第一章开端", a_text)
        self.assertIn("    正文一", a_text)

        with closing(sqlite3.connect(report.backup_dir / "library.sqlite3")) as connection:
            old_content = connection.execute(
                """
                SELECT cc.content
                  FROM chapters c
                  JOIN chapter_contents cc ON cc.chapter_id = c.id
                 WHERE c.book_id = ? AND c.legacy_idx = ?
                """,
                ("a" * 32, 1),
            ).fetchone()[0]
        self.assertEqual(old_content, old_a["content"])
        for book in self.db.list_books():
            backup_txt = (report.backup_dir / book["original_file"]).read_text(
                encoding="utf-8-sig"
            )
            self.assertEqual(backup_txt, old_txts[book["id"]])

        with closing(sqlite3.connect(self.data_dir / "library.sqlite3")) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM chapter_keyword_applications"
                ).fetchone()[0],
                0,
            )

    def test_book_title_only_cleans_selected_book(self) -> None:
        self.add_book(
            "a" * 32, "遮天", [(1, "第一章 开端", "第一章开端\n\n正文一")]
        )
        self.add_book(
            "b" * 32, "英雄志", [(1, "第一回 江湖", "第一回江湖\n\n正文")]
        )
        untouched_before = self.db.get_chapter("b" * 32, 1, include_content=True)

        report = run_chapter_cleaning(self.data_dir, ["遮天"])

        self.assertEqual([plan.title for plan in report.books], ["遮天"])
        self.assertEqual(report.changed_chapters, 1)
        self.assertEqual(
            self.db.get_chapter("a" * 32, 1, include_content=True)["content"],
            "正文一",
        )
        untouched_after = self.db.get_chapter("b" * 32, 1, include_content=True)
        self.assertEqual(untouched_after["content"], untouched_before["content"])

    def test_unknown_book_title_reports_available_titles(self) -> None:
        self.add_book("a" * 32, "遮天", [(1, "第一章 开端", "正文")])
        with self.assertRaises(UnknownBookError) as ctx:
            run_chapter_cleaning(self.data_dir, ["不存在的书"])
        self.assertIn("不存在的书", str(ctx.exception))
        self.assertIn("遮天", str(ctx.exception))

    def test_dry_run_does_not_write_or_backup(self) -> None:
        self.add_book(
            "a" * 32, "遮天", [(1, "第一章 开端", "第一章开端\n\n正文一")]
        )
        report = run_chapter_cleaning(self.data_dir, dry_run=True)
        self.assertEqual(report.changed_chapters, 1)
        self.assertIsNone(report.backup_dir)
        self.assertFalse((self.data_dir / "backups").exists())
        self.assertEqual(
            self.db.get_chapter("a" * 32, 1, include_content=True)["content"],
            "第一章开端\n\n正文一",
        )

    def test_active_task_blocks_write_but_dry_run_still_works(self) -> None:
        self.add_book(
            "a" * 32, "遮天", [(1, "第一章 开端", "第一章开端\n\n正文一")]
        )
        self.db.create_task(
            "crawl", book_id="a" * 32, source_url="https://example.test/a"
        )
        preview = run_chapter_cleaning(self.data_dir, dry_run=True)
        self.assertEqual(preview.changed_chapters, 1)

        with self.assertRaises(CleaningBlockedError):
            run_chapter_cleaning(self.data_dir)
        self.assertFalse((self.data_dir / "backups").exists())
        self.assertEqual(
            self.db.get_chapter("a" * 32, 1, include_content=True)["content"],
            "第一章开端\n\n正文一",
        )

    def test_missing_database_is_an_error(self) -> None:
        with self.assertRaises(ChapterCleaningError):
            run_chapter_cleaning(self.data_dir / "not-exists")

    def test_second_run_is_noop_and_does_not_create_another_backup(self) -> None:
        self.add_book(
            "a" * 32, "遮天", [(1, "第一章 开端", "第一章开端\n\n正文一")]
        )
        first = run_chapter_cleaning(self.data_dir)
        self.assertEqual(first.changed_chapters, 1)
        backups_dir = self.data_dir / "backups" / "chapter_cleaner"
        self.assertEqual(len(list(backups_dir.iterdir())), 1)

        second = run_chapter_cleaning(self.data_dir)
        self.assertEqual(second.changed_chapters, 0)
        self.assertIsNone(second.backup_dir)
        self.assertEqual(len(list(backups_dir.iterdir())), 1)

    def test_no_backup_option_still_updates_content(self) -> None:
        self.add_book(
            "a" * 32, "遮天", [(1, "第一章 开端", "第一章开端\n\n正文一")]
        )
        report = run_chapter_cleaning(self.data_dir, backup=False)
        self.assertEqual(report.changed_chapters, 1)
        self.assertIsNone(report.backup_dir)
        self.assertFalse((self.data_dir / "backups").exists())
        self.assertEqual(
            self.db.get_chapter("a" * 32, 1, include_content=True)["content"],
            "正文一",
        )

    def test_old_simplified_contents_are_invalidated_in_database(self) -> None:
        self.add_book(
            "a" * 32, "遮天", [(1, "第一章 开端", "第一章开端\n\n正文一")]
        )
        book = self.db.get_book("a" * 32)
        simplified = f"books/{book['id']}/遮天_简体.txt"
        simplified_path = self.data_dir / simplified
        simplified_path.write_text("旧简体内容", encoding="utf-8-sig")
        self.db.save_simplified_contents(book["id"], {1: "旧简体内容"})
        self.db.save_simplified_checkpoint(
            book["id"],
            source_digest="legacy-digest",
            source_chars=4,
            segment_count=1,
            next_segment=0,
            converted_chars=0,
            provider_chars={},
            partial_text="旧断点",
        )
        self.db.update_book(
            book["id"],
            simplified_status="done",
            simplified_file=simplified,
            simplified_progress=1.0,
            simplified_provider="baidu",
        )

        report = run_chapter_cleaning(self.data_dir)

        self.assertEqual(report.simplified_invalidated, ["遮天"])
        self.assertEqual(self.db.count_simplified_contents(book["id"]), 0)
        self.assertIsNone(self.db.get_simplified_checkpoint(book["id"]))
        updated = self.db.get_book(book["id"])
        self.assertEqual(updated["simplified_status"], "none")
        self.assertIsNone(updated["simplified_file"])
        self.assertEqual(updated["simplified_progress"], 0)
        self.assertIsNone(updated["simplified_provider"])
        # 历史遗留的 TXT 文件不再被读取，也不再由清洗流程删除。
        self.assertTrue(simplified_path.exists())

    def test_original_simplified_book_stays_ready_after_cleaning(self) -> None:
        self.add_book(
            "b" * 32,
            "简体原书",
            [
                (
                    1,
                    "第一章 开始",
                    "第一章 开始\n\n这是已经简体的正文，窗外下着雨，他翻开书页，"
                    "故事从这里开始。",
                )
            ],
        )
        book_id = "b" * 32
        self.db.update_book(
            book_id,
            original_simplified=1,
            simplified_status="done",
            simplified_progress=1.0,
        )

        report = run_chapter_cleaning(self.data_dir)

        self.assertEqual(report.simplified_invalidated, [])
        updated = self.db.get_book(book_id)
        self.assertTrue(updated["original_simplified"])
        self.assertEqual(updated["simplified_status"], "done")
        self.assertEqual(
            self.db.get_chapter(book_id, 1, include_content=True)["content"],
            "这是已经简体的正文，窗外下着雨，他翻开书页，故事从这里开始。",
        )

    def test_cli_dry_run_and_unknown_title_exit_codes(self) -> None:
        self.add_book(
            "a" * 32, "遮天", [(1, "第一章 开端", "第一章开端\n\n正文一")]
        )
        from clean_chapters import main

        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["--dry-run", "--data-dir", str(self.data_dir)])
        self.assertEqual(code, 0)
        self.assertIn("预览模式", out.getvalue())
        self.assertIn("清洗 1 章", out.getvalue())

        err = io.StringIO()
        with redirect_stderr(err):
            code = main(["--data-dir", str(self.data_dir), "不存在的书"])
        self.assertEqual(code, 2)
        self.assertIn("遮天", err.getvalue())


if __name__ == "__main__":
    unittest.main()
