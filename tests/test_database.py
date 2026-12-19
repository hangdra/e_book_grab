from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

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


if __name__ == "__main__":
    unittest.main()
