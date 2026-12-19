from __future__ import annotations

import base64
import threading
import time
import unittest
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

import requests

from ebook_crawler.config import Settings
from ebook_crawler.errors import ProxyUnavailableError
from ebook_crawler.server import create_server
from ebook_crawler.service import LibraryService
from tests.fixture_site import (
    BOOKS,
    RANKINGS,
    FixtureBook,
    FixtureChapter,
    FixtureSite,
)


PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = PROJECT_ROOT / "web"

_FAKE_TRANSLATION = str.maketrans(
    "測試之書閱讀點擊長張嫻開關這說",
    "测试之书阅读点击长张娴开关这说",
)


class FakeTranslator:
    def convert(self, text: str, target: str = "简", *, progress_callback=None) -> str:
        if progress_callback is not None:
            progress_callback(len(text), len(text))
        return text.translate(_FAKE_TRANSLATION)


class SlowTranslator:
    """分多步上报进度的转换器，方便在转换中途测试暂停/停止。"""

    def __init__(self, steps: int = 30, delay: float = 0.05) -> None:
        self.steps = steps
        self.delay = delay

    def convert(self, text: str, target: str = "简", *, progress_callback=None) -> str:
        total = len(text)
        for step in range(1, self.steps + 1):
            time.sleep(self.delay)
            if progress_callback is not None:
                progress_callback(total * step // self.steps, total)
        return text.translate(_FAKE_TRANSLATION)


class ApiTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._start_environment()

    def tearDown(self) -> None:
        self._stop_environment()

    def _start_environment(
        self,
        fail_once: set[str] | None = None,
        not_ready_once: set[str] | None = None,
        request_retries: int = 0,
        *,
        request_delay: float = 0.0,
        crawl_workers: int = 2,
        translator=None,
    ) -> None:
        self.tempdir = TemporaryDirectory()
        self.fixture = FixtureSite(
            fail_once=fail_once, not_ready_once=not_ready_once
        )
        self.fixture.start()
        settings = Settings(
            data_dir=Path(self.tempdir.name) / "data",
            web_dir=WEB_DIR,
            host="127.0.0.1",
            port=8111,
            browse_url=f"{self.fixture.base_url}/toplist/class_all.htm",
            rank_url=f"{self.fixture.base_url}/toplist/allvisit.htm",
            allowed_hosts=("127.0.0.1",),
            crawl_workers=crawl_workers,
            request_delay=request_delay,
            request_interval=0.0,
            connect_timeout=5.0,
            read_timeout=10.0,
            request_retries=request_retries,
            proxy_url=None,
            translation_chunk_size=500,
            translation_delay=0.0,
        )
        self.service = LibraryService(settings, translator=translator or FakeTranslator())
        self.admin_server = create_server(
            self.service, host="127.0.0.1", port=0, web_dir=WEB_DIR
        )
        self.admin_thread = threading.Thread(
            target=self.admin_server.serve_forever, daemon=True
        )
        self.admin_thread.start()
        host, port = self.admin_server.server_address[:2]
        self.base_url = f"http://{host}:{port}"
        self.session = requests.Session()
        self.session.trust_env = False
        self.book_url = self.fixture.base_url

    def _stop_environment(self) -> None:
        admin_server = getattr(self, "admin_server", None)
        if admin_server is not None:
            admin_server.shutdown()
            admin_server.server_close()
            self.admin_thread.join(timeout=5)
            self.admin_server = None
        service = getattr(self, "service", None)
        if service is not None:
            service.shutdown(wait=True, timeout=5)
            self.service = None
        fixture = getattr(self, "fixture", None)
        if fixture is not None:
            fixture.stop()
            self.fixture = None
        session = getattr(self, "session", None)
        if session is not None:
            session.close()
            self.session = None
        tempdir = getattr(self, "tempdir", None)
        if tempdir is not None:
            tempdir.cleanup()
            self.tempdir = None

    def _restart_environment(
        self,
        fail_once: set[str] | None = None,
        not_ready_once: set[str] | None = None,
        request_retries: int = 0,
        *,
        request_delay: float = 0.0,
        crawl_workers: int = 2,
        translator=None,
    ) -> None:
        self._stop_environment()
        self._start_environment(
            fail_once=fail_once,
            not_ready_once=not_ready_once,
            request_retries=request_retries,
            request_delay=request_delay,
            crawl_workers=crawl_workers,
            translator=translator,
        )

    def append_fixture_chapter(
        self,
        book_id: str,
        chapter_id: str,
        title: str,
        paragraphs: tuple[str, ...],
    ) -> None:
        """模拟连载站新增章节，测试结束后恢复原 fixture。"""
        original = BOOKS[book_id]
        chapter = FixtureChapter(chapter_id, title, paragraphs)
        BOOKS[book_id] = FixtureBook(
            id=original.id,
            cat=original.cat,
            title=original.title,
            author=original.author,
            chapters=(*original.chapters, chapter),
        )
        self.addCleanup(BOOKS.__setitem__, book_id, original)

    def get(self, path: str, **kwargs):
        return self.session.get(f"{self.base_url}{path}", timeout=10, **kwargs)

    def post(self, path: str, payload: dict | None = None):
        return self.session.post(
            f"{self.base_url}{path}",
            json=payload if payload is not None else {},
            timeout=10,
        )

    def delete(self, path: str):
        return self.session.delete(f"{self.base_url}{path}", timeout=10)

    def dashboard(self) -> dict:
        response = self.get("/api/dashboard")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def wait_for(self, callback, timeout: float = 20.0):
        deadline = time.time() + timeout
        last_value = None
        while time.time() < deadline:
            last_value = callback()
            if last_value:
                return last_value
            time.sleep(0.1)
        self.fail(f"等待超时，最后状态：{last_value!r}")

    def wait_for_book(self, *, timeout: float = 20.0) -> dict:
        def check():
            dashboard = self.dashboard()
            books = dashboard["books"]
            if not books:
                return None
            book = books[0]
            active = [
                task
                for task in dashboard["tasks"]
                if task["status"] in ("queued", "running")
            ]
            if book["status"] in ("completed", "partial", "failed") and not active:
                return book
            return None

        return self.wait_for(check, timeout=timeout)

    def wait_for_book_title(self, title: str, *, timeout: float = 20.0) -> dict:
        def check():
            dashboard = self.dashboard()
            active = [
                task
                for task in dashboard["tasks"]
                if task["status"] in ("queued", "running")
            ]
            book = next(
                (item for item in dashboard["books"] if item["title"] == title),
                None,
            )
            if book and book["status"] in ("completed", "partial", "failed") and not active:
                return book
            return None

        return self.wait_for(check, timeout=timeout)

    def wait_for_simplified(self, book_id: str, timeout: float = 20.0) -> dict:
        def check():
            for book in self.dashboard()["books"]:
                if book["id"] == book_id and book["simplified_status"] in ("done", "failed"):
                    return book
            return None

        return self.wait_for(check, timeout=timeout)

    def keyword_status(self) -> dict:
        response = self.get("/api/keywords")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def add_keyword(self, keyword: str) -> dict:
        response = self.post("/api/keywords", {"keyword": keyword})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()


class AdminApiTests(ApiTestBase):
    def test_home_page_and_static_assets(self) -> None:
        response = self.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("电子书工作台", response.text)
        self.assertIn("开始爬取", response.text)
        self.assertIn('id="rankHeroBtn"', response.text)
        self.assertIn('id="browseHeroBtn"', response.text)
        self.assertIn('id="rankNavBtn"', response.text)
        self.assertIn("直接浏览", response.text)
        self.assertIn("粘贴作品详情页或章节目录链接", response.text)
        self.assertNotIn("data-fill-url", response.text)
        self.assertIn("分类阅读", response.text)
        self.assertNotIn("示例目录", response.text)
        self.assertIn('id="chaptersModal"', response.text)
        self.assertIn("失败章节", response.text)
        self.assertIn("上传 TXT 文件", response.text)
        self.assertIn('id="keywordTopBtn"', response.text)
        self.assertIn('id="keywordModal"', response.text)
        self.assertIn("屏蔽关键词", response.text)
        self.assertIn("下载章节时自动应用", response.text)
        self.assertIn("套用到历史书籍", response.text)
        self.assertIn('id="translationEngineSelect"', response.text)
        self.assertIn("默认翻译", response.text)
        self.assertIn('id="stopTaskModal"', response.text)
        self.assertIn('id="i-pause"', response.text)
        self.assertIn('id="i-stop"', response.text)
        self.assertIn("停止确认", response.text)
        script = self.get("/static/app.js")
        self.assertEqual(script.status_code, 200)
        self.assertIn("javascript", script.headers.get("Content-Type", ""))
        self.assertIn("/api/translation/settings", script.text)
        self.assertIn("/api/tasks/", script.text)
        self.assertIn("stopTaskModal", script.text)

    def test_poll_snapshot_remembers_book_error(self) -> None:
        """轮询快照必须带上 error，否则同一个「检查更新失败」会反复弹窗。"""
        script = self.get("/static/app.js").text
        snapshot_start = script.index("state.snapshot = new Map(")
        snapshot_end = script.index("state.noticeIds", snapshot_start)
        snapshot_source = script[snapshot_start:snapshot_end]
        self.assertIn("error: book.error", snapshot_source)

    def test_notification_center_assets(self) -> None:
        page = self.get("/").text
        self.assertIn('id="notificationTopBtn"', page)
        self.assertIn('id="notificationBadge"', page)
        self.assertIn('id="notificationModal"', page)
        self.assertIn('id="notificationList"', page)
        self.assertIn('id="notificationClearBtn"', page)
        self.assertIn('id="i-bell"', page)
        script = self.get("/static/app.js").text
        self.assertIn("NOTIFICATION_STORAGE_KEY", script)
        self.assertIn("data-notification-delete", script)
        self.assertIn(
            'els.notificationTopBtn.addEventListener("click", openNotificationModal)',
            script,
        )
        toast_start = script.index("function showToast(")
        toast_source = script[toast_start:script.index("function showModalError", toast_start)]
        self.assertIn("addNotification(message, { type, title })", toast_source)
        notify_start = script.index("function notifyUpdates(")
        notify_source = script[notify_start:script.index("function schedulePoll", notify_start)]
        self.assertIn("addNotification(toast.message", notify_source)
        self.assertLess(
            notify_source.index("addNotification(toast.message"),
            notify_source.index("const visible = toasts.slice(0, 3)"),
        )
        style = self.get("/static/style.css").text
        self.assertIn(".notification-item", style)
        self.assertIn(".notification-badge", style)

    def test_translation_provider_settings_api(self) -> None:
        initial = self.get("/api/translation/settings")
        self.assertEqual(initial.status_code, 200, initial.text)
        initial_data = initial.json()
        self.assertEqual(initial_data["default_provider"], "baidu")
        self.assertEqual(
            [item["id"] for item in initial_data["providers"]],
            ["baidu", "bmcx", "local"],
        )
        dashboard = self.get("/api/dashboard").json()
        self.assertEqual(
            dashboard["translation"]["default_provider"], "baidu"
        )

        switched = self.post(
            "/api/translation/settings", {"default_provider": "bmcx"}
        )
        self.assertEqual(switched.status_code, 200, switched.text)
        self.assertEqual(switched.json()["default_provider"], "bmcx")
        self.assertEqual(
            self.service.db.get_app_setting("translation_provider"), "bmcx"
        )

        invalid = self.post(
            "/api/translation/settings", {"default_provider": "unknown"}
        )
        self.assertEqual(invalid.status_code, 400)
        missing = self.post("/api/translation/settings", {})
        self.assertEqual(missing.status_code, 400)

        restarted = LibraryService(
            self.service.settings,
            translator=FakeTranslator(),
            start_workers=False,
        )
        try:
            self.assertEqual(
                restarted.translation_settings()["default_provider"], "bmcx"
            )
        finally:
            restarted.shutdown(wait=False)

        builtin = LibraryService(self.service.settings, start_workers=False)
        try:
            self.assertEqual(builtin.translator.primary, "bmcx")
            self.assertIn("local", builtin.translator.providers)
            builtin.set_translation_provider("baidu")
            self.assertEqual(builtin.translator.primary, "baidu")
        finally:
            builtin.shutdown(wait=False)

    def test_keyword_management_api(self) -> None:
        initial = self.get("/api/keywords")
        self.assertEqual(initial.status_code, 200, initial.text)
        initial_data = initial.json()
        self.assertEqual(initial_data["keywords"], [])
        self.assertFalse(initial_data["download_enabled"])
        self.assertEqual(initial_data["applied_books"], 0)
        self.assertEqual(initial_data["applied_chapters"], 0)

        no_keywords = self.post("/api/keywords/apply")
        self.assertEqual(no_keywords.status_code, 400)
        self.assertIn("请先添加", no_keywords.json()["error"])

        blank = self.post("/api/keywords", {"keyword": "   "})
        self.assertEqual(blank.status_code, 400)
        too_long = self.post("/api/keywords", {"keyword": "字" * 201})
        self.assertEqual(too_long.status_code, 400)
        invalid_type = self.post("/api/keywords", {"keyword": 123})
        self.assertEqual(invalid_type.status_code, 400)

        added = self.add_keyword(" 正文 ")
        self.assertEqual(added["added"]["keyword"], "正文")
        self.assertEqual([item["keyword"] for item in added["keywords"]], ["正文"])
        duplicate = self.post("/api/keywords", {"keyword": "正文"})
        self.assertEqual(duplicate.status_code, 409)

        second = self.add_keyword("夜色")
        self.assertEqual(
            [item["keyword"] for item in second["keywords"]],
            ["正文", "夜色"],
        )
        enabled = self.post(
            "/api/keywords/settings", {"download_enabled": True}
        )
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.assertTrue(enabled.json()["download_enabled"])
        invalid_toggle = self.post(
            "/api/keywords/settings", {"download_enabled": "yes"}
        )
        self.assertEqual(invalid_toggle.status_code, 400)

        first_id = second["keywords"][0]["id"]
        deleted = self.delete(f"/api/keywords/{first_id}")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(
            [item["keyword"] for item in deleted.json()["keywords"]],
            ["夜色"],
        )
        missing = self.delete(f"/api/keywords/{first_id}")
        self.assertEqual(missing.status_code, 404)

    def test_keyword_download_filter_and_ongoing_updates(self) -> None:
        self.add_keyword("正文")
        enabled = self.post(
            "/api/keywords/settings", {"download_enabled": True}
        )
        self.assertEqual(enabled.status_code, 200, enabled.text)

        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "completed")
        status = self.keyword_status()
        self.assertTrue(status["download_enabled"])
        self.assertEqual(status["applied_books"], 1)
        self.assertEqual(status["applied_chapters"], 3)
        self.assertEqual(
            self.service.db.get_applied_keyword_chapter_indexes(book["id"]),
            {1, 2, 3},
        )

        download = self.get(
            f"/api/books/{book['id']}/download?format=original"
        )
        self.assertEqual(download.status_code, 200, download.text)
        text = download.content.decode("utf-8-sig")
        self.assertIn("這是一段測試。", text)
        self.assertNotIn("這是一段測試正文。", text)
        self.assertIn("第一章 初見", text)

        disabled = self.post(
            "/api/keywords/settings", {"download_enabled": False}
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertFalse(disabled.json()["download_enabled"])
        self.append_fixture_chapter(
            "1001",
            "10004",
            "第四章 續章",
            ("第四章的正文內容。", "續更內容。"),
        )
        resume = self.post(f"/api/books/{book['id']}/resume")
        self.assertEqual(resume.status_code, 202, resume.text)
        updated = self.wait_for_book()
        self.assertEqual(updated["status"], "completed")
        self.assertEqual(updated["total_chapters"], 4)
        self.assertEqual(updated["crawled_chapters"], 4)

        download = self.get(
            f"/api/books/{book['id']}/download?format=original"
        )
        self.assertEqual(download.status_code, 200, download.text)
        text = download.content.decode("utf-8-sig")
        self.assertIn("第四章的內容。", text)
        self.assertNotIn("第四章的正文內容。", text)
        status = self.keyword_status()
        self.assertEqual(status["applied_books"], 1)
        self.assertEqual(status["applied_chapters"], 4)

    def test_keyword_history_apply_records_and_skips_applied_chapters(self) -> None:
        self.add_keyword("正文")
        self.add_keyword("夜色")
        status = self.keyword_status()
        self.assertFalse(status["download_enabled"])

        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        first_book = self.wait_for_book()
        self.assertEqual(first_book["status"], "completed")

        conversion = self.post(f"/api/books/{first_book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        simplified = self.wait_for_simplified(first_book["id"])
        self.assertEqual(simplified["simplified_status"], "done")

        before = self.get(
            f"/api/books/{first_book['id']}/download?format=original"
        )
        before_text = before.content.decode("utf-8-sig")
        self.assertIn("這是一段測試正文。", before_text)
        self.assertEqual(self.keyword_status()["applied_books"], 0)

        applied = self.post("/api/keywords/apply")
        self.assertEqual(applied.status_code, 200, applied.text)
        data = applied.json()
        self.assertEqual(data["processed_books"], 1)
        self.assertEqual(data["processed_chapters"], 3)
        self.assertEqual(data["changed_books"], 1)
        self.assertEqual(data["changed_chapters"], 1)
        self.assertEqual(data["applied_books"], 1)
        self.assertEqual(data["applied_chapters"], 3)
        self.assertEqual(data["simplified_invalidated"], 1)
        self.assertEqual(data["text_errors"], 0)

        current = next(
            item
            for item in self.dashboard()["books"]
            if item["id"] == first_book["id"]
        )
        self.assertEqual(current["simplified_status"], "none")
        self.assertFalse(current["has_simplified"])
        after = self.get(
            f"/api/books/{first_book['id']}/download?format=original"
        )
        after_text = after.content.decode("utf-8-sig")
        self.assertIn("這是一段測試。", after_text)
        self.assertNotIn("這是一段測試正文。", after_text)
        self.assertIn("第一章 初見", after_text)

        again = self.post("/api/keywords/apply")
        self.assertEqual(again.status_code, 200, again.text)
        again_data = again.json()
        self.assertEqual(again_data["processed_books"], 0)
        self.assertEqual(again_data["processed_chapters"], 0)
        self.assertEqual(again_data["changed_chapters"], 0)
        self.assertEqual(again_data["applied_books"], 1)
        self.assertEqual(again_data["applied_chapters"], 3)

        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1002.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        second_book = self.wait_for_book_title("雨夜手記")
        self.assertEqual(second_book["status"], "completed")
        second_before = self.get(
            f"/api/books/{second_book['id']}/download?format=original"
        )
        self.assertIn(
            "夜色沉沉，雨聲敲打著屋簷。",
            second_before.content.decode("utf-8-sig"),
        )
        self.assertEqual(self.keyword_status()["applied_books"], 1)

        applied_second = self.post("/api/keywords/apply")
        self.assertEqual(applied_second.status_code, 200, applied_second.text)
        second_data = applied_second.json()
        self.assertEqual(second_data["processed_books"], 1)
        self.assertEqual(second_data["processed_chapters"], 3)
        self.assertEqual(second_data["changed_chapters"], 1)
        self.assertEqual(second_data["applied_books"], 2)
        self.assertEqual(second_data["applied_chapters"], 6)
        second_after = self.get(
            f"/api/books/{second_book['id']}/download?format=original"
        )
        second_text = second_after.content.decode("utf-8-sig")
        self.assertIn("沉沉，雨聲敲打著屋簷。", second_text)
        self.assertNotIn("夜色沉沉，雨聲敲打著屋簷。", second_text)

        self.append_fixture_chapter(
            "1002",
            "20004",
            "第四章 續雨",
            ("新的夜色與正文內容。",),
        )
        resume = self.post(f"/api/books/{second_book['id']}/resume")
        self.assertEqual(resume.status_code, 202, resume.text)
        updated_second = self.wait_for_book_title("雨夜手記")
        self.assertEqual(updated_second["status"], "completed")
        self.assertEqual(updated_second["total_chapters"], 4)
        updated_download = self.get(
            f"/api/books/{second_book['id']}/download?format=original"
        )
        updated_text = updated_download.content.decode("utf-8-sig")
        self.assertIn("新的與內容。", updated_text)
        self.assertNotIn("新的夜色與正文內容。", updated_text)
        final_status = self.keyword_status()
        self.assertEqual(final_status["applied_books"], 2)
        self.assertEqual(final_status["applied_chapters"], 7)

    def test_keyword_filter_applies_to_manual_chapter_replacement(self) -> None:
        self.add_keyword("替換")
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "completed")
        self.assertEqual(self.keyword_status()["applied_chapters"], 0)

        replacement = self.post(
            f"/api/books/{book['id']}/chapters/2/replace",
            {"content": "手動替換章節。替換完成。"},
        )
        self.assertEqual(replacement.status_code, 200, replacement.text)
        replacement_data = replacement.json()
        self.assertTrue(replacement_data["keyword_filtered"])
        self.assertEqual(replacement_data["keyword_replacements"], 2)
        self.assertEqual(replacement_data["chapter"]["title"], "第二章 遠行")
        self.assertEqual(self.keyword_status()["applied_books"], 1)
        self.assertEqual(self.keyword_status()["applied_chapters"], 1)

        download = self.get(
            f"/api/books/{book['id']}/download?format=original"
        )
        text = download.content.decode("utf-8-sig")
        self.assertIn("手動章節。完成。", text)
        self.assertNotIn("手動替換章節。替換完成。", text)
        self.assertEqual(
            self.service.db.get_applied_keyword_chapter_indexes(book["id"]),
            {2},
        )

        self.append_fixture_chapter(
            "1001",
            "10004",
            "第四章 續章",
            ("第四章的替換內容。",),
        )
        resume = self.post(f"/api/books/{book['id']}/resume")
        self.assertEqual(resume.status_code, 202, resume.text)
        updated = self.wait_for_book()
        self.assertEqual(updated["status"], "completed")

        download = self.get(
            f"/api/books/{book['id']}/download?format=original"
        )
        text = download.content.decode("utf-8-sig")
        self.assertIn("第四章的內容。", text)
        self.assertNotIn("第四章的替換內容。", text)
        self.assertEqual(self.keyword_status()["applied_books"], 1)
        self.assertEqual(self.keyword_status()["applied_chapters"], 2)
        self.assertEqual(
            self.service.db.get_applied_keyword_chapter_indexes(book["id"]),
            {2, 4},
        )

    def test_crawl_detail_page_and_convert_to_simplified(self) -> None:
        response = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()["type"], "queued")

        book = self.wait_for_book()
        self.assertEqual(book["title"], "測試之書")
        self.assertEqual(book["author"], "作者甲")
        self.assertEqual(book["status"], "completed")
        self.assertEqual(book["total_chapters"], 3)
        self.assertEqual(book["crawled_chapters"], 3)

        download = self.get(f"/api/books/{book['id']}/download?format=original")
        self.assertEqual(download.status_code, 200)
        text = download.content.decode("utf-8-sig")
        self.assertTrue(text.startswith("《測試之書》"))
        self.assertIn("作者：作者甲", text)
        self.assertIn("第一章 初見", text)
        self.assertIn("第二章 遠行", text)
        self.assertIn("終章", text)
        self.assertNotIn("part1", text)
        self.assertNotIn("下一頁", text)
        positions = [
            text.index("這是一段測試正文。"),
            text.index("第二章的內容。"),
            text.index("終章內容。"),
        ]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("attachment", download.headers.get("Content-Disposition", ""))
        self.assertIn("filename", download.headers.get("Content-Disposition", ""))

        simplified_missing = self.get(
            f"/api/books/{book['id']}/download?format=simplified"
        )
        self.assertEqual(simplified_missing.status_code, 409)

        conversion = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        simplified = self.wait_for_simplified(book["id"])
        self.assertEqual(simplified["simplified_status"], "done")
        self.assertTrue(simplified["has_simplified"])

        download = self.get(f"/api/books/{book['id']}/download?format=simplified")
        self.assertEqual(download.status_code, 200)
        simplified_text = download.content.decode("utf-8-sig")
        self.assertTrue(simplified_text.startswith("《测试之书》"))
        self.assertIn("作者：作者甲", simplified_text)

        record = self.service.db.get_book(book["id"])
        original_path = self.service._abs_path(record["original_file"])
        simplified_path = self.service._abs_path(record["simplified_file"])
        self.assertTrue(original_path.is_file())
        self.assertTrue(simplified_path.is_file())

        deleted = self.delete(f"/api/books/{book['id']}")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertFalse(original_path.exists())
        self.assertFalse(simplified_path.exists())
        self.assertEqual(self.dashboard()["books"], [])

    def test_rank_page_returns_selection_and_can_queue_selected_books(self) -> None:
        ranking = self.post(
            "/api/crawl", {"url": f"{self.book_url}/toplist/allvisit.htm"}
        )
        self.assertEqual(ranking.status_code, 200, ranking.text)
        data = ranking.json()
        self.assertEqual(data["type"], "selection")
        self.assertEqual(
            [book["title"] for book in data["books"]], ["測試之書", "雨夜手記"]
        )

        selected_url = next(
            book["url"] for book in data["books"] if book["title"] == "雨夜手記"
        )
        queued = self.post("/api/crawl", {"urls": [selected_url]})
        self.assertEqual(queued.status_code, 202, queued.text)
        self.assertEqual(len(queued.json()["tasks"]), 1)
        book = self.wait_for_book()
        self.assertEqual(book["title"], "雨夜手記")
        self.assertEqual(book["status"], "completed")
        self.assertEqual(book["crawled_chapters"], 3)

        duplicate = self.post("/api/crawl", {"url": selected_url})
        self.assertEqual(duplicate.status_code, 202, duplicate.text)
        duplicate_data = duplicate.json()
        self.assertEqual(duplicate_data["type"], "queued")
        self.assertTrue(duplicate_data["resumed"])
        self.assertTrue(duplicate_data["update_check"])
        self.wait_for_book()
        self.assertEqual(len(self.dashboard()["books"]), 1)

    def test_browse_categories_and_paginated_books(self) -> None:
        categories_response = self.get("/api/browse/categories")
        self.assertEqual(categories_response.status_code, 200, categories_response.text)
        categories = categories_response.json()["categories"]
        self.assertEqual(
            [category["name"] for category in categories],
            [
                "全部文章",
                "玄幻小說",
                "武俠小說",
                "都市小說",
                "言情小說",
                "歷史小說",
                "軍事小說",
                "網游小說",
                "競技小說",
                "科幻小說",
                "靈異小說",
                "同人小說",
                "港台小言",
                "穿越小說",
                "青春校園",
                "其他類型",
            ],
        )

        first = self.get("/api/browse?category=all&page=1")
        self.assertEqual(first.status_code, 200, first.text)
        first_data = first.json()
        self.assertEqual(first_data["category"]["id"], "all")
        self.assertEqual(first_data["page"], 1)
        self.assertEqual(first_data["total_pages"], 2)
        self.assertEqual(len(first_data["books"]), 1)
        book = first_data["books"][0]
        self.assertEqual(book["title"], "測試之書")
        self.assertEqual(book["url"], f"{self.fixture.base_url}/book/1001.html")
        self.assertEqual(book["latest_chapter"], "終章")
        self.assertEqual(book["author"], "作者甲")
        self.assertEqual(book["word_count"], "12K")
        self.assertEqual(book["updated"], "26-01-01")
        self.assertEqual(book["status"], "已完結")

        second = self.get("/api/browse?category=all&page=2")
        self.assertEqual(second.status_code, 200, second.text)
        second_data = second.json()
        self.assertEqual(second_data["page"], 2)
        self.assertEqual(second_data["books"][0]["title"], "雨夜手記")

        beyond = self.get("/api/browse?category=all&page=3")
        self.assertEqual(beyond.status_code, 404)
        self.assertIn("没有这一页", beyond.json()["error"])

        missing_category = self.get("/api/browse?category=xyz&page=1")
        self.assertEqual(missing_category.status_code, 404)
        self.assertIn("分类不存在", missing_category.json()["error"])

        invalid_page = self.get("/api/browse?category=all&page=abc")
        self.assertEqual(invalid_page.status_code, 400)

    def test_ranking_types_and_paginated_books(self) -> None:
        types_response = self.get("/api/rankings/types")
        self.assertEqual(types_response.status_code, 200, types_response.text)
        rankings = types_response.json()["rankings"]
        self.assertEqual(
            [ranking["name"] for ranking in rankings],
            list(RANKINGS.values()),
        )
        self.assertEqual(
            [ranking["id"] for ranking in rankings],
            list(RANKINGS.keys()),
        )

        first = self.get("/api/rankings?type=allvisit&page=1")
        self.assertEqual(first.status_code, 200, first.text)
        first_data = first.json()
        self.assertEqual(first_data["ranking"]["id"], "allvisit")
        self.assertEqual(first_data["ranking"]["name"], "總排行榜")
        self.assertEqual(first_data["page"], 1)
        self.assertEqual(first_data["total_pages"], 2)
        self.assertEqual(
            [book["title"] for book in first_data["books"]],
            ["測試之書", "雨夜手記"],
        )
        self.assertEqual(
            first_data["books"][0]["url"],
            f"{self.fixture.base_url}/book/1001.html",
        )

        second = self.get("/api/rankings?type=allvisit&page=2")
        self.assertEqual(second.status_code, 200, second.text)
        second_data = second.json()
        self.assertEqual(second_data["page"], 2)
        self.assertEqual([book["title"] for book in second_data["books"]], ["雨夜手記"])

        missing_rank = self.get("/api/rankings?type=xyz&page=1")
        self.assertEqual(missing_rank.status_code, 404)
        self.assertIn("排行榜不存在", missing_rank.json()["error"])
        beyond = self.get("/api/rankings?type=allvisit&page=3")
        self.assertEqual(beyond.status_code, 404)
        invalid_page = self.get("/api/rankings?type=allvisit&page=abc")
        self.assertEqual(invalid_page.status_code, 400)

    def test_class_page_start_opens_browse_payload(self) -> None:
        response = self.post(
            "/api/crawl", {"url": f"{self.book_url}/toplist/class_all.htm"}
        )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["type"], "browse")
        self.assertEqual(data["category"]["id"], "all")
        self.assertEqual(data["category"]["name"], "全部文章")
        self.assertEqual(data["page"], 1)
        self.assertEqual(data["total_pages"], 2)
        self.assertEqual(len(data["categories"]), 16)
        self.assertEqual(data["books"][0]["title"], "測試之書")
        self.assertEqual(data["books"][0]["author"], "作者甲")
        self.assertEqual(self.dashboard()["books"], [])

    def test_partial_crawl_can_resume_and_complete(self) -> None:
        self._restart_environment(fail_once={"20002"})
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1002.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "partial")
        self.assertEqual(book["crawled_chapters"], 2)
        self.assertEqual(book["total_chapters"], 3)
        self.assertIn("1 章", book["error"])

        partial_download = self.get(f"/api/books/{book['id']}/download?format=original")
        self.assertEqual(partial_download.status_code, 200)
        partial_text = partial_download.content.decode("utf-8-sig")
        self.assertIn("第一章 雨夜", partial_text)
        self.assertIn("第三章 天明", partial_text)
        self.assertNotIn("第二章 燈火", partial_text)

        resume = self.post(f"/api/books/{book['id']}/resume")
        self.assertEqual(resume.status_code, 202, resume.text)
        completed = self.wait_for_book()
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["crawled_chapters"], 3)
        self.assertIsNone(completed["error"])

        final_download = self.get(f"/api/books/{book['id']}/download?format=original")
        final_text = final_download.content.decode("utf-8-sig")
        self.assertIn("第二章 燈火", final_text)
        self.assertIn("3/3", final_text)

    def test_replace_failed_chapter_with_pasted_text_completes_book(self) -> None:
        self._restart_environment(fail_once={"20002"})
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1002.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "partial")
        self.assertEqual(book["crawled_chapters"], 2)
        self.assertEqual(book["total_chapters"], 3)

        listing = self.get(f"/api/books/{book['id']}/chapters")
        self.assertEqual(listing.status_code, 200, listing.text)
        listing_data = listing.json()
        self.assertEqual(listing_data["failed_count"], 1)
        self.assertEqual(listing_data["downloaded_count"], 2)
        self.assertEqual(len(listing_data["chapters"]), 3)
        failed_chapter = next(
            chapter for chapter in listing_data["chapters"] if chapter["idx"] == 2
        )
        self.assertFalse(failed_chapter["crawled"])

        manual_text = "手動補救的第二章正文。\n\n這是第二段。"
        replacement = self.post(
            f"/api/books/{book['id']}/chapters/2/replace",
            {"content": manual_text},
        )
        self.assertEqual(replacement.status_code, 200, replacement.text)
        replacement_data = replacement.json()
        self.assertTrue(replacement_data["ok"])
        self.assertEqual(replacement_data["failed_count"], 0)
        self.assertEqual(replacement_data["downloaded_count"], 3)
        self.assertEqual(replacement_data["book"]["status"], "completed")
        self.assertIsNone(replacement_data["book"]["error"])
        self.assertEqual(replacement_data["chapter"]["title"], "第二章 燈火")
        self.assertTrue(replacement_data["chapter"]["crawled"])

        completed = self.wait_for_book()
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["crawled_chapters"], 3)
        self.assertIsNone(completed["error"])

        download = self.get(f"/api/books/{book['id']}/download?format=original")
        self.assertEqual(download.status_code, 200, download.text)
        text = download.content.decode("utf-8-sig")
        self.assertIn(manual_text, text)
        self.assertIn("3/3", text)

        after = self.get(f"/api/books/{book['id']}/chapters")
        self.assertEqual(after.status_code, 200, after.text)
        after_data = after.json()
        self.assertEqual(after_data["failed_count"], 0)
        self.assertEqual(after_data["downloaded_count"], 3)

        missing = self.post(
            f"/api/books/{book['id']}/chapters/99/replace",
            {"content": "不存在"},
        )
        self.assertEqual(missing.status_code, 404)
        empty = self.post(
            f"/api/books/{book['id']}/chapters/2/replace",
            {"content": "   \n"},
        )
        self.assertEqual(empty.status_code, 400)
        self.assertIn("不能为空", empty.json()["error"])

    def test_replace_downloaded_chapter_from_big5_file_invalidates_simplified(self) -> None:
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "completed")

        conversion = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        simplified = self.wait_for_simplified(book["id"])
        self.assertEqual(simplified["simplified_status"], "done")

        manual_text = "這是上傳的繁體章節正文。\n\n第二段：替換測試。"
        raw = manual_text.encode("big5")
        replacement = self.post(
            f"/api/books/{book['id']}/chapters/1/replace",
            {"file_base64": base64.b64encode(raw).decode("ascii")},
        )
        self.assertEqual(replacement.status_code, 200, replacement.text)
        data = replacement.json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["simplified_invalidated"])
        self.assertEqual(data["chapter"]["title"], "第一章 初見")
        self.assertEqual(data["book"]["status"], "completed")
        self.assertEqual(data["book"]["simplified_status"], "none")
        self.assertFalse(data["book"]["has_simplified"])

        download = self.get(f"/api/books/{book['id']}/download?format=original")
        self.assertEqual(download.status_code, 200, download.text)
        text = download.content.decode("utf-8-sig")
        self.assertIn(manual_text, text)

        simplified_download = self.get(
            f"/api/books/{book['id']}/download?format=simplified"
        )
        self.assertEqual(simplified_download.status_code, 409)
        invalid_upload = self.post(
            f"/api/books/{book['id']}/chapters/1/replace",
            {"file_base64": "!!!not-base64!!!"},
        )
        self.assertEqual(invalid_upload.status_code, 400)
        self.assertIn("上传文件", invalid_upload.json()["error"])
        dashboard = self.dashboard()
        current = next(item for item in dashboard["books"] if item["id"] == book["id"])
        self.assertEqual(current["simplified_status"], "none")
        self.assertEqual(current["status"], "completed")

    def test_not_ready_chapter_is_retried_before_parsing(self) -> None:
        self._restart_environment(not_ready_once={"10002"}, request_retries=1)
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "completed")
        self.assertEqual(book["crawled_chapters"], 3)
        self.assertEqual(book["total_chapters"], 3)
        chapter_requests = [
            path
            for path in self.fixture.state.requests
            if path == "/novel/1/1001/10002.html"
        ]
        self.assertEqual(len(chapter_requests), 2)

        download = self.get(f"/api/books/{book['id']}/download?format=original")
        text = download.content.decode("utf-8-sig")
        self.assertIn("第二章 遠行", text)
        self.assertIn("3/3", text)

    def test_resume_completed_book_appends_only_new_chapters(self) -> None:
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "completed")

        manual_text = "手動替換的第一章，更新時必須保留。"
        replaced = self.post(
            f"/api/books/{book['id']}/chapters/1/replace",
            {"content": manual_text},
        )
        self.assertEqual(replaced.status_code, 200, replaced.text)

        self.append_fixture_chapter(
            "1001",
            "10004",
            "第四章 續章",
            ("這是新追加的第四章。", "續更內容。"),
        )
        before = Counter(self.fixture.state.requests)
        resume = self.post(f"/api/books/{book['id']}/resume")
        self.assertEqual(resume.status_code, 202, resume.text)
        self.assertTrue(resume.json()["update_check"])

        updated = self.wait_for_book()
        self.assertEqual(updated["status"], "completed")
        self.assertEqual(updated["total_chapters"], 4)
        self.assertEqual(updated["crawled_chapters"], 4)
        self.assertIsNone(updated["error"])
        self.assertEqual(len(self.dashboard()["books"]), 1)

        delta = Counter(self.fixture.state.requests) - before
        for chapter_id in ("10001", "10002", "10003"):
            self.assertEqual(
                delta[f"/novel/1/1001/{chapter_id}.html"],
                0,
                "已有章节不应该被重新抓取",
            )
        self.assertEqual(delta["/novel/1/1001/10004.html"], 1)

        download = self.get(f"/api/books/{book['id']}/download?format=original")
        self.assertEqual(download.status_code, 200, download.text)
        text = download.content.decode("utf-8-sig")
        self.assertIn(manual_text, text)
        self.assertIn("第四章 續章", text)
        self.assertIn("這是新追加的第四章。", text)
        self.assertIn("4/4", text)

    def test_resubmit_completed_url_continues_without_recreating_book(self) -> None:
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "completed")

        self.append_fixture_chapter(
            "1001",
            "10004",
            "第四章 續章",
            ("再次提交作品連結時追加的新章節。",),
        )
        before = Counter(self.fixture.state.requests)
        again = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(again.status_code, 202, again.text)
        data = again.json()
        self.assertEqual(data["type"], "queued")
        self.assertTrue(data["resumed"])
        self.assertTrue(data["update_check"])

        updated = self.wait_for_book()
        self.assertEqual(updated["status"], "completed")
        self.assertEqual(updated["total_chapters"], 4)
        self.assertEqual(updated["crawled_chapters"], 4)
        self.assertEqual(len(self.dashboard()["books"]), 1)

        delta = Counter(self.fixture.state.requests) - before
        for chapter_id in ("10001", "10002", "10003"):
            self.assertEqual(delta[f"/novel/1/1001/{chapter_id}.html"], 0)
        self.assertEqual(delta["/novel/1/1001/10004.html"], 1)

        download = self.get(f"/api/books/{book['id']}/download?format=original")
        text = download.content.decode("utf-8-sig")
        self.assertIn("再次提交作品連結時追加的新章節。", text)
        self.assertIn("4/4", text)

    def test_update_check_without_new_chapters_keeps_simplified_version(self) -> None:
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "completed")

        conversion = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        simplified = self.wait_for_simplified(book["id"])
        self.assertEqual(simplified["simplified_status"], "done")
        self.wait_for_book()

        before = Counter(self.fixture.state.requests)
        resume = self.post(f"/api/books/{book['id']}/resume")
        self.assertEqual(resume.status_code, 202, resume.text)
        self.assertTrue(resume.json()["update_check"])

        finished = self.wait_for_book()
        self.assertEqual(finished["status"], "completed")
        self.assertEqual(finished["total_chapters"], 3)
        self.assertEqual(finished["crawled_chapters"], 3)
        self.assertEqual(finished["simplified_status"], "done")
        self.assertTrue(finished["has_simplified"])
        self.assertIsNone(finished["error"])

        delta = Counter(self.fixture.state.requests) - before
        for chapter_id in ("10001", "10002", "10003"):
            self.assertEqual(delta[f"/novel/1/1001/{chapter_id}.html"], 0)
        simplified_download = self.get(
            f"/api/books/{book['id']}/download?format=simplified"
        )
        self.assertEqual(simplified_download.status_code, 200)

    def test_validation_errors(self) -> None:
        response = self.post("/api/crawl", {"url": ""})
        self.assertEqual(response.status_code, 400)
        response = self.post("/api/crawl", {"url": "http://example.com/book/1.html"})
        self.assertEqual(response.status_code, 400)
        response = self.post("/api/crawl", {"url": f"{self.book_url}/toplist/empty.htm"})
        self.assertEqual(response.status_code, 422)
        response = self.post("/api/crawl", {"url": f"{self.book_url}/missing.html"})
        self.assertEqual(response.status_code, 502)
        response = self.session.post(
            f"{self.base_url}/api/crawl",
            data="not-json",
            headers={"Content-Type": "application/json"},
            timeout=10,
        )
        self.assertEqual(response.status_code, 400)
        response = self.post("/api/books/deadbeef/simplify")
        self.assertEqual(response.status_code, 404)

    def test_failed_directory_resolution_is_visible_as_a_task_notice(self) -> None:
        # 详情页存在，但“点击阅读”目标缺失时，任务应失败并给出提示。
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/9999.html"})
        self.assertEqual(queued.status_code, 202, queued.text)

        def check():
            tasks = self.dashboard()["tasks"]
            failed = [task for task in tasks if task["status"] == "failed"]
            return failed[0] if failed else None

        failed = self.wait_for(check)
        self.assertTrue(failed["error"])
        self.assertEqual(self.dashboard()["books"], [])


class TaskControlTests(ApiTestBase):
    def _find_task(self, task_id: str) -> dict | None:
        for task in self.dashboard()["tasks"]:
            if task["id"] == task_id:
                return task
        return None

    def _find_book(self, book_id: str) -> dict | None:
        for book in self.dashboard()["books"]:
            if book["id"] == book_id:
                return book
        return None

    def wait_for_task_status(self, task_id: str, status: str, timeout: float = 10.0) -> dict:
        def check():
            task = self._find_task(task_id)
            return task if task and task["status"] == status else None

        return self.wait_for(check, timeout=timeout)

    def start_slow_crawl(self) -> dict:
        self._stop_environment()
        self._start_environment(request_delay=0.4)
        response = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(response.status_code, 202, response.text)
        task = response.json()["task"]
        self.wait_for(
            lambda: any(
                book["crawled_chapters"] >= 1 for book in self.dashboard()["books"]
            )
        )
        return task

    def test_pause_and_resume_running_crawl_task(self) -> None:
        task = self.start_slow_crawl()
        paused = self.post(f"/api/tasks/{task['id']}/pause")
        self.assertEqual(paused.status_code, 200, paused.text)
        self.assertEqual(paused.json()["task"]["status"], "paused")
        self.wait_for_task_status(task["id"], "paused")

        book = self.wait_for(
            lambda: next(
                (item for item in self.dashboard()["books"] if item["status"] == "paused"),
                None,
            )
        )
        self.assertLess(book["crawled_chapters"], book["total_chapters"])
        self.assertEqual(book["active_task_status"], "paused")
        before = book["crawled_chapters"]
        time.sleep(0.8)
        after = self._find_book(book["id"])
        self.assertEqual(after["crawled_chapters"], before)
        self.assertEqual(after["status"], "paused")

        resumed = self.post(f"/api/tasks/{task['id']}/resume")
        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.assertEqual(resumed.json()["task"]["status"], "queued")
        completed = self.wait_for_book()
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["crawled_chapters"], 3)

    def test_stop_running_crawl_task_keeps_chapters_and_can_resume(self) -> None:
        task = self.start_slow_crawl()
        stopped = self.post(f"/api/tasks/{task['id']}/stop")
        self.assertEqual(stopped.status_code, 200, stopped.text)
        self.assertEqual(stopped.json()["task"]["status"], "cancelled")

        book = self.wait_for(
            lambda: next(
                (
                    item
                    for item in self.dashboard()["books"]
                    if item["status"] in ("partial", "failed")
                ),
                None,
            )
        )
        self.assertLess(book["crawled_chapters"], book["total_chapters"])
        self.assertIn("停止", book["error"])
        self.assertIsNone(self._find_task(task["id"]))

        resume = self.post(f"/api/books/{book['id']}/resume")
        self.assertEqual(resume.status_code, 202, resume.text)
        completed = self.wait_for_book()
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["crawled_chapters"], 3)

    def test_stop_paused_crawl_task(self) -> None:
        task = self.start_slow_crawl()
        self.post(f"/api/tasks/{task['id']}/pause")
        self.wait_for_task_status(task["id"], "paused")
        time.sleep(0.5)

        stopped = self.post(f"/api/tasks/{task['id']}/stop")
        self.assertEqual(stopped.status_code, 200, stopped.text)
        self.assertEqual(stopped.json()["task"]["status"], "cancelled")
        books = self.dashboard()["books"]
        self.assertEqual(len(books), 1)
        self.assertEqual(books[0]["status"], "partial")
        self.assertIn("停止", books[0]["error"])
        self.assertIsNone(self._find_task(task["id"]))
        self.assertEqual(self.dashboard()["tasks"], [])

    def test_pause_queued_task_and_resume_later(self) -> None:
        self._stop_environment()
        self._start_environment(request_delay=0.3, crawl_workers=1)
        first = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(first.status_code, 202, first.text)
        self.wait_for_task_status(first.json()["task"]["id"], "running")
        second = self.post("/api/crawl", {"url": f"{self.book_url}/book/1002.html"})
        self.assertEqual(second.status_code, 202, second.text)
        queued_task = second.json()["task"]
        self.assertEqual(queued_task["status"], "queued")

        paused = self.post(f"/api/tasks/{queued_task['id']}/pause")
        self.assertEqual(paused.status_code, 200, paused.text)
        self.assertEqual(paused.json()["task"]["status"], "paused")
        self.wait_for(
            lambda: any(
                book["title"] == "測試之書" and book["status"] == "completed"
                for book in self.dashboard()["books"]
            )
        )
        # 暂停的排队任务不会在轮到它时自己启动。
        self.assertEqual(len(self.dashboard()["books"]), 1)
        self.assertEqual(self._find_task(queued_task["id"])["status"], "paused")

        resumed = self.post(f"/api/tasks/{queued_task['id']}/resume")
        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.wait_for(
            lambda: any(
                book["title"] == "雨夜手記" and book["status"] == "completed"
                for book in self.dashboard()["books"]
            )
        )
        completed = self.dashboard()["tasks"]
        self.assertEqual(completed, [])
        self.assertEqual(
            self.service.db.get_task(queued_task["id"])["status"], "completed"
        )

    def test_convert_task_pause_then_resume(self) -> None:
        self._stop_environment()
        self._start_environment(translator=SlowTranslator(steps=30, delay=0.05))
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()

        simplified = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(simplified.status_code, 202, simplified.text)
        task = simplified.json()["task"]
        self.wait_for(
            lambda: (
                (self._find_book(book["id"]) or {}).get("simplified_progress") or 0
            )
            > 0
        )
        paused = self.post(f"/api/tasks/{task['id']}/pause")
        self.assertEqual(paused.status_code, 200, paused.text)
        self.wait_for_task_status(task["id"], "paused")
        paused_book = self.wait_for(
            lambda: (
                self._find_book(book["id"])
                if self._find_book(book["id"])["simplified_status"] == "paused"
                else None
            )
        )
        self.assertFalse(paused_book["has_simplified"])

        resumed = self.post(f"/api/tasks/{task['id']}/resume")
        self.assertEqual(resumed.status_code, 200, resumed.text)
        simplified_book = self.wait_for_simplified(book["id"])
        self.assertEqual(simplified_book["simplified_status"], "done")
        self.assertTrue(simplified_book["has_simplified"])

    def test_convert_task_stop_marks_failed_and_can_retry(self) -> None:
        self._stop_environment()
        self._start_environment(translator=SlowTranslator(steps=30, delay=0.05))
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()

        simplified = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(simplified.status_code, 202, simplified.text)
        task = simplified.json()["task"]
        self.wait_for(
            lambda: (
                (self._find_book(book["id"]) or {}).get("simplified_progress") or 0
            )
            > 0
        )
        stopped = self.post(f"/api/tasks/{task['id']}/stop")
        self.assertEqual(stopped.status_code, 200, stopped.text)
        self.assertEqual(stopped.json()["task"]["status"], "cancelled")
        failed_book = self.wait_for(
            lambda: (
                self._find_book(book["id"])
                if self._find_book(book["id"])["simplified_status"] == "failed"
                else None
            )
        )
        self.assertIn("停止", failed_book["simplified_error"])

        retry = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(retry.status_code, 202, retry.text)
        simplified_book = self.wait_for_simplified(book["id"])
        self.assertEqual(simplified_book["simplified_status"], "done")

    def test_task_control_validation(self) -> None:
        missing = self.post("/api/tasks/deadbeef/pause")
        self.assertEqual(missing.status_code, 404)
        missing = self.post("/api/tasks/deadbeef/resume")
        self.assertEqual(missing.status_code, 404)
        missing = self.post("/api/tasks/deadbeef/stop")
        self.assertEqual(missing.status_code, 404)

        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        task_id = queued.json()["task"]["id"]
        self.assertEqual(self.service.db.get_task(task_id)["status"], "completed")
        for action in ("pause", "resume", "stop"):
            response = self.post(f"/api/tasks/{task_id}/{action}")
            self.assertEqual(response.status_code, 409, response.text)

        resume_running = self.post("/api/tasks/deadbeef/resume")
        self.assertEqual(resume_running.status_code, 404)
        self.assertEqual(book["status"], "completed")


class ChapterFailurePolicyTests(ApiTestBase):
    def chapter_requests(self) -> list[str]:
        return [
            path
            for path in self.fixture.state.requests
            if path.startswith("/novel/1/1001/")
        ]

    def test_403_stops_task_without_skipping_remaining_chapters(self) -> None:
        self.fixture.state.status_overrides["10002"] = 403
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        task_id = queued.json()["task"]["id"]
        book = self.wait_for_book()
        self.assertEqual(book["status"], "partial")
        self.assertEqual(book["crawled_chapters"], 1)
        self.assertIn("403", book["error"])
        self.assertIn("未继续尝试后续章节", book["error"])
        self.assertNotIn("/novel/1/1001/10003.html", self.chapter_requests())
        task = self.service.db.get_task(task_id)
        self.assertEqual(task["status"], "failed")
        self.assertIn("403", task["error"])

        # 排除 403 后，用户点击「继续爬取」可以从失败的章节接着补齐。
        self.fixture.state.status_overrides.pop("10002")
        resumed = self.post(f"/api/books/{book['id']}/resume")
        self.assertEqual(resumed.status_code, 202, resumed.text)
        completed = self.wait_for_book()
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["crawled_chapters"], 3)

    def test_404_chapter_is_skipped_and_crawl_continues(self) -> None:
        self.fixture.state.status_overrides["10002"] = 404
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "partial")
        self.assertEqual(book["crawled_chapters"], 2)
        self.assertIn("10003", " ".join(self.chapter_requests()))

    def test_429_stops_task_without_skipping_remaining_chapters(self) -> None:
        self.fixture.state.status_overrides["10002"] = 429
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "partial")
        self.assertEqual(book["crawled_chapters"], 1)
        self.assertIn("429", book["error"])
        self.assertNotIn("/novel/1/1001/10003.html", self.chapter_requests())

    def test_proxy_unavailable_stops_task_without_skipping_remaining_chapters(self) -> None:
        original_get = self.service.fetcher.get

        def fake_get(url, **kwargs):
            if url.endswith("/novel/1/1001/10002.html"):
                raise ProxyUnavailableError(
                    "代理 http://127.0.0.1:1080 不可用，等待 30 秒重试后仍然失败。"
                )
            return original_get(url, **kwargs)

        self.service.fetcher.get = fake_get
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "partial")
        self.assertEqual(book["crawled_chapters"], 1)
        self.assertIn("代理", book["error"])
        self.assertIn("未继续尝试后续章节", book["error"])
        self.assertNotIn("/novel/1/1001/10003.html", self.chapter_requests())


if __name__ == "__main__":
    unittest.main()
