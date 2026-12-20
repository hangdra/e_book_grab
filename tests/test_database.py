from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ebook_crawler.database import Database


class PausedTaskRecoveryTests(unittest.TestCase):
    def test_paused_tasks_survive_restart_recovery(self) -> None:
        with TemporaryDirectory() as temp_dir:
            database = Database(Path(temp_dir) / "library.sqlite3")
            book_id = "a" * 32
            database.create_book(
                book_id=book_id,
                source_url="http://example.com/book/1.html",
                directory_url="http://example.com/novel/1/1/index.html",
                title="暂停测试",
                author="",
                status="crawling",
                original_file=None,
                chapters=[
                    {
                        "index": 1,
                        "title": "第一章",
                        "url": "http://example.com/novel/1/1/1.html",
                    }
                ],
            )
            crawl_task = database.create_task(
                "crawl", book_id=book_id, source_url="http://example.com/book/1.html"
            )
            database.update_task(crawl_task["id"], status="paused")
            database.update_book(book_id, simplified_status="converting")
            convert_task = database.create_task(
                "convert", book_id=book_id, source_url="http://example.com/book/1.html"
            )
            database.update_task(convert_task["id"], status="paused")

            database.recover_interrupted()

            self.assertEqual(database.get_task(crawl_task["id"])["status"], "paused")
            self.assertEqual(database.get_task(convert_task["id"])["status"], "paused")
            book = database.get_book(book_id)
            self.assertEqual(book["status"], "paused")
            self.assertEqual(book["simplified_status"], "paused")


class ActiveTaskOrderTests(unittest.TestCase):
    def test_status_changes_do_not_move_active_tasks(self) -> None:
        with TemporaryDirectory() as temp_dir:
            database = Database(Path(temp_dir) / "library.sqlite3")
            timestamps = [
                "2026-01-01T00:00:01+00:00",
                "2026-01-01T00:00:02+00:00",
                "2026-01-01T00:00:03+00:00",
            ]
            with patch(
                "ebook_crawler.database.now_utc", side_effect=timestamps
            ):
                tasks = [
                    database.create_task("crawl", source_url=f"http://example.com/{index}")
                    for index in range(3)
                ]
            expected = [task["id"] for task in tasks]
            self.assertEqual(
                [task["id"] for task in database.list_active_tasks()], expected
            )

            database.update_task(tasks[0]["id"], status="paused")
            database.update_task(tasks[1]["id"], status="running")
            database.update_task(tasks[2]["id"], status="queued")
            self.assertEqual(
                [task["id"] for task in database.list_active_tasks()], expected
            )

            database.update_task(tasks[0]["id"], status="queued")
            database.update_task(tasks[1]["id"], status="paused")
            database.update_task(tasks[2]["id"], status="running")
            self.assertEqual(
                [task["id"] for task in database.list_active_tasks()], expected
            )

    def test_tasks_created_in_same_second_keep_insertion_order(self) -> None:
        with TemporaryDirectory() as temp_dir:
            database = Database(Path(temp_dir) / "library.sqlite3")
            with patch(
                "ebook_crawler.database.now_utc",
                return_value="2026-01-01T00:00:00+00:00",
            ):
                tasks = [
                    database.create_task("crawl", source_url=f"http://example.com/{index}")
                    for index in range(3)
                ]
            database.update_task(tasks[0]["id"], status="paused")
            database.update_task(tasks[2]["id"], status="running")
            self.assertEqual(
                [task["id"] for task in database.list_active_tasks()],
                [task["id"] for task in tasks],
            )


class LegacyBookSchemaMigrationTests(unittest.TestCase):
    def test_old_books_table_gets_simplified_provider_column(self) -> None:
        with TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "library.sqlite3"
            connection = sqlite3.connect(path)
            connection.executescript(
                """
                CREATE TABLE books (
                    id TEXT PRIMARY KEY,
                    source_url TEXT NOT NULL,
                    directory_url TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL,
                    author TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    total_chapters INTEGER NOT NULL DEFAULT 0,
                    crawled_chapters INTEGER NOT NULL DEFAULT 0,
                    word_count INTEGER NOT NULL DEFAULT 0,
                    original_file TEXT,
                    simplified_file TEXT,
                    simplified_status TEXT NOT NULL DEFAULT 'none',
                    simplified_error TEXT,
                    simplified_progress REAL NOT NULL DEFAULT 0,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );
                """
            )
            connection.close()

            Database(path)

            connection = sqlite3.connect(path)
            try:
                columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(books)")
                }
            finally:
                connection.close()
            self.assertIn("simplified_provider", columns)


class LegacyTaskSchemaMigrationTests(unittest.TestCase):
    def test_old_tasks_table_gets_title_column(self) -> None:
        with TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "library.sqlite3"
            connection = sqlite3.connect(path)
            connection.executescript(
                """
                CREATE TABLE tasks (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    book_id TEXT,
                    source_url TEXT,
                    progress REAL NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT '',
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT
                );
                """
            )
            connection.close()

            database = Database(path)

            connection = sqlite3.connect(path)
            try:
                columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(tasks)")
                }
            finally:
                connection.close()
            self.assertIn("title", columns)
            task = database.create_task(
                "crawl",
                source_url="https://ixdzs8.com/read/18025/",
                title="英雄志",
            )
            self.assertEqual(task["title"], "英雄志")


class LegacyChapterStorageMigrationTests(unittest.TestCase):
    def test_flat_volume_chapter_rows_are_migrated_to_normalized_tables(self) -> None:
        with TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "library.sqlite3"
            connection = sqlite3.connect(path)
            connection.executescript(
                """
                CREATE TABLE books (
                    id TEXT PRIMARY KEY,
                    source_url TEXT NOT NULL,
                    directory_url TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL,
                    author TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    total_chapters INTEGER NOT NULL DEFAULT 0,
                    crawled_chapters INTEGER NOT NULL DEFAULT 0,
                    word_count INTEGER NOT NULL DEFAULT 0,
                    original_file TEXT,
                    simplified_file TEXT,
                    simplified_status TEXT NOT NULL DEFAULT 'none',
                    simplified_error TEXT,
                    simplified_progress REAL NOT NULL DEFAULT 0,
                    serial_status TEXT NOT NULL DEFAULT 'unknown',
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );
                CREATE TABLE chapters (
                    book_id TEXT NOT NULL,
                    idx INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'chapter',
                    content TEXT,
                    word_count INTEGER NOT NULL DEFAULT 0,
                    crawled_at TEXT,
                    volume_title_override TEXT,
                    PRIMARY KEY (book_id, idx),
                    UNIQUE (book_id, url),
                    FOREIGN KEY (book_id) REFERENCES books(id) ON DELETE CASCADE
                );
                CREATE TABLE chapter_keyword_applications (
                    book_id TEXT NOT NULL,
                    idx INTEGER NOT NULL,
                    applied_at TEXT NOT NULL,
                    PRIMARY KEY (book_id, idx),
                    FOREIGN KEY (book_id, idx)
                        REFERENCES chapters(book_id, idx) ON DELETE CASCADE
                );
                """
            )
            connection.execute(
                """
                INSERT INTO books
                    (id, source_url, directory_url, title, status,
                     total_chapters, crawled_chapters, word_count,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 4, 4, 0, ?, ?)
                """,
                (
                    "b" * 32,
                    "https://example.test/book",
                    "https://example.test/book/index",
                    "迁移测试",
                    "completed",
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                ),
            )
            connection.executemany(
                """
                INSERT INTO chapters
                    (book_id, idx, title, url, kind, content, word_count, crawled_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    ("b" * 32, 1, "第一卷", "u1", "volume", "", 0, "t1"),
                    ("b" * 32, 2, "第一章", "u2", "chapter", "正文一", 3, "t2"),
                    ("b" * 32, 3, "第二卷", "u3", "volume", "", 0, "t3"),
                    ("b" * 32, 4, "第二章", "u4", "chapter", "正文二", 3, "t4"),
                ],
            )
            connection.execute(
                "INSERT INTO chapter_keyword_applications (book_id, idx, applied_at) VALUES (?, 2, 't5')",
                ("b" * 32,),
            )
            connection.commit()
            connection.close()

            database = Database(path)
            book = database.get_book("b" * 32)
            self.assertEqual(book["total_chapters"], 2)
            self.assertEqual(book["crawled_chapters"], 2)
            self.assertEqual(book["word_count"], 6)

            connection = sqlite3.connect(path)
            try:
                chapter_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(chapters)")
                }
                self.assertIn("seq", chapter_columns)
                self.assertNotIn("kind", chapter_columns)
                chapter_rows = connection.execute(
                    "SELECT seq, legacy_idx, volume_id FROM chapters ORDER BY seq"
                ).fetchall()
                self.assertEqual([(row[0], row[1]) for row in chapter_rows], [(1, 2), (2, 4)])
                self.assertIsNotNone(chapter_rows[0][2])
                self.assertIsNotNone(chapter_rows[1][2])
                volume_titles = [
                    row[0]
                    for row in connection.execute(
                        "SELECT title FROM volumes ORDER BY seq"
                    ).fetchall()
                ]
                self.assertEqual(volume_titles, ["第一卷", "第二卷"])
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM chapter_contents"
                    ).fetchone()[0],
                    2,
                )
            finally:
                connection.close()

            chapters = database.get_all_chapters("b" * 32, include_content=True)
            self.assertEqual(
                [(row["idx"], row["kind"], row["title"]) for row in chapters],
                [
                    (1, "volume", "第一卷"),
                    (2, "chapter", "第一章"),
                    (3, "volume", "第二卷"),
                    (4, "chapter", "第二章"),
                ],
            )
            self.assertEqual(chapters[1]["content"], "正文一")
            self.assertEqual(
                database.get_applied_keyword_chapter_indexes("b" * 32), {2}
            )
            # 再次打开不应重复迁移。
            Database(path)
            self.assertEqual(
                database.get_all_chapters("b" * 32, include_content=False)[1]["title"],
                "第一章",
            )


if __name__ == "__main__":
    unittest.main()
