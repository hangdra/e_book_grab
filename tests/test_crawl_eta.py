from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from ebook_crawler.config import Settings
from ebook_crawler.service import LibraryService

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _NoopTranslator:
    def convert(self, text: str, target: str = "简", *, progress_callback=None) -> str:
        return text


class CrawlEtaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        settings = Settings(
            data_dir=Path(self.tempdir.name) / "data",
            web_dir=PROJECT_ROOT / "web",
            request_interval=0.0,
            request_delay=0.0,
            proxy_url=None,
        )
        self.service = LibraryService(
            settings, translator=_NoopTranslator(), start_workers=False
        )
        self.addCleanup(self.service.shutdown, False)
        self.book = self.service.db.create_book(
            book_id="eta-book",
            source_url="http://example.test/book/1.html",
            directory_url="http://example.test/book/1/",
            title="ETA 测试",
            author="作者",
            status="crawling",
            original_file=None,
            chapters=[
                {
                    "index": index,
                    "title": f"第{index}章",
                    "url": f"http://example.test/book/1/{index}.html",
                }
                for index in range(1, 21)
            ],
        )
        self.service.db.update_book(self.book["id"], crawled_chapters=5)

    def _running_task(self, kind: str = "crawl") -> dict:
        task = self.service.db.create_task(kind, book_id=self.book["id"])
        self.service.db.update_task(task["id"], status="running")
        refreshed = self.service.db.get_task(task["id"])
        assert refreshed is not None
        return refreshed

    def test_no_estimate_before_two_chapters_finish(self) -> None:
        task = self._running_task()
        self.assertIsNone(self.service._public_task(task)["eta_seconds"])

        self.service._recent_chapter_finish[task["id"]] = [100.0]
        self.assertIsNone(self.service._public_task(task)["eta_seconds"])

    def test_eta_uses_average_of_recent_chapter_durations(self) -> None:
        task = self._running_task()
        # 剩余 15 章，最近 10 个间隔各 2 秒 → 15 * 2 = 30 秒。
        self.service._recent_chapter_finish[task["id"]] = [
            1000.0 + 2 * index for index in range(11)
        ]
        public = self.service._public_task(task)
        self.assertEqual(public["eta_seconds"], 30)

    def test_eta_ignores_samples_older_than_the_last_ten_durations(self) -> None:
        task = self._running_task()
        # 开头的 500 秒长间隔（例如暂停）不在最近 10 个间隔里，不应影响估算。
        self.service._recent_chapter_finish[task["id"]] = [
            0.0,
            500.0,
            *[1000.0 + 3 * index for index in range(11)],
        ]
        self.assertEqual(self.service._public_task(task)["eta_seconds"], 45)

    def test_eta_is_only_for_running_crawl_tasks(self) -> None:
        task = self._running_task()
        self.service._recent_chapter_finish[task["id"]] = [
            1000.0 + index for index in range(11)
        ]
        self.assertEqual(self.service._public_task(task)["eta_seconds"], 15)

        self.service.db.update_task(task["id"], status="paused")
        paused = self.service.db.get_task(task["id"])
        self.assertIsNone(self.service._public_task(paused)["eta_seconds"])

        convert_task = self._running_task(kind="convert")
        self.service._recent_chapter_finish[convert_task["id"]] = [
            1000.0 + index for index in range(11)
        ]
        self.assertIsNone(self.service._public_task(convert_task)["eta_seconds"])

    def test_no_estimate_when_no_chapters_remain(self) -> None:
        task = self._running_task()
        self.service._recent_chapter_finish[task["id"]] = [
            1000.0 + index for index in range(11)
        ]
        self.service.db.update_book(self.book["id"], crawled_chapters=20)
        self.assertIsNone(self.service._public_task(task)["eta_seconds"])

    def test_record_chapter_finish_keeps_only_recent_samples(self) -> None:
        task = self._running_task()
        self.service._recent_chapter_finish[task["id"]] = []
        with mock.patch(
            "ebook_crawler.service.time.monotonic",
            side_effect=[float(value) for value in range(30)],
        ):
            for _ in range(30):
                self.service._record_chapter_finish(task["id"])
        samples = self.service._recent_chapter_finish[task["id"]]
        self.assertEqual(len(samples), 11)
        self.assertEqual(samples[0], 19.0)
        self.assertEqual(samples[-1], 29.0)


if __name__ == "__main__":
    unittest.main()
