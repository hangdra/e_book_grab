from __future__ import annotations

import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import quote

import requests

from ebook_crawler import parser as P
from ebook_crawler.config import Settings
from ebook_crawler.fetcher import FetchResult
from ebook_crawler.server import create_server
from ebook_crawler.service import LibraryService
from ebook_crawler.urls import (
    build_hjwzw_search_url,
    canonical_book_start_url,
    hjwzw_book_id,
    is_book_source_url,
    is_hjwzw_search_url,
    normalize_user_url,
    site_key,
)
from tests.fixture_site import (
    BOOKS,
    FixtureSite,
    render_hjwzw_chapter,
    render_hjwzw_directory,
    render_hjwzw_search,
)


PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = PROJECT_ROOT / "web"


class HjwzwParserTests(unittest.TestCase):
    def test_url_helpers(self) -> None:
        detail = "https://tw.hjwzw.com/Book/5416"
        directory = "https://tw.hjwzw.com/Book/Chapter/5416"
        chapter = "https://tw.hjwzw.com/Book/Read/5416,1091826"
        search = "https://tw.hjwzw.com/List/%E8%8B%B1%E9%9B%84%E5%BF%97"

        self.assertEqual(site_key(detail), "hjwzw")
        self.assertEqual(hjwzw_book_id(detail), "5416")
        self.assertEqual(hjwzw_book_id(directory), "5416")
        self.assertEqual(hjwzw_book_id(chapter), "5416")
        self.assertEqual(canonical_book_start_url(detail), directory)
        self.assertEqual(canonical_book_start_url(chapter), directory)
        self.assertTrue(is_book_source_url(detail))
        self.assertTrue(is_book_source_url(chapter))
        self.assertFalse(is_book_source_url(search))
        self.assertTrue(is_hjwzw_search_url(search))
        self.assertEqual(build_hjwzw_search_url("英雄志"), search)
        self.assertEqual(
            normalize_user_url("tw.hjwzw.com/Book/5416", ("tw.hjwzw.com",)),
            detail,
        )

    def test_search_results_are_parsed(self) -> None:
        html = render_hjwzw_search("測試")
        url = "https://tw.hjwzw.com/List/測試"
        books = P.parse_hjwzw_search_results(html, url)
        self.assertEqual([book.title for book in books], ["測試之書"])
        self.assertEqual(books[0].url, "https://tw.hjwzw.com/Book/1001")
        self.assertIn("作者甲", books[0].intro)
        self.assertEqual(P.parse_hjwzw_search_results(render_hjwzw_search("無此書"), url), [])

    def test_directory_parsing(self) -> None:
        html = render_hjwzw_directory(BOOKS["1001"])
        directory = P.parse_book_directory(
            html, "https://tw.hjwzw.com/Book/Chapter/1001"
        )
        self.assertEqual(directory.title, "測試之書")
        self.assertEqual(directory.author, "作者甲")
        self.assertEqual(
            [chapter.title for chapter in directory.chapters],
            ["第一章 初見", "第二章 遠行", "終章"],
        )
        self.assertEqual(
            [chapter.url for chapter in directory.chapters],
            [
                "https://tw.hjwzw.com/Book/Read/1001,10001",
                "https://tw.hjwzw.com/Book/Read/1001,10002",
                "https://tw.hjwzw.com/Book/Read/1001,10003",
            ],
        )

    def test_chapter_parsing_and_next_link(self) -> None:
        html = render_hjwzw_chapter(BOOKS["1001"], "10001")
        page = P.parse_chapter(
            html,
            "https://tw.hjwzw.com/Book/Read/1001,10001",
            book_title="測試之書",
            fallback_title="第一章 初見",
        )
        self.assertEqual(page.title, "第一章 初見")
        self.assertEqual(
            page.next_url, "https://tw.hjwzw.com/Book/Read/1001,10002"
        )
        self.assertIn("這是一段測試正文。", page.content)
        self.assertIn("窗外下著雨，他翻開書頁。", page.content)
        self.assertNotIn("請記住本站域名", page.content)
        self.assertNotIn("測試之書 第一章 初見", page.content)
        self.assertNotIn("下一章", page.content)

    def test_last_chapter_without_next_link_still_parses(self) -> None:
        html = render_hjwzw_chapter(BOOKS["1001"], "10003")
        page = P.parse_chapter(
            html,
            "https://tw.hjwzw.com/Book/Read/1001,10003",
            book_title="測試之書",
            fallback_title="終章",
        )
        self.assertEqual(page.title, "終章")
        self.assertIsNone(page.next_url)
        self.assertIn("終章內容。", page.content)
        self.assertNotIn("你創作我來讀", page.content)
        self.assertNotIn("第十二卷十面埋伏第八章雙雄會", page.content)
        self.assertNotIn("字體：", page.content)
        self.assertNotIn("速度：", page.content)

    def test_resolve_directory_from_detail_url(self) -> None:
        requested: list[str] = []

        class FakeFetcher:
            def get(self, url: str, *, referer: str | None = None) -> FetchResult:
                requested.append(url)
                self.referer = referer
                return FetchResult(
                    url=url,
                    text=render_hjwzw_directory(BOOKS["1001"]),
                    status_code=200,
                    encoding="utf-8",
                )

        directory = P.resolve_book_directory(
            FakeFetcher(), "https://tw.hjwzw.com/Book/1001"
        )
        self.assertEqual(
            requested, ["https://tw.hjwzw.com/Book/Chapter/1001"]
        )
        self.assertEqual(directory.title, "測試之書")
        self.assertEqual(len(directory.chapters), 3)


class HjwzwServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = TemporaryDirectory()
        self.fixture = FixtureSite().start()
        settings = Settings(
            data_dir=Path(self.tempdir.name) / "data",
            web_dir=WEB_DIR,
            host="127.0.0.1",
            port=8111,
            browse_url=f"{self.fixture.base_url}/toplist/class_all.htm",
            rank_url=f"{self.fixture.base_url}/toplist/allvisit.htm",
            allowed_hosts=("127.0.0.1", "tw.hjwzw.com"),
            crawl_workers=2,
            request_delay=0.0,
            request_interval=0.0,
            connect_timeout=5.0,
            read_timeout=10.0,
            request_retries=0,
            proxy_url=None,
            translation_chunk_size=500,
            translation_delay=0.0,
        )
        self.service = LibraryService(settings)
        # 这个测试类只覆盖抓取流程，不依赖联网的自动简繁转换；
        # 关闭后不会因为外部翻译接口变慢而让等待书籍完成的用例超时。
        self.service.auto_translate_on_complete = False
        self.server = create_server(
            self.service, host="127.0.0.1", port=0, web_dir=WEB_DIR
        )
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.base_url = f"http://{host}:{port}"
        self.session = requests.Session()
        self.session.trust_env = False

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.service.shutdown(wait=True, timeout=5)
        self.fixture.stop()
        self.session.close()
        self.tempdir.cleanup()

    def get(self, path: str, **kwargs):
        return self.session.get(f"{self.base_url}{path}", timeout=10, **kwargs)

    def post(self, path: str, payload: dict):
        return self.session.post(
            f"{self.base_url}{path}", json=payload, timeout=10
        )

    def dashboard(self) -> dict:
        response = self.get("/api/dashboard")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def wait_for_book(self, title: str, timeout: float = 20.0) -> dict:
        deadline = time.time() + timeout
        last_books = []
        while time.time() < deadline:
            dashboard = self.dashboard()
            last_books = dashboard["books"]
            active = [
                task
                for task in dashboard["tasks"]
                if task["status"] in ("queued", "running")
            ]
            book = next(
                (item for item in last_books if item["title"] == title), None
            )
            if book and book["status"] in ("completed", "partial", "failed") and not active:
                return book
            time.sleep(0.1)
        self.fail(f"等待超时，最后书库状态：{last_books!r}")

    def test_sites_endpoint_lists_hjwzw(self) -> None:
        response = self.get("/api/sites")
        self.assertEqual(response.status_code, 200, response.text)
        sites = {item["id"]: item for item in response.json()["sites"]}
        self.assertEqual(sites["hjwzw"]["name"], "黄金屋中文网")
        self.assertTrue(sites["hjwzw"]["supports_search"])
        self.assertIn("b111", sites)

    def test_search_api_returns_results_with_download_urls(self) -> None:
        def fake_search_url(keyword: str) -> str:
            return f"{self.fixture.base_url}/List/{quote(keyword)}"

        with patch(
            "ebook_crawler.service.build_hjwzw_search_url",
            side_effect=fake_search_url,
        ):
            response = self.get(
                "/api/search", params={"site": "hjwzw", "q": "測試"}
            )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["type"], "search")
        self.assertEqual(
            [(book["title"], book["url"]) for book in payload["books"]],
            [("測試之書", f"{self.fixture.base_url}/Book/1001")],
        )
        self.assertIn("作者甲", payload["books"][0]["intro"])

        with patch(
            "ebook_crawler.service.build_hjwzw_search_url",
            side_effect=fake_search_url,
        ):
            empty = self.get(
                "/api/search", params={"site": "hjwzw", "q": "無此書"}
            )
        self.assertEqual(empty.status_code, 200, empty.text)
        self.assertEqual(empty.json()["books"], [])
        self.assertIn("没有找到", empty.json()["message"])

    def test_search_api_validates_site_and_keyword(self) -> None:
        self.assertEqual(
            self.get("/api/search", params={"site": "b111", "q": "測試"}).status_code,
            400,
        )
        self.assertEqual(
            self.get("/api/search", params={"site": "hjwzw", "q": " "}).status_code,
            400,
        )
        self.assertEqual(
            self.get("/api/search", params={"site": "unknown", "q": "測試"}).status_code,
            400,
        )

    def test_search_url_can_be_submitted_directly(self) -> None:
        response = self.post(
            "/api/crawl",
            {"url": f"{self.fixture.base_url}/List/{quote('測試')}"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["type"], "search")
        self.assertEqual(payload["books"][0]["title"], "測試之書")

    def test_crawl_hjwzw_book_from_detail_url(self) -> None:
        response = self.post(
            "/api/crawl", {"url": f"{self.fixture.base_url}/Book/1001"}
        )
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()["type"], "queued")

        book = self.wait_for_book("測試之書")
        self.assertEqual(book["author"], "作者甲")
        self.assertEqual(book["status"], "completed", book)
        self.assertEqual(book["total_chapters"], 3)
        self.assertEqual(book["crawled_chapters"], 3)
        self.assertEqual(
            book["directory_url"], f"{self.fixture.base_url}/Book/Chapter/1001"
        )
        self.assertIn("/Book/Chapter/1001", self.fixture.state.requests)

        download = self.get(
            f"/api/books/{book['id']}/download", params={"format": "original"}
        )
        self.assertEqual(download.status_code, 200, download.text)
        text = download.content.decode("utf-8-sig")
        self.assertTrue(text.startswith("第一章 初見"))
        self.assertNotIn("《測試之書》", text)
        self.assertNotIn("作者：作者甲", text)
        self.assertNotIn("爬取时间", text)
        self.assertIn("第一章 初見", text)
        self.assertIn("這是一段測試正文。", text)
        self.assertIn("終章內容。", text)
        self.assertNotIn("請記住本站域名", text)
        self.assertNotIn("你創作我來讀", text)
        self.assertNotIn("字體：", text)
        self.assertNotIn("下一章", text)


if __name__ == "__main__":
    unittest.main()
