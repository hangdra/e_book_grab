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
from ebook_crawler.fetcher import Fetcher, solve_cookie_challenge
from ebook_crawler.server import create_server
from ebook_crawler.service import LibraryService
from ebook_crawler.urls import (
    build_ixdzs_search_url,
    canonical_book_start_url,
    is_book_source_url,
    is_ixdzs_search_url,
    ixdzs_book_id,
    ixdzs_chapter_url,
    normalize_user_url,
    site_key,
)
from tests.fixture_site import (
    IXDZS_BOOKS,
    FixtureSite,
    render_ixdzs_read,
    render_ixdzs_search,
    render_ixdzs_txt,
    render_ixdzs_zip,
)


PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = PROJECT_ROOT / "web"


class IxdzsParserTests(unittest.TestCase):
    def test_url_helpers(self) -> None:
        read = "https://ixdzs8.com/read/549991/"
        chapter = "https://ixdzs8.com/read/549991/p215.html"
        search = "https://ixdzs8.com/bsearch?q=%E5%87%A4%E6%AD%8C"

        self.assertEqual(site_key(read), "ixdzs")
        self.assertEqual(ixdzs_book_id(read), "549991")
        self.assertEqual(ixdzs_book_id(chapter), "549991")
        self.assertEqual(canonical_book_start_url(chapter), read)
        self.assertTrue(is_book_source_url(read))
        self.assertFalse(is_book_source_url(search))
        self.assertTrue(is_ixdzs_search_url(search))
        self.assertEqual(build_ixdzs_search_url("凤歌"), search)
        self.assertEqual(
            build_ixdzs_search_url("凤歌", 2),
            search + "&page=2",
        )
        self.assertEqual(
            normalize_user_url("ixdzs8.com/read/549991/", ("ixdzs8.com",)),
            read,
        )
        self.assertEqual(
            ixdzs_chapter_url(read, 215),
            "https://ixdzs8.com/read/549991/p215.html",
        )

    def test_search_results_are_parsed_with_metadata(self) -> None:
        html = render_ixdzs_search("測試")
        url = "https://ixdzs8.com/bsearch?q=%E6%B8%AC%E8%A9%A6"
        page = P.parse_ixdzs_search_page(html, url)
        self.assertEqual([book.title for book in page.books], ["測試之書", "測試續篇"])
        self.assertEqual(page.books[0].url, "https://ixdzs8.com/read/9001/")
        self.assertEqual(page.books[0].author, "作者甲")
        self.assertEqual(page.books[0].word_count, "12.34万字")
        self.assertEqual(page.books[0].status, "已完结")
        self.assertIn("測試", page.books[0].intro)
        self.assertEqual(page.page, 1)
        self.assertEqual(page.total_pages, 1)
        self.assertFalse(page.has_next)

    def test_search_pagination(self) -> None:
        html = render_ixdzs_search("作者", 1)
        page = P.parse_ixdzs_search_page(
            html, "https://ixdzs8.com/bsearch?q=%E4%BD%9C%E8%80%85"
        )
        self.assertEqual(page.page, 1)
        self.assertEqual(page.total_pages, 2)
        self.assertTrue(page.has_next)
        self.assertEqual(len(page.books), 2)

        html2 = render_ixdzs_search("作者", 2)
        page2 = P.parse_ixdzs_search_page(
            html2, "https://ixdzs8.com/bsearch?q=%E4%BD%9C%E8%80%85&page=2"
        )
        self.assertEqual(page2.page, 2)
        self.assertEqual(page2.total_pages, 2)
        self.assertFalse(page2.has_next)
        self.assertEqual([book.title for book in page2.books], ["無關之書"])

    def test_book_page_finds_txt_download_button(self) -> None:
        book = IXDZS_BOOKS["9001"]
        html = render_ixdzs_read(book, "http://127.0.0.1:9999/ixdzs_download/9001.zip")
        info = P.parse_ixdzs_book_page(html, "https://ixdzs8.com/read/9001/")
        self.assertEqual(info.title, "測試之書")
        self.assertEqual(info.author, "作者甲")
        self.assertEqual(info.status, "已完结")
        self.assertEqual(info.word_count, "12.34万字")
        self.assertEqual(info.download_url, "http://127.0.0.1:9999/ixdzs_download/9001.zip")

    def test_txt_is_split_by_indentation_and_stops_at_end_marker(self) -> None:
        book = IXDZS_BOOKS["9001"]
        text = render_ixdzs_txt(book, polluted_chapter=2)
        chapters = P.parse_ixdzs_txt(text)
        self.assertEqual(
            [chapter.title for chapter in chapters],
            ["第1章初見", "第2章遠行", "第3章終章"],
        )
        self.assertEqual([chapter.index for chapter in chapters], [1, 2, 3])
        self.assertIn("這是一段測試正文。", chapters[0].content)
        self.assertNotIn("\u3000", chapters[0].content)
        self.assertIn("第二章的內容。", chapters[1].content)
        self.assertIn("終章內容。", chapters[2].content)
        self.assertNotIn("已完结", chapters[2].content)
        self.assertNotIn("更多电子书", chapters[2].content)
        self.assertNotIn("内容还在处理中", chapters[1].content)

    def test_ongoing_txt_stops_at_serializing_marker(self) -> None:
        text = render_ixdzs_txt(IXDZS_BOOKS["9002"])
        chapters = P.parse_ixdzs_txt(text)
        self.assertEqual([chapter.title for chapter in chapters], ["第1章新的開始", "第2章未完"])
        self.assertNotIn("连载中", chapters[-1].content)
        self.assertNotIn("更多电子书", chapters[-1].content)

    def test_txt_without_start_marker_is_rejected(self) -> None:
        with self.assertRaises(P.ParseError):
            P.parse_ixdzs_txt("第1章 沒有標記的內容")

    def test_heading_glued_to_previous_paragraph_is_split(self) -> None:
        text = (
            "『測試/作者:作者甲』\n"
            "------章节内容开始-------\n"
            "第一章 起始\n"
            "\u3000\u3000第一段正文。\n"
            "\u3000\u3000第二段正文。第二章 后续\n"
            "\u3000\u3000第二章的正文。\n"
            "\u3000\u3000正文中提到第一回还是第一次，都不是标题。\n"
            "=已完结=\n"
            "更多电子书请访问爱下电子书\n"
        )
        chapters = P.parse_ixdzs_txt(text)
        self.assertEqual(
            [chapter.title for chapter in chapters], ["第一章 起始", "第二章 后续"]
        )
        self.assertIn("第一段正文。", chapters[0].content)
        self.assertIn("第二段正文。", chapters[0].content)
        self.assertNotIn("第二章 后续", chapters[0].content)
        self.assertIn("第二章的正文。", chapters[1].content)
        self.assertIn("第一回还是第一次", chapters[1].content)

    def test_volume_and_chapter_structure_is_parsed(self) -> None:
        text = render_ixdzs_txt(IXDZS_BOOKS["9004"])
        chapters = P.parse_ixdzs_txt(text)
        self.assertEqual(
            [(chapter.kind, chapter.title) for chapter in chapters],
            [
                ("volume", "楔子"),
                ("chapter", "楔子一"),
                ("chapter", "楔子二"),
                ("volume", "第一卷 風起"),
                ("chapter", "第一章 起始"),
                ("chapter", "第二章 發展"),
                ("volume", "第二卷 雲湧"),
                ("chapter", "第一章 再起"),
            ],
        )
        self.assertEqual([chapter.index for chapter in chapters], list(range(1, 9)))
        self.assertEqual(chapters[0].content, "")
        self.assertEqual(chapters[4].content, "第一卷第一章正文。")
        self.assertEqual(chapters[7].content, "第二卷第一章正文。")

    def test_indented_chapter_after_volume_is_parsed(self) -> None:
        text = render_ixdzs_txt(IXDZS_BOOKS["9004"], polluted_chapter=3)
        # 先按用户要求跑屏蔽词，再拆分卷 / 章。
        text = text.replace("内容还在处理中,请稍后重", "")
        chapters = P.parse_ixdzs_txt(text)
        self.assertEqual(
            [(chapter.kind, chapter.title) for chapter in chapters],
            [
                ("volume", "楔子"),
                ("chapter", "楔子一"),
                ("chapter", "楔子二"),
                ("volume", "第一卷 風起"),
                ("chapter", "第一章 起始"),
                ("chapter", "第二章 發展"),
                ("volume", "第二卷 雲湧"),
                ("chapter", "第一章 再起"),
            ],
        )
        self.assertEqual(chapters[4].content, "第一卷第一章正文。")

    def test_chapter_heading_can_be_top_level_after_volume(self) -> None:
        text = (
            "------章节内容开始-------\n"
            "第一卷 風起\n"
            "第一章 起始\n"
            "\u3000\u3000正文一。\n"
            "第二章 發展\n"
            "\u3000\u3000正文二。\n"
            "=已完结=\n"
        )
        chapters = P.parse_ixdzs_txt(text)
        self.assertEqual(
            [(chapter.kind, chapter.title) for chapter in chapters],
            [
                ("volume", "第一卷 風起"),
                ("chapter", "第一章 起始"),
                ("chapter", "第二章 發展"),
            ],
        )
        self.assertEqual(chapters[1].content, "正文一。")

    def test_volume_name_glued_to_chapter_heading_is_split(self) -> None:
        # 爱下电子书有的 TXT 会把「卷名前缀」和「章标题」写在同一行，
        # 紧跟的一行还是这一章的第一段正文（没有缩进）。不能把它当成卷
        # 标题，再把正文第一段当成下一章的标题。
        text = (
            "------章节内容开始-------\n"
            "第一千六百五十二章离山\n"
            "\u3000\u3000上一章正文。\n"
            "第九卷灵界百族第一千六百五十三章尸体与真血\n"
            "就在韩立回到云城，并大摇大摆进入了城门之时。WM网\n"
            "\n"
            "\u3000\u3000远在不知多少万里外，一名大汉正在闭目调息。\n"
            "第九卷灵界百族第一千六百五十四章法相和残刃\n"
            "“噗嗤”一声后，青色火苗一接触魔猿，竟点燃了体表的霞光。\n"
            "\n"
            "\u3000\u3000顿时干尸被一团汹汹烈火包裹进了其中。\n"
            "第一千六百五十五章璃水珠和元合五极山\n"
            "\u3000\u3000正文。\n"
            "=已完结=\n"
        )
        chapters = P.parse_ixdzs_txt(text)
        self.assertEqual(
            [(chapter.kind, chapter.title) for chapter in chapters],
            [
                ("chapter", "第一千六百五十二章离山"),
                ("volume", "第九卷灵界百族"),
                ("chapter", "第一千六百五十三章尸体与真血"),
                ("volume", "第九卷灵界百族"),
                ("chapter", "第一千六百五十四章法相和残刃"),
                ("chapter", "第一千六百五十五章璃水珠和元合五极山"),
            ],
        )
        self.assertIn("就在韩立回到云城", chapters[2].content)
        self.assertNotIn("就在韩立回到云城", chapters[2].title)
        self.assertIn("远在不知多少万里外", chapters[2].content)
        self.assertIn("顿时干尸被一团汹汹烈火", chapters[4].content)

    def test_zip_is_decoded_as_gb18030(self) -> None:
        payload = render_ixdzs_zip(IXDZS_BOOKS["9001"], polluted_chapter=2)
        text, filename = LibraryService._unpack_ixdzs_zip(payload)
        self.assertEqual(filename, "測試之書.txt")
        self.assertIn("這是一段測試正文。", text)


class IxdzsServiceTests(unittest.TestCase):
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
            allowed_hosts=("127.0.0.1", "tw.hjwzw.com", "ixdzs8.com"),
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

    def fake_search_url(self, keyword: str, page: int = 1) -> str:
        url = f"{self.fixture.base_url}/bsearch?q={quote(keyword)}"
        if page > 1:
            url += f"&page={page}"
        return url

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

    def test_sites_endpoint_lists_ixdzs(self) -> None:
        response = self.get("/api/sites")
        self.assertEqual(response.status_code, 200, response.text)
        sites = {item["id"]: item for item in response.json()["sites"]}
        self.assertEqual(sites["ixdzs"]["name"], "爱下电子书")
        self.assertTrue(sites["ixdzs"]["supports_search"])
        self.assertIn("hjwzw", sites)

    def test_search_api_returns_metadata_and_paging(self) -> None:
        with patch(
            "ebook_crawler.service.build_ixdzs_search_url",
            side_effect=self.fake_search_url,
        ):
            response = self.get(
                "/api/search", params={"site": "ixdzs", "q": "作者"}
            )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["type"], "search")
        self.assertEqual(payload["site"], "ixdzs")
        self.assertEqual(payload["page"], 1)
        self.assertEqual(payload["total_pages"], 2)
        self.assertTrue(payload["has_next"])
        self.assertEqual(
            [item["title"] for item in payload["books"]],
            ["測試之書", "測試續篇"],
        )
        first = payload["books"][0]
        self.assertEqual(first["author"], "作者甲")
        self.assertEqual(first["word_count"], "12.34万字")
        self.assertEqual(first["status"], "已完结")
        self.assertIn("測試", first["intro"])

        with patch(
            "ebook_crawler.service.build_ixdzs_search_url",
            side_effect=self.fake_search_url,
        ):
            page2 = self.get(
                "/api/search",
                params={"site": "ixdzs", "q": "作者", "page": 2},
            )
        self.assertEqual(page2.status_code, 200, page2.text)
        second = page2.json()
        self.assertEqual(second["page"], 2)
        self.assertFalse(second["has_next"])
        self.assertEqual([item["title"] for item in second["books"]], ["無關之書"])

    def test_search_api_validates_page(self) -> None:
        self.assertEqual(
            self.get(
                "/api/search", params={"site": "ixdzs", "q": "測試", "page": 0}
            ).status_code,
            400,
        )
        self.assertEqual(
            self.get(
                "/api/search", params={"site": "ixdzs", "q": "測試", "page": "x"}
            ).status_code,
            400,
        )

    def test_search_url_can_be_submitted_directly(self) -> None:
        response = self.post(
            "/api/crawl",
            {"url": f"{self.fixture.base_url}/bsearch?q={quote('作者')}&page=2"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["type"], "search")
        self.assertEqual(payload["site"], "ixdzs")
        self.assertEqual(payload["page"], 2)
        self.assertEqual(payload["books"][0]["title"], "無關之書")

    def test_crawl_ixdzs_book_downloads_txt_zip(self) -> None:
        response = self.post(
            "/api/crawl", {"url": f"{self.fixture.base_url}/read/9001/"}
        )
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()["type"], "queued")

        book = self.wait_for_book("測試之書")
        self.assertEqual(book["author"], "作者甲")
        self.assertEqual(book["status"], "completed", book)
        self.assertEqual(book["total_chapters"], 3)
        self.assertEqual(book["crawled_chapters"], 3)
        self.assertIn("/read/9001/", self.fixture.state.requests)
        self.assertIn("/down", self.fixture.state.requests)
        self.assertIn("/ixdzs_download/9001.zip", self.fixture.state.requests)

        chapters = self.get(f"/api/books/{book['id']}/chapters").json()
        items = chapters.get("chapters") or chapters.get("items") or []
        self.assertEqual(len(items), 3)
        self.assertEqual(items[1]["title"], "第2章遠行")

        detail = self.get(f"/api/books/{book['id']}/chapters/2").json()
        self.assertIn("第二章的內容。", detail["chapter"]["content"])
        self.assertNotIn("内容还在处理中", detail["chapter"]["content"])

        download = self.get(
            f"/api/books/{book['id']}/download", params={"format": "original"}
        )
        self.assertEqual(download.status_code, 200, download.text)
        text = download.content.decode("utf-8-sig")
        self.assertTrue(text.startswith("第1章初見"))
        self.assertIn("終章內容。", text)
        self.assertNotIn("=已完结=", text)
        self.assertNotIn("更多电子书", text)

    def test_ixdzs_keyword_filter_runs_before_chapter_parsing(self) -> None:
        add = self.post(
            "/api/keywords", {"keyword": "内容还在处理中,请稍后重"}
        )
        self.assertEqual(add.status_code, 200, add.text)
        setting = self.post(
            "/api/keywords/settings", {"download_enabled": True}
        )
        self.assertEqual(setting.status_code, 200, setting.text)

        response = self.post(
            "/api/crawl", {"url": f"{self.fixture.base_url}/read/9004/"}
        )
        self.assertEqual(response.status_code, 202, response.text)
        book = self.wait_for_book("卷章示例")
        self.assertEqual(book["status"], "completed", book)
        # 卷条目不算章节：3 条卷标题 + 5 个真正的章节。
        self.assertEqual(book["total_chapters"], 5)

        chapters = self.get(f"/api/books/{book['id']}/chapters").json()[
            "chapters"
        ]
        self.assertEqual(
            [chapter["kind"] for chapter in chapters],
            [
                "volume",
                "chapter",
                "chapter",
                "volume",
                "chapter",
                "chapter",
                "volume",
                "chapter",
            ],
        )
        self.assertEqual(chapters[4]["title"], "第一章 起始")
        for chapter in chapters:
            self.assertNotIn("内容还在处理中", chapter["title"])
        detail = self.get(f"/api/books/{book['id']}/chapters/5").json()
        self.assertEqual(detail["chapter"]["content"], "第一卷第一章正文。")
        self.assertNotIn("内容还在处理中", detail["chapter"]["content"])
        keyword_status = self.get("/api/keywords").json()
        # 卷条目不存正文，也不算已应用屏蔽词的章节。
        self.assertGreaterEqual(keyword_status["applied_chapters"], 5)

    def test_render_puts_volume_and_chapter_headings_top_level(self) -> None:
        parsed = P.parse_ixdzs_txt(render_ixdzs_txt(IXDZS_BOOKS["9004"]))
        chapters = [
            {
                "idx": chapter.index,
                "title": chapter.title,
                "content": chapter.content,
                "kind": chapter.kind,
            }
            for chapter in parsed
        ]
        text = self.service._render_book_text({"title": "卷章示例"}, chapters)
        lines = text.splitlines()
        first_volume = lines.index("第一卷 風起")
        self.assertEqual(lines[first_volume + 1], "第一章 起始")
        self.assertEqual(lines[first_volume + 2], "")
        self.assertEqual(lines[first_volume + 3], "    第一卷第一章正文。")
        self.assertEqual(lines[first_volume + 5], "第二章 發展")
        second_volume = lines.index("第二卷 雲湧")
        self.assertEqual(lines[second_volume + 1], "第一章 再起")
        self.assertEqual(lines[second_volume + 3], "    第二卷第一章正文。")
        # 卷标题前一行是上一章的正文（空行），卷和章本身都是顶头的。
        self.assertFalse(lines[first_volume].startswith(" "))
        self.assertFalse(lines[first_volume + 1].startswith(" "))
        self.assertTrue(lines[first_volume + 3].startswith("    "))

    def test_chapter_list_and_detail_put_volume_before_chapter(self) -> None:
        response = self.post(
            "/api/crawl", {"url": f"{self.fixture.base_url}/read/9004/"}
        )
        self.assertEqual(response.status_code, 202, response.text)
        book = self.wait_for_book("卷章示例")

        listing = self.get(f"/api/books/{book['id']}/chapters").json()
        # 卷条目保留在 chapters 里供前端分组，但不计入可阅读章节的计数。
        self.assertEqual(listing["downloaded_count"], 5)
        self.assertEqual(listing["failed_count"], 0)
        by_idx = {chapter["idx"]: chapter for chapter in listing["chapters"]}
        self.assertEqual(by_idx[2]["volume_title"], "楔子")
        self.assertEqual(by_idx[5]["volume_title"], "第一卷 風起")
        self.assertEqual(by_idx[6]["volume_title"], "第一卷 風起")
        self.assertEqual(by_idx[8]["volume_title"], "第二卷 雲湧")
        self.assertEqual(by_idx[1]["volume_title"], "")
        # 卷条目不占章节序号：真正的章节按顺序从 1 连续编号。
        self.assertIsNone(by_idx[1]["ordinal"])
        self.assertIsNone(by_idx[4]["ordinal"])
        self.assertEqual(by_idx[2]["ordinal"], 1)
        self.assertEqual(by_idx[3]["ordinal"], 2)
        self.assertEqual(by_idx[5]["ordinal"], 3)
        self.assertEqual(by_idx[6]["ordinal"], 4)
        self.assertEqual(by_idx[8]["ordinal"], 5)

        first = self.get(f"/api/books/{book['id']}/chapters/2").json()
        self.assertEqual(first["chapter"]["ordinal"], 1)
        self.assertEqual(first["chapter"]["volume_title"], "楔子")
        self.assertEqual(first["downloaded_count"], 5)
        self.assertEqual(first["downloaded_position"], 1)
        self.assertIsNone(first["prev"])
        self.assertEqual(first["next"]["idx"], 3)

        across_volume = self.get(f"/api/books/{book['id']}/chapters/5").json()
        self.assertEqual(across_volume["chapter"]["ordinal"], 3)
        self.assertEqual(across_volume["next"]["ordinal"], 4)
        self.assertEqual(across_volume["downloaded_position"], 3)
        self.assertEqual(across_volume["prev"]["idx"], 3)
        self.assertEqual(across_volume["prev"]["volume_title"], "楔子")
        self.assertEqual(across_volume["next"]["idx"], 6)
        self.assertEqual(across_volume["next"]["volume_title"], "第一卷 風起")

        last = self.get(f"/api/books/{book['id']}/chapters/8").json()
        self.assertEqual(last["downloaded_position"], 5)
        self.assertIsNone(last["next"])

    def test_old_volume_structure_is_rebuilt_on_recheck(self) -> None:
        response = self.post(
            "/api/crawl", {"url": f"{self.fixture.base_url}/read/9004/"}
        )
        self.assertEqual(response.status_code, 202, response.text)
        book = self.wait_for_book("卷章示例")
        self.assertEqual(book["total_chapters"], 5)

        resumed = self.post(f"/api/books/{book['id']}/resume", {})
        self.assertEqual(resumed.status_code, 202, resumed.text)
        rebuilt = self.wait_for_book("卷章示例")
        self.assertEqual(rebuilt["status"], "completed", rebuilt)
        self.assertEqual(rebuilt["total_chapters"], 5)

        chapters = self.get(f"/api/books/{book['id']}/chapters").json()[
            "chapters"
        ]
        self.assertEqual(
            [chapter["kind"] for chapter in chapters],
            [
                "volume",
                "chapter",
                "chapter",
                "volume",
                "chapter",
                "chapter",
                "volume",
                "chapter",
            ],
        )
        detail = self.get(f"/api/books/{book['id']}/chapters/5").json()
        self.assertEqual(detail["chapter"]["content"], "第一卷第一章正文。")

    def test_crawl_accepts_search_title_for_queued_task(self) -> None:
        response = self.post(
            "/api/crawl",
            {"url": f"{self.fixture.base_url}/read/9002/", "title": "測試續篇"},
        )
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()["task"]["title"], "測試續篇")
        public = self.service._public_task(response.json()["task"])
        self.assertEqual(public["book_title"], "測試續篇")
        book = self.wait_for_book("測試續篇")
        self.assertEqual(book["status"], "completed")

    def test_task_title_fills_book_title_before_book_exists(self) -> None:
        task = self.service.db.create_task(
            "crawl",
            source_url="https://ixdzs8.com/read/9001/",
            title="英雄志",
        )
        self.assertEqual(self.service._public_task(task)["book_title"], "英雄志")

    def test_resubmitting_ixdzs_book_checks_for_new_chapters(self) -> None:
        response = self.post(
            "/api/crawl", {"url": f"{self.fixture.base_url}/read/9001/"}
        )
        self.assertEqual(response.status_code, 202, response.text)
        self.wait_for_book("測試之書")

        again = self.post(
            "/api/crawl", {"url": f"{self.fixture.base_url}/read/9001/"}
        )
        self.assertEqual(again.status_code, 202, again.text)
        self.assertTrue(again.json().get("update_check"))
        deadline = time.time() + 20
        message = ""
        while time.time() < deadline:
            tasks = self.service.db.list_recent_tasks()
            matching = [
                task
                for task in tasks
                if task.get("kind") == "crawl" and "没有发现新章节" in task.get("message", "")
            ]
            if matching:
                message = matching[0]["message"]
                break
            time.sleep(0.1)
        self.assertIn("没有发现新章节", message)
        books = self.dashboard()["books"]
        self.assertEqual(len(books), 1)
        self.assertEqual(books[0]["crawled_chapters"], 3)


class CookieChallengeTests(unittest.TestCase):
    def test_cookie_challenge_is_solved(self) -> None:
        html = (
            '<script>var s=(1449873).toString(36)+(1195).toString(36);'
            'document.cookie="__cn_v=114.88.105.53"+"_"+s;'
            "if(document.cookie.indexOf('__cn_v=')!==-1){location.reload();}</script>"
        ).encode("utf-8")
        self.assertEqual(
            solve_cookie_challenge(html), ("__cn_v", "114.88.105.53_v2q9x7")
        )
        self.assertIsNone(solve_cookie_challenge(b"<html>normal</html>"))

    def test_ixdzs_hosts_use_http2_transport(self) -> None:
        fetcher = Fetcher(("ixdzs8.com", "down7.ixdzs8.com"), "test-agent")
        self.assertTrue(fetcher._use_http2("https://ixdzs8.com/bsearch?q=x"))
        self.assertTrue(fetcher._use_http2("https://down7.ixdzs8.com/1.zip"))
        self.assertFalse(fetcher._use_http2("https://example.com/"))

    def test_fetcher_retries_after_setting_challenge_cookie(self) -> None:
        challenge = (
            '<script>var s=(1449873).toString(36)+(1195).toString(36);'
            'document.cookie="__cn_v=114.88.105.53"+"_"+s;'
            "if(document.cookie.indexOf('__cn_v=')!==-1){location.reload();}</script>"
        ).encode("utf-8")

        class _Response:
            def __init__(self, content: bytes) -> None:
                self.status_code = 200
                self.url = "https://ixdzs8.com/read/549991/"
                self.content = content
                self.headers = {"Content-Type": "text/html; charset=utf-8"}

        class _Session:
            def __init__(self) -> None:
                self.cookies = requests.cookies.RequestsCookieJar()
                self.calls = 0

            def get(self, url, **kwargs):
                self.calls += 1
                if self.cookies.get("__cn_v") == "114.88.105.53_v2q9x7":
                    return _Response("<html><body>正常页面</body></html>".encode("utf-8"))
                return _Response(challenge)

        session = _Session()
        fetcher = Fetcher(
            ("ixdzs8.com",),
            "test-agent",
            retries=0,
            delay=0.0,
            proxy_url=None,
            http2_hosts=(),
        )
        fetcher._session = lambda: session
        result = fetcher.get("https://ixdzs8.com/read/549991/")
        self.assertIn("正常页面", result.text)
        self.assertEqual(session.calls, 2)


if __name__ == "__main__":
    unittest.main()
