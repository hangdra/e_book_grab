from __future__ import annotations

import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import requests

from ebook_crawler import parser as P
from ebook_crawler.config import Settings
from ebook_crawler.fetcher import FetchResult
from ebook_crawler.server import create_server
from ebook_crawler.service import LibraryService
from ebook_crawler.urls import (
    canonical_book_start_url,
    is_book_source_url,
    is_chapter_like_url,
    is_directory_page_url,
    kanunu_book_key,
    normalize_user_url,
    site_key,
)
from tests.fixture_site import (
    BOOKS,
    KANUNU_VOLUME_BOOK,
    FixtureSite,
    render_kanunu_chapter,
    render_kanunu_directory,
    render_kanunu_volume_directory,
)


PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = PROJECT_ROOT / "web"
BOOK = BOOKS["1001"]


class KanunuParserTests(unittest.TestCase):
    def test_url_helpers(self) -> None:
        directory = "https://www.kanunu8.com/book4/9332/index.html"
        chapter = "https://www.kanunu8.com/book4/9332/211945.html"
        dated_book = "https://www.kanunu8.com/files/yuanchuang/200806/623.html"
        dated_chapter = "https://www.kanunu8.com/files/yuanchuang/200806/623/18239.html"

        self.assertEqual(site_key(directory), "kanunu")
        self.assertEqual(site_key(chapter), "kanunu")
        self.assertEqual(kanunu_book_key(directory), "/book4/9332/")
        self.assertEqual(kanunu_book_key(chapter), "/book4/9332/")
        self.assertEqual(kanunu_book_key(dated_book), "/files/yuanchuang/200806/623.html")
        self.assertEqual(kanunu_book_key(dated_chapter), "/files/yuanchuang/200806/623.html")
        self.assertTrue(is_book_source_url(directory))
        self.assertTrue(is_book_source_url(chapter))
        self.assertTrue(is_directory_page_url(directory))
        self.assertFalse(is_directory_page_url(chapter))
        self.assertTrue(is_chapter_like_url(chapter))
        self.assertEqual(canonical_book_start_url(chapter), directory)
        self.assertEqual(
            normalize_user_url(
                "www.kanunu8.com/book4/9332/index.html", ("www.kanunu8.com",)
            ),
            directory,
        )

    def test_directory_parsing(self) -> None:
        url = "https://www.kanunu8.com/book4/1001/index.html"
        directory = P.parse_book_directory(render_kanunu_directory(BOOK), url)
        self.assertEqual(directory.title, BOOK.title)
        self.assertEqual(directory.author, BOOK.author)
        self.assertEqual(directory.published_at, "2013-01-19")
        self.assertIn("測試努努書坊目錄解析", directory.intro)
        self.assertNotIn("内容简介", directory.intro)
        self.assertEqual(
            [chapter.title for chapter in directory.chapters],
            ["第一章 初見", "第二章 遠行", "終章"],
        )
        self.assertEqual(
            [chapter.url for chapter in directory.chapters],
            [
                f"https://www.kanunu8.com/book4/1001/{chapter.id}.html"
                for chapter in BOOK.chapters
            ],
        )

    def test_legacy_table_directory_parsing(self) -> None:
        html = """<!DOCTYPE html><html><head>
<title>西游日记 - 今何在</title></head><body>
<table>
  <tr><td><h1>西游日记</h1></td></tr>
  <tr><td height="30" align="center" valign="middle">作者：今何在 发布时间：2012-07-25</td></tr>
  <tr><td class="p10-24"><strong>内容简介：</strong><br />漫漫西行路，第一段。<br />末段。</td></tr>
  <tr><td><a href="176861.html">第一天</a></td><td><a href="176902.html">第二天</a></td></tr>
</table></body></html>"""
        url = "https://www.kanunu8.com/book3/7958/index.html"
        directory = P.parse_book_directory(html, url)
        self.assertEqual(directory.title, "西游日记")
        self.assertEqual(directory.author, "今何在")
        self.assertEqual(directory.published_at, "2012-07-25")
        self.assertEqual(directory.intro, "漫漫西行路，第一段。\n末段。")
        self.assertEqual(
            [chapter.url for chapter in directory.chapters],
            [
                "https://www.kanunu8.com/book3/7958/176861.html",
                "https://www.kanunu8.com/book3/7958/176902.html",
            ],
        )

    def test_legacy_table_chapter_parsing(self) -> None:
        html = """<!DOCTYPE html><html><head>
<title> 楔 子_震旦1·仙之隐_凤歌 小说在线阅读</title></head><body>
<table><tr><td width="820" align="left" bgcolor="#FFFFFF">
<p>&nbsp;&nbsp;&nbsp;&nbsp;他发现，自己又在天上！<br />
<br />
&nbsp;&nbsp;&nbsp;&nbsp;他在飞翔！</p>
</td></tr></table>
<a href="211946.html">下一页</a></body></html>"""
        url = "https://www.kanunu8.com/book4/9332/211945.html"
        page = P.parse_chapter(
            html,
            url,
            book_title="震旦1·仙之隐",
            fallback_title="楔 子",
        )
        self.assertEqual(page.title, "楔 子")
        self.assertEqual(page.next_url, "https://www.kanunu8.com/book4/9332/211946.html")
        self.assertIn("他发现，自己又在天上！", page.content)
        self.assertIn("他在飞翔！", page.content)

    def test_multi_volume_directory_parsing(self) -> None:
        url = "https://www.kanunu8.com/book2/11009/index.html"
        directory = P.parse_book_directory(
            render_kanunu_volume_directory(KANUNU_VOLUME_BOOK), url
        )
        self.assertEqual(directory.title, KANUNU_VOLUME_BOOK.title)
        self.assertEqual(directory.author, KANUNU_VOLUME_BOOK.author)
        self.assertEqual(
            [entry.title for entry in directory.chapters if entry.kind == "volume"],
            ["第一部 血薇", "第二部 護花鈴（拜月教之戰）"],
        )
        self.assertEqual(
            [entry.title for entry in directory.chapters if entry.kind != "volume"],
            [chapter.title for chapter in KANUNU_VOLUME_BOOK.chapters],
        )
        self.assertEqual(
            [entry.index for entry in directory.chapters],
            list(range(1, len(directory.chapters) + 1)),
        )

    def test_single_volume_placeholder_is_ignored(self) -> None:
        html = """<div class="catalog"><h1>單卷書</h1>
<div class="mulu-title"><h2>正文</h2></div>
<div class="mulu-list"><a href="198281.html">第一章</a><a href="198282.html">第二章</a></div>
</div>"""
        url = "https://www.kanunu8.com/book2/12000/index.html"
        directory = P.parse_book_directory(html, url)
        self.assertEqual([entry.kind for entry in directory.chapters], ["chapter", "chapter"])
        self.assertEqual(
            [entry.title for entry in directory.chapters], ["第一章", "第二章"]
        )

    def test_volume_chapter_title_uses_clean_directory_title(self) -> None:
        html = """<!DOCTYPE html><html><head>
<title>听雪楼(全集) - 第一部 血薇 第一节 by 沧月 - 小说在线阅读 - 努努书坊</title>
</head><body>
<div id="Article">
  <h1>听雪楼(全集) 第一部 血薇 第一节<br><span><strong>作者: 沧月</strong></span></h1>
  <div class="text" align="justify">
    <p align="center"><a href="index.html">上一页</a>　<a href="./">回目录</a>　<a href="198282.html">下一页</a></p>
    <p>我的名字叫血薇。</p>
    <p align="center"><a href="index.html">上一页</a>　<a href="./">回目录</a>　<a href="198282.html">下一页</a></p>
  </div>
</div>
</body></html>"""
        page = P.parse_chapter(
            html,
            "https://www.kanunu8.com/book2/11009/198281.html",
            book_title="听雪楼(全集)",
            fallback_title="第一节",
        )
        self.assertEqual(page.title, "第一节")
        self.assertEqual(
            page.next_url,
            "https://www.kanunu8.com/book2/11009/198282.html",
        )
        self.assertIn("我的名字叫血薇。", page.content)
        self.assertNotIn("上一页", page.content)
        self.assertNotIn("下一页", page.content)
        self.assertNotIn("回目录", page.content)
        self.assertNotIn("作者", page.title)

    def test_one_character_chapter_title_is_kept(self) -> None:
        html = """<div id="Article">
<h1>听雪楼(全集) 其它及番外 病<br><span><strong>作者: 沧月</strong></span></h1>
<div class="text" align="justify"><p>青茗暗自叹了口气。</p></div>
</div>"""
        page = P.parse_chapter(
            html,
            "https://www.kanunu8.com/book2/11009/198331.html",
            book_title="听雪楼(全集)",
            fallback_title="病",
        )
        self.assertEqual(page.title, "病")
        self.assertIn("青茗暗自叹了口气。", page.content)

    def test_chapter_parsing_and_next_link(self) -> None:
        first = BOOK.chapters[0]
        url = f"https://www.kanunu8.com/book4/1001/{first.id}.html"
        page = P.parse_chapter(
            render_kanunu_chapter(BOOK, first.id),
            url,
            book_title=BOOK.title,
            fallback_title=first.title,
        )
        self.assertEqual(page.title, first.title)
        self.assertEqual(
            page.next_url,
            f"https://www.kanunu8.com/book4/1001/{BOOK.chapters[1].id}.html",
        )
        self.assertIn("這是一段測試正文。", page.content)
        self.assertNotIn("廣告", page.content)
        self.assertNotIn(BOOK.title, page.content)

    def test_last_chapter_without_next_link_still_parses(self) -> None:
        last = BOOK.chapters[-1]
        url = f"https://www.kanunu8.com/book4/1001/{last.id}.html"
        page = P.parse_chapter(
            render_kanunu_chapter(BOOK, last.id),
            url,
            book_title=BOOK.title,
            fallback_title=last.title,
        )
        self.assertEqual(page.title, last.title)
        self.assertIsNone(page.next_url)
        self.assertIn("終章內容。", page.content)

    def test_resolve_directory_from_chapter_url(self) -> None:
        requested: list[str] = []

        class FakeFetcher:
            def get(self, url: str, *, referer: str | None = None) -> FetchResult:
                requested.append(url)
                return FetchResult(
                    url=url,
                    text=render_kanunu_directory(BOOK),
                    status_code=200,
                    encoding="gbk",
                )

        directory = P.resolve_book_directory(
            FakeFetcher(),
            "https://www.kanunu8.com/book4/1001/10002.html",
        )
        self.assertEqual(
            requested,
            ["https://www.kanunu8.com/book4/1001/index.html"],
        )
        self.assertEqual(directory.title, BOOK.title)
        self.assertEqual(len(directory.chapters), 3)


class KanunuServiceTests(unittest.TestCase):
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
            allowed_hosts=("127.0.0.1", "www.kanunu8.com"),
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

    def test_sites_endpoint_lists_kanunu(self) -> None:
        response = self.get("/api/sites")
        self.assertEqual(response.status_code, 200, response.text)
        sites = {item["id"]: item for item in response.json()["sites"]}
        self.assertEqual(sites["kanunu"]["name"], "努努书坊")
        self.assertFalse(sites["kanunu"]["supports_search"])

    def test_crawl_kanunu_book_from_directory_url(self) -> None:
        response = self.post(
            "/api/crawl",
            {"url": f"{self.fixture.base_url}/book4/1001/index.html"},
        )
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()["type"], "queued")

        book = self.wait_for_book(BOOK.title)
        self.assertEqual(book["author"], BOOK.author)
        self.assertEqual(book["published_at"], "2013-01-19")
        self.assertIn("測試努努書坊目錄解析", book["intro"])
        self.assertEqual(book["status"], "completed", book)
        self.assertEqual(book["total_chapters"], 3)
        self.assertEqual(book["crawled_chapters"], 3)
        self.assertEqual(
            book["directory_url"],
            f"{self.fixture.base_url}/book4/1001/index.html",
        )
        self.assertIn("/book4/1001/index.html", self.fixture.state.requests)

        download = self.get(
            f"/api/books/{book['id']}/download", params={"format": "original"}
        )
        self.assertEqual(download.status_code, 200, download.text)
        text = download.content.decode("utf-8-sig")
        self.assertIn("第一章 初見", text)
        self.assertIn("這是一段測試正文。", text)
        self.assertIn("終章內容。", text)
        self.assertNotIn("廣告", text)

    def test_crawl_kanunu_book_from_chapter_url(self) -> None:
        response = self.post(
            "/api/crawl",
            {"url": f"{self.fixture.base_url}/book4/1002/20002.html"},
        )
        self.assertEqual(response.status_code, 202, response.text)
        book = self.wait_for_book(BOOKS["1002"].title)
        self.assertEqual(book["status"], "completed", book)
        self.assertEqual(
            book["directory_url"],
            f"{self.fixture.base_url}/book4/1002/index.html",
        )
        self.assertEqual(book["crawled_chapters"], 3)

    def test_crawl_kanunu_multi_volume_book(self) -> None:
        response = self.post(
            "/api/crawl",
            {"url": f"{self.fixture.base_url}/book2/11009/index.html"},
        )
        self.assertEqual(response.status_code, 202, response.text)
        book = self.wait_for_book(KANUNU_VOLUME_BOOK.title)
        self.assertEqual(book["status"], "completed", book)
        self.assertEqual(book["total_chapters"], 4)
        self.assertEqual(book["crawled_chapters"], 4)

        rows = self.service.db.get_all_chapters(book["id"], include_content=False)
        self.assertEqual(
            [row["title"] for row in rows if row["kind"] == "volume"],
            ["第一部 血薇", "第二部 護花鈴（拜月教之戰）"],
        )
        chapters = [row for row in rows if row["kind"] != "volume"]
        self.assertEqual(
            [row["title"] for row in chapters],
            [chapter.title for chapter in KANUNU_VOLUME_BOOK.chapters],
        )
        self.assertTrue(all(row["volume_id"] is not None for row in chapters))
        self.assertEqual(
            [row["volume_title"] for row in chapters],
            [
                "第一部 血薇",
                "第一部 血薇",
                "第二部 護花鈴（拜月教之戰）",
                "第二部 護花鈴（拜月教之戰）",
            ],
        )

        download = self.get(
            f"/api/books/{book['id']}/download", params={"format": "original"}
        )
        self.assertEqual(download.status_code, 200, download.text)
        text = download.content.decode("utf-8-sig")
        self.assertIn("第一部 血薇", text)
        self.assertIn("第二部 護花鈴（拜月教之戰）", text)
        for chapter in KANUNU_VOLUME_BOOK.chapters:
            self.assertIn(chapter.title, text)
        self.assertEqual(text.count("卷一第一章正文。"), 1)
        self.assertEqual(text.count("卷二第二章正文。"), 1)

        directory = P.parse_book_directory(
            render_kanunu_volume_directory(KANUNU_VOLUME_BOOK),
            f"{self.fixture.base_url}/book2/11009/index.html",
        )
        self.assertEqual(self.service._merge_directory_chapters(book, directory), 0)
        again = self.service.db.get_all_chapters(book["id"], include_content=False)
        self.assertEqual(
            [row["title"] for row in again if row["kind"] == "volume"],
            ["第一部 血薇", "第二部 護花鈴（拜月教之戰）"],
        )
        self.assertEqual(
            len([row for row in again if row["kind"] != "volume"]), 4
        )


if __name__ == "__main__":
    unittest.main()
