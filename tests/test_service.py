from __future__ import annotations

import base64
import json
import threading
import time
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import requests

from ebook_crawler.config import Settings
from ebook_crawler.errors import ProxyUnavailableError, TranslationError
from ebook_crawler.server import create_server
from ebook_crawler.service import LibraryService
from ebook_crawler.translator import FallbackTranslator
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


class SpaceStrippingTranslator(FakeTranslator):
    """模拟会把行首空格吞掉的在线接口。"""

    def convert(self, text: str, target: str = "简", *, progress_callback=None) -> str:
        converted = super().convert(text, target, progress_callback=progress_callback)
        return "\n".join(line.strip() for line in converted.splitlines()) + "\n"


def _indent_paragraphs(text: str) -> str:
    return "\n".join(
        f"    {line.strip()}" if line.strip() else "" for line in text.splitlines()
    )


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


class ChapterFailingTranslator(FakeTranslator):
    """在第 N 次按章转换时抛出错误，用于验证断点续转。"""

    def __init__(self, fail_on_call: int | None = None) -> None:
        self.calls: list[str] = []
        self.fail_on_call = fail_on_call

    def convert(self, text: str, target: str = "简", *, progress_callback=None) -> str:
        self.calls.append(text)
        if self.fail_on_call is not None and len(self.calls) == self.fail_on_call:
            self.fail_on_call = None
            raise TranslationError("模拟转换中断")
        return super().convert(text, target, progress_callback=progress_callback)


class BlockingChapterTranslator(FakeTranslator):
    """进入指定章节的转换后停住，等测试线程放行。"""

    def __init__(self, block_on_call: int = 2) -> None:
        self.calls: list[str] = []
        self.block_on_call = block_on_call
        self.started = threading.Event()
        self.release = threading.Event()

    def convert(self, text: str, target: str = "简", *, progress_callback=None) -> str:
        self.calls.append(text)
        if len(self.calls) == self.block_on_call:
            self.started.set()
            if not self.release.wait(10):
                raise TranslationError("测试等待超时")
        return super().convert(text, target, progress_callback=progress_callback)


class RecordingProvider:
    """记录被哪个翻译接口调用；可按需模拟接口失败。"""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[str] = []

    def convert(self, text: str, target: str = "简", *, progress_callback=None) -> str:
        self.calls.append(text)
        if self.fail:
            raise TranslationError("接口不可用")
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
        auto_translate: bool = True,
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
        self.service.auto_translate_on_complete = auto_translate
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
        auto_translate: bool = True,
    ) -> None:
        self._stop_environment()
        self._start_environment(
            fail_once=fail_once,
            not_ready_once=not_ready_once,
            request_retries=request_retries,
            request_delay=request_delay,
            crawl_workers=crawl_workers,
            translator=translator,
            auto_translate=auto_translate,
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
        self.assertIn('id="chapterReader"', response.text)
        self.assertIn('id="chapterReaderVolume"', response.text)
        self.assertIn('id="chapterReaderVolumeInput"', response.text)
        self.assertIn('id="chapterReaderTitleInput"', response.text)
        self.assertIn('placeholder="卷名"', response.text)
        self.assertIn('placeholder="章节名"', response.text)
        self.assertIn('id="chaptersHeadVolumeDivider"', response.text)
        self.assertIn('id="chapterReaderBackBtn"', response.text)
        self.assertIn('id="chapterReaderVersionBtn"', response.text)
        self.assertIn('id="chapterReaderEditBtn"', response.text)
        self.assertIn('id="chapterReaderSaveBtn"', response.text)
        self.assertIn('id="chapterReaderUndoBtn"', response.text)
        self.assertIn('id="settingsTopBtn"', response.text)
        self.assertIn('id="settingsModal"', response.text)
        self.assertNotIn('id="keywordTopBtn"', response.text)
        self.assertNotIn('id="rateLimitTopBtn"', response.text)
        self.assertNotIn('id="keywordModal"', response.text)
        self.assertNotIn('id="rateLimitModal"', response.text)
        self.assertIn('id="chapterNoncompliantTab"', response.text)
        self.assertIn("不合规章节字数小于", response.text)
        self.assertIn('id="chapterThresholdInput"', response.text)
        self.assertIn('id="chapterDeleteModal"', response.text)
        failed_tab_index = response.text.index('id="chapterFailedTab"')
        noncompliant_tab_index = response.text.index(
            'id="chapterNoncompliantTab"'
        )
        downloaded_tab_index = response.text.index(
            'id="chapterDownloadedTab"'
        )
        self.assertLess(failed_tab_index, noncompliant_tab_index)
        self.assertLess(noncompliant_tab_index, downloaded_tab_index)
        self.assertIn("屏蔽关键词", response.text)
        self.assertIn("下载章节时自动应用", response.text)
        self.assertIn("套用到历史书籍", response.text)
        self.assertIn('id="translationEngineSelect"', response.text)
        self.assertIn("默认翻译", response.text)
        self.assertIn('id="switchEngineModal"', response.text)
        self.assertIn('id="switchEngineList"', response.text)
        self.assertIn("切换为其他引擎翻译", response.text)
        self.assertIn('id="bookInfoModal"', response.text)
        self.assertIn('id="bookInfoTitle"', response.text)
        self.assertIn('id="bookInfoCrawledAt"', response.text)
        self.assertIn('id="bookInfoChapters"', response.text)
        self.assertIn("书籍信息", response.text)
        self.assertIn('id="stopTaskModal"', response.text)
        self.assertIn('id="i-pause"', response.text)
        self.assertIn('id="i-stop"', response.text)
        self.assertIn("停止确认", response.text)
        script = self.get("/static/app.js")
        self.assertEqual(script.status_code, 200)
        self.assertIn("javascript", script.headers.get("Content-Type", ""))
        self.assertIn("/api/translation/settings", script.text)
        self.assertIn("/api/chapter-settings", script.text)
        self.assertIn("data-chapter-delete", script.text)
        self.assertIn("chapterDeleteModal", script.text)
        self.assertIn("noncompliantCount", script.text)
        self.assertIn("按全部章节顺序编号", script.text)
        self.assertIn("卷条目不占号", script.text)
        self.assertIn("/api/tasks/", script.text)
        self.assertIn("stopTaskModal", script.text)
        self.assertIn("switch-engine", script.text)
        self.assertIn("simplified_provider", script.text)
        self.assertIn("bookInfoModal", script.text)
        self.assertIn("openBookInfoModal", script.text)
        self.assertIn("eta_seconds", script.text)
        self.assertIn("task-eta", script.text)
        self.assertIn('data-action="view"', script.text)
        self.assertIn("last_crawled_at", script.text)
        self.assertIn("data-chapter-read", script.text)
        self.assertIn("openChapterReader", script.text)
        self.assertIn("chapterVolumeTitleMap", script.text)
        self.assertIn("chapterDisplayTitle", script.text)
        self.assertIn("chapterReadableEntries", script.text)
        self.assertIn("simplified_available", script.text)
        self.assertIn("startChapterReaderEdit", script.text)
        self.assertIn("saveChapterReaderEdit", script.text)
        self.assertIn("cancelChapterReaderEdit", script.text)
        self.assertIn("chapterReaderTitleInput", script.text)
        self.assertIn("chapterReaderVolumeInput", script.text)
        self.assertIn("simplified_title", script.text)
        self.assertIn("simplified_volume_title", script.text)
        self.assertIn("chapterReaderDisplayTitle", script.text)
        self.assertIn("卷名", script.text)
        self.assertIn("章节名", script.text)

    def test_render_book_text_indents_every_body_paragraph(self) -> None:
        book = {
            "title": "測試之書",
            "author": "作者甲",
            "source_url": "https://example.test/book/1001.html",
            "crawled_chapters": 2,
            "total_chapters": 2,
        }
        chapters = [
            {
                "idx": 1,
                "title": "  第一章 初見  ",
                "content": "第一段。\n\n    已有縮進的段落。\n\n\t製表符段落。\n單行換行的下一段。",
            },
            {"idx": 2, "title": "第二章 遠行", "content": "第二段。"},
        ]

        text = self.service._render_book_text(book, chapters)
        self.assertNotIn("《測試之書》", text)
        self.assertNotIn("作者：作者甲", text)
        self.assertNotIn("来源：", text)
        self.assertNotIn("爬取时间", text)
        self.assertNotIn("爬取章节", text)
        self.assertNotIn("=" * 60, text)
        self.assertEqual(
            text.splitlines(),
            [
                "第一章 初見",
                "",
                "    第一段。",
                "",
                "    已有縮進的段落。",
                "",
                "    製表符段落。",
                "    單行換行的下一段。",
                "",
                "第二章 遠行",
                "",
                "    第二段。",
            ],
        )

    def test_simplified_conversion_restores_body_indentation(self) -> None:
        self._restart_environment(
            translator=SpaceStrippingTranslator(), auto_translate=False
        )
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "completed")

        original = self.get(
            f"/api/books/{book['id']}/download?format=original"
        ).content.decode("utf-8-sig")
        self.assertIn("第一章 初見\n\n    這是一段測試正文。\n", original)

        conversion = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        simplified = self.wait_for_simplified(book["id"])
        self.assertEqual(simplified["simplified_status"], "done")

        text = self.get(
            f"/api/books/{book['id']}/download?format=simplified"
        ).content.decode("utf-8-sig")
        self.assertIn("第一章 初見\n\n    这是一段测试正文。\n", text)
        self.assertFalse(text.startswith("《"))
        self.assertNotIn("爬取时间", text)
        lines = text.splitlines()
        titles = {"第一章 初見", "第二章 遠行", "終章"}
        for line in lines:
            if not line or line in titles:
                continue
            self.assertTrue(line.startswith("    "), repr(line))
            self.assertFalse(line.startswith("     "), repr(line))

    def test_download_has_no_book_metadata_header(self) -> None:
        self.service.auto_translate_on_complete = False
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "completed")
        self.assertTrue(book["last_crawled_at"])

        original = self.get(
            f"/api/books/{book['id']}/download?format=original"
        ).content.decode("utf-8-sig")
        self.assertTrue(original.startswith("第一章 初見"))
        self.assertNotIn("《測試之書》", original)
        self.assertNotIn("作者：作者甲", original)
        self.assertNotIn("来源：", original)
        self.assertNotIn("爬取时间", original)
        self.assertNotIn("爬取章节", original)
        self.assertNotIn("=" * 60, original)

        conversion = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        simplified = self.wait_for_simplified(book["id"])
        self.assertEqual(simplified["simplified_status"], "done")
        text = self.get(
            f"/api/books/{book['id']}/download?format=simplified"
        ).content.decode("utf-8-sig")
        self.assertTrue(text.startswith("第一章 初見"))
        self.assertNotIn("《测试之书》", text)
        self.assertNotIn("爬取时间", text)

    def test_simplified_download_strips_legacy_metadata_header(self) -> None:
        self.service.auto_translate_on_complete = False
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        conversion = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        simplified = self.wait_for_simplified(book["id"])
        self.assertEqual(simplified["simplified_status"], "done")

        # 模拟旧版本遗留在磁盘上的整本简体 TXT（带书名信息头）：下载必须只
        # 走数据库里的逐章简体正文，不能再读这个文件。
        record = self.service.db.get_book(book["id"])
        legacy_path = self.service.data_dir / "books" / book["id"] / "legacy_简体.txt"
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        legacy_path.write_text(
            "《测试之书》\n作者：作者甲\n爬取时间：2026-12-19 12:40:50\n"
            + "=" * 60
            + "\n\n旧文件内容，不应出现在下载里。\n",
            encoding="utf-8-sig",
        )
        self.service.db.update_book(
            book["id"],
            simplified_file=legacy_path.relative_to(self.service.data_dir).as_posix(),
        )

        download = self.get(f"/api/books/{book['id']}/download?format=simplified")
        self.assertEqual(download.status_code, 200, download.text)
        text = download.content.decode("utf-8-sig")
        self.assertTrue(text.startswith("第一章 初見"))
        self.assertNotIn("爬取时间", text)
        self.assertNotIn("爬取章节", text)
        self.assertNotIn("=" * 60, text)
        self.assertNotIn("旧文件内容", text)
        self.assertGreaterEqual(
            self.service.db.count_simplified_contents(book["id"]), 1
        )

    def test_poll_snapshot_remembers_book_error(self) -> None:
        """轮询快照必须带上 error，否则同一个「检查更新失败」会反复弹窗。"""
        script = self.get("/static/app.js").text
        snapshot_start = script.index("state.snapshot = new Map(")
        snapshot_end = script.index("state.noticeIds", snapshot_start)
        snapshot_source = script[snapshot_start:snapshot_end]
        self.assertIn("error: book.error", snapshot_source)

    def test_poll_updates_cards_without_rewriting_task_list(self) -> None:
        """轮询只改真正变化的文字，不能整段重写卡片，否则正在框选的文字会失效。"""
        script = self.get("/static/app.js").text
        self.assertIn("function updateTextNode(", script)
        self.assertIn("replaceData(", script)
        self.assertIn("function morphChildren(", script)
        self.assertIn("function patchElementHtml(", script)
        self.assertIn("function captureSelection(", script)
        self.assertIn("function restoreSelection(", script)
        self.assertIn("restoreSelection(selection)", script)
        self.assertIn(
            'class="task-card is-failed" data-task-id="${escapeHtml(task.id)}"',
            script,
        )

        stats_start = script.index("function renderStats()")
        stats_source = script[stats_start:script.index("// ------------------------------------------------------------------ 任务动态", stats_start)]
        self.assertNotIn(".textContent =", stats_source)
        self.assertIn("setElementText(", stats_source)

        render_start = script.index("function renderTasks()")
        render_source = script[render_start:script.index("async function handleTaskAction", render_start)]
        self.assertIn("syncTaskList(state.tasks)", render_source)
        self.assertNotIn("els.taskList.innerHTML", render_source)
        self.assertNotIn("els.taskSummary.textContent =", render_source)
        self.assertNotIn("els.navTaskCount.textContent =", render_source)

        books_start = script.index("function renderBooks()")
        books_source = script[books_start:script.index("function setStartBusy", books_start)]
        self.assertIn("patchElementHtml(card, cards[index])", books_source)
        self.assertNotIn("currentPart.innerHTML", script)
        self.assertNotIn("card.outerHTML = cards[index]", script)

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

    def test_switch_engine_uses_selected_provider_and_keeps_default(self) -> None:
        providers = {
            "baidu": RecordingProvider(),
            "bmcx": RecordingProvider(),
            "local": RecordingProvider(),
        }
        self._restart_environment(
            translator=FallbackTranslator(
                providers, primary="baidu", chunk_size=500, delay=0
            ),
            auto_translate=False,
        )
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()

        conversion = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        converted = self.wait_for_simplified(book["id"])
        self.assertEqual(converted["simplified_status"], "done")
        self.assertEqual(converted["simplified_provider"], "baidu")
        self.assertGreater(len(providers["baidu"].calls), 0)

        invalid = self.post(
            f"/api/books/{book['id']}/simplify",
            {"force": True, "provider": "unknown"},
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(
            self.service.translation_settings()["default_provider"], "baidu"
        )

        baidu_calls = len(providers["baidu"].calls)
        switched = self.post(
            f"/api/books/{book['id']}/simplify",
            {"force": True, "provider": "local"},
        )
        self.assertEqual(switched.status_code, 202, switched.text)
        after = self.wait_for_simplified(book["id"])
        self.assertEqual(after["simplified_status"], "done")
        self.assertEqual(after["simplified_provider"], "local")
        self.assertGreater(len(providers["local"].calls), 0)
        self.assertEqual(len(providers["baidu"].calls), baidu_calls)
        self.assertEqual(providers["bmcx"].calls, [])
        # 只切换这本书的翻译引擎，不修改全局默认翻译。
        self.assertEqual(
            self.service.translation_settings()["default_provider"], "baidu"
        )
        self.assertEqual(self.service.translator.primary, "baidu")

    def test_conversion_records_actual_provider_after_fallback(self) -> None:
        providers = {
            "baidu": RecordingProvider(fail=True),
            "bmcx": RecordingProvider(),
            "local": RecordingProvider(),
        }
        self._restart_environment(
            translator=FallbackTranslator(
                providers, primary="baidu", chunk_size=500, delay=0
            ),
            auto_translate=False,
        )
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()

        conversion = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        converted = self.wait_for_simplified(book["id"])
        self.assertEqual(converted["simplified_status"], "done")
        self.assertEqual(converted["simplified_provider"], "bmcx")
        self.assertGreater(len(providers["bmcx"].calls), 0)
        self.assertEqual(providers["local"].calls, [])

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

    def test_chapter_settings_api_and_threshold_validation(self) -> None:
        initial = self.get("/api/chapter-settings")
        self.assertEqual(initial.status_code, 200, initial.text)
        self.assertEqual(initial.json()["noncompliant_word_threshold"], 1000)
        self.assertEqual(
            self.dashboard()["chapter_settings"]["noncompliant_word_threshold"],
            1000,
        )

        for bad in (0, -1, 1.5, "abc", "", None, True):
            response = self.post(
                "/api/chapter-settings",
                {"noncompliant_word_threshold": bad},
            )
            self.assertEqual(response.status_code, 400, f"{bad!r}: {response.text}")
            self.assertIn("正整数", response.json()["error"])
        missing = self.post("/api/chapter-settings", {})
        self.assertEqual(missing.status_code, 400)

        saved = self.post(
            "/api/chapter-settings", {"noncompliant_word_threshold": 321}
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["noncompliant_word_threshold"], 321)
        self.assertEqual(
            self.service.db.get_app_setting(
                "noncompliant_chapter_word_threshold"
            ),
            "321",
        )
        self.assertEqual(
            self.dashboard()["chapter_settings"]["noncompliant_word_threshold"],
            321,
        )

        restarted = LibraryService(
            self.service.settings,
            translator=FakeTranslator(),
            start_workers=False,
        )
        try:
            self.assertEqual(
                restarted.chapter_settings()["noncompliant_word_threshold"], 321
            )
        finally:
            restarted.shutdown(wait=False)

    def test_chapter_word_threshold_classifies_downloaded_chapters(self) -> None:
        self._restart_environment(auto_translate=False)
        queued = self.post(
            "/api/crawl", {"url": f"{self.book_url}/book/1001.html"}
        )
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "completed")

        listing = self.get(f"/api/books/{book['id']}/chapters").json()
        chapters = [
            chapter
            for chapter in listing["chapters"]
            if chapter["kind"] != "volume"
        ]
        self.assertEqual(len(chapters), 3)
        # 测试用短章节都少于默认的 1000 字，因此默认全部归为不合规章节。
        self.assertEqual(listing["noncompliant_count"], 3)
        self.assertEqual(listing["downloaded_count"], 3)
        self.assertEqual(listing["failed_count"], 0)
        self.assertEqual(listing["noncompliant_word_threshold"], 1000)
        self.assertTrue(all(chapter["noncompliant"] for chapter in chapters))

        self.post("/api/chapter-settings", {"noncompliant_word_threshold": 1})
        cleared = self.get(f"/api/books/{book['id']}/chapters").json()
        self.assertEqual(cleared["noncompliant_count"], 0)
        self.assertTrue(
            all(not chapter["noncompliant"] for chapter in cleared["chapters"])
        )

        counts = {
            chapter["idx"]: chapter["word_count"] for chapter in chapters
        }
        threshold = sorted(counts.values())[1]
        self.post(
            "/api/chapter-settings",
            {"noncompliant_word_threshold": threshold},
        )
        classified = self.get(f"/api/books/{book['id']}/chapters").json()
        expected = {idx for idx, count in counts.items() if count < threshold}
        actual = {
            chapter["idx"]
            for chapter in classified["chapters"]
            if chapter["noncompliant"]
        }
        self.assertEqual(actual, expected)
        self.assertEqual(classified["noncompliant_count"], len(expected))
        self.assertEqual(classified["downloaded_count"], 3)
        self.assertEqual(classified["failed_count"], 0)

        self.post(
            "/api/chapter-settings",
            {"noncompliant_word_threshold": max(counts.values()) + 1},
        )
        all_short = self.get(f"/api/books/{book['id']}/chapters").json()
        self.assertEqual(all_short["noncompliant_count"], 3)
        self.assertTrue(
            all(chapter["noncompliant"] for chapter in all_short["chapters"])
        )

    def test_delete_chapter_really_deletes_and_invalidates_simplified(
        self,
    ) -> None:
        self._restart_environment(auto_translate=False)
        queued = self.post(
            "/api/crawl", {"url": f"{self.book_url}/book/1001.html"}
        )
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "completed")
        converted = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(converted.status_code, 202, converted.text)
        simplified = self.wait_for_simplified(book["id"])
        self.assertEqual(simplified["simplified_status"], "done")
        self.assertTrue(simplified["has_simplified"])
        self.post("/api/chapter-settings", {"noncompliant_word_threshold": 1})

        deleted = self.delete(f"/api/books/{book['id']}/chapters/2")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        data = deleted.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["deleted"]["idx"], 2)
        self.assertEqual(data["deleted"]["title"], "第二章 遠行")
        self.assertEqual(data["failed_count"], 0)
        self.assertEqual(data["downloaded_count"], 2)
        self.assertEqual(data["noncompliant_count"], 0)
        self.assertTrue(data["simplified_invalidated"])
        self.assertEqual(data["book"]["status"], "completed")
        self.assertEqual(data["book"]["crawled_chapters"], 2)
        self.assertEqual(data["book"]["total_chapters"], 2)
        self.assertEqual(data["book"]["simplified_status"], "none")
        self.assertFalse(data["book"]["has_simplified"])

        listing = self.get(f"/api/books/{book['id']}/chapters").json()
        self.assertEqual(
            [(item["idx"], item["title"]) for item in listing["chapters"]],
            [(1, "第一章 初見"), (2, "終章")],
        )
        self.assertEqual(listing["failed_count"], 0)
        self.assertEqual(listing["downloaded_count"], 2)
        self.assertEqual(listing["noncompliant_count"], 0)
        self.assertEqual(listing["noncompliant_word_threshold"], 1)

        download = self.get(
            f"/api/books/{book['id']}/download?format=original"
        )
        self.assertEqual(download.status_code, 200, download.text)
        text = download.content.decode("utf-8-sig")
        self.assertNotIn("第二章 遠行", text)
        self.assertNotIn("山間的霧氣慢慢散開", text)
        self.assertIn("第一章 初見", text)
        self.assertIn("終章", text)

        reading = self.get(f"/api/books/{book['id']}/chapters/1")
        self.assertEqual(reading.status_code, 200)
        second = self.get(f"/api/books/{book['id']}/chapters/2")
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["chapter"]["title"], "終章")
        missing = self.delete(f"/api/books/{book['id']}/chapters/99")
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
        self.service.auto_translate_on_complete = False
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
        self.service.auto_translate_on_complete = False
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
        self.assertTrue(text.startswith("第一章 初見"))
        self.assertNotIn("《測試之書》", text)
        self.assertNotIn("作者：作者甲", text)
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
        self.assertTrue(simplified_text.startswith("第一章 初見"))
        self.assertNotIn("《测试之书》", simplified_text)
        self.assertNotIn("作者：作者甲", simplified_text)

        record = self.service.db.get_book(book["id"])
        self.assertIsNone(record["original_file"])
        self.assertIsNone(record["simplified_file"])
        self.assertGreaterEqual(
            self.service.db.count_simplified_contents(book["id"]), 1
        )
        self.assertFalse((self.service.books_dir / book["id"]).exists())

        deleted = self.delete(f"/api/books/{book['id']}")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(self.dashboard()["books"], [])

    def test_after_ingestion_all_flows_read_from_database(self) -> None:
        self.service.auto_translate_on_complete = False
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        conversion = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        simplified = self.wait_for_simplified(book["id"])
        self.assertEqual(simplified["simplified_status"], "done")

        # 解析入库和简体转换都不再生成整本 TXT 文件。
        self.assertEqual(list(self.service.books_dir.rglob("*")), [])
        # 旧字段即使指向不存在的 TXT，也不影响下载和章节阅读。
        self.service.db.update_book(
            book["id"],
            original_file="books/missing.txt",
            simplified_file="books/missing_简体.txt",
        )
        original = self.get(
            f"/api/books/{book['id']}/download?format=original"
        ).content.decode("utf-8-sig")
        self.assertIn("第一章 初見", original)
        self.assertIn("這是一段測試正文。", original)
        simplified_text = self.get(
            f"/api/books/{book['id']}/download?format=simplified"
        ).content.decode("utf-8-sig")
        self.assertIn("这是一段测试正文。", simplified_text)
        detail = self.get(f"/api/books/{book['id']}/chapters/1")
        self.assertEqual(detail.status_code, 200, detail.text)
        chapter = detail.json()["chapter"]
        self.assertTrue(chapter["simplified_available"])
        self.assertIn("这是一段测试正文。", chapter["simplified_content"])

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
        self.assertNotIn("爬取章节", final_text)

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
        self.assertIn(_indent_paragraphs(manual_text), text)
        self.assertNotIn("爬取章节", text)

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

    def test_chapter_detail_returns_local_content_for_reading(self) -> None:
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "completed")

        first = self.get(f"/api/books/{book['id']}/chapters/1")
        self.assertEqual(first.status_code, 200, first.text)
        data = first.json()
        self.assertEqual(data["book"]["id"], book["id"])
        self.assertEqual(data["book"]["title"], "測試之書")
        self.assertEqual(data["chapter"]["idx"], 1)
        self.assertEqual(data["chapter"]["title"], "第一章 初見")
        self.assertIn("這是一段測試正文。", data["chapter"]["content"])
        self.assertNotIn("第一章 初見", data["chapter"]["content"])
        self.assertGreater(data["chapter"]["word_count"], 0)
        self.assertEqual(
            data["chapter"]["url"],
            f"{self.book_url}/novel/1/1001/10001.html",
        )
        self.assertEqual(data["downloaded_count"], 3)
        self.assertEqual(data["downloaded_position"], 1)
        self.assertIsNone(data["prev"])
        self.assertEqual(data["next"]["idx"], 2)
        self.assertEqual(data["next"]["title"], "第二章 遠行")

        last = self.get(f"/api/books/{book['id']}/chapters/3")
        self.assertEqual(last.status_code, 200, last.text)
        last_data = last.json()
        self.assertEqual(last_data["chapter"]["title"], "終章")
        self.assertEqual(last_data["downloaded_position"], 3)
        self.assertEqual(last_data["prev"]["idx"], 2)
        self.assertIsNone(last_data["next"])

        listing = self.get(f"/api/books/{book['id']}/chapters")
        self.assertEqual(listing.status_code, 200, listing.text)
        for chapter in listing.json()["chapters"]:
            self.assertNotIn("content", chapter)

        missing_chapter = self.get(f"/api/books/{book['id']}/chapters/99")
        self.assertEqual(missing_chapter.status_code, 404)
        missing_book = self.get("/api/books/deadbeef/chapters/1")
        self.assertEqual(missing_book.status_code, 404)
        self.assertIn("这本书不存在", missing_book.json()["error"])

        replaced_text = "替換後可用於閱讀的正文。\n\n第二段。"
        replaced = self.post(
            f"/api/books/{book['id']}/chapters/1/replace",
            {"content": replaced_text},
        )
        self.assertEqual(replaced.status_code, 200, replaced.text)
        refreshed = self.get(f"/api/books/{book['id']}/chapters/1")
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.assertEqual(refreshed.json()["chapter"]["content"], replaced_text)

    def test_reader_edit_saves_chapter_title_with_content(self) -> None:
        self._restart_environment(auto_translate=False)
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()

        conversion = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        simplified = self.wait_for_simplified(book["id"])
        self.assertEqual(simplified["simplified_status"], "done")

        detail = self.get(f"/api/books/{book['id']}/chapters/1").json()["chapter"]
        old_title = detail["title"]
        new_content = detail["content"] + "\n\n新增的一段正文。"
        updated = self.post(
            f"/api/books/{book['id']}/chapters/1/replace",
            {"content": new_content, "title": "  新章名  "},
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        data = updated.json()
        self.assertEqual(data["chapter"]["title"], "新章名")
        self.assertEqual(data["chapter"]["volume_title"], "")
        self.assertTrue(data["simplified_invalidated"])
        self.assertEqual(data["book"]["simplified_status"], "none")

        detail_data = self.get(f"/api/books/{book['id']}/chapters/1").json()
        self.assertEqual(detail_data["chapter"]["title"], "新章名")
        self.assertEqual(detail_data["chapter"]["content"], new_content)

        listing = self.get(f"/api/books/{book['id']}/chapters").json()
        first = next(item for item in listing["chapters"] if item["idx"] == 1)
        self.assertEqual(first["title"], "新章名")
        self.assertEqual(first["volume_title"], "")

        download = self.get(
            f"/api/books/{book['id']}/download?format=original"
        )
        self.assertEqual(download.status_code, 200, download.text)
        text = download.content.decode("utf-8-sig")
        self.assertTrue(text.startswith("新章名\n\n"))
        self.assertIn("新增的一段正文。", text)
        self.assertNotIn(old_title, text)

        # 只修改章节名也要保留正文和字数。
        title_only = self.post(
            f"/api/books/{book['id']}/chapters/1/replace",
            {"title": "只改章名"},
        )
        self.assertEqual(title_only.status_code, 200, title_only.text)
        after = self.get(f"/api/books/{book['id']}/chapters/1").json()["chapter"]
        self.assertEqual(after["title"], "只改章名")
        self.assertEqual(after["content"], new_content)
        self.assertEqual(after["word_count"], detail_data["chapter"]["word_count"])

        invalid_title = self.post(
            f"/api/books/{book['id']}/chapters/1/replace",
            {"content": new_content, "title": "   "},
        )
        self.assertEqual(invalid_title.status_code, 400, invalid_title.text)
        self.assertIn("章节名不能为空", invalid_title.json()["error"])
        volume_only = self.post(
            f"/api/books/{book['id']}/chapters/1/replace",
            {"volume_title": "第一卷 新增卷名"},
        )
        self.assertEqual(volume_only.status_code, 200, volume_only.text)
        self.assertEqual(
            volume_only.json()["chapter"]["volume_title"], "第一卷 新增卷名"
        )
        listing = self.get(f"/api/books/{book['id']}/chapters").json()
        first = next(item for item in listing["chapters"] if item["idx"] == 1)
        self.assertEqual(first["volume_title"], "第一卷 新增卷名")
        download = self.get(
            f"/api/books/{book['id']}/download?format=original"
        ).content.decode("utf-8-sig")
        self.assertTrue(download.startswith("第一卷 新增卷名\n只改章名\n\n"))

        cleared = self.post(
            f"/api/books/{book['id']}/chapters/1/replace",
            {"volume_title": ""},
        )
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertEqual(cleared.json()["chapter"]["volume_title"], "")
        listing = self.get(f"/api/books/{book['id']}/chapters").json()
        first = next(item for item in listing["chapters"] if item["idx"] == 1)
        self.assertEqual(first["volume_title"], "")
        download = self.get(
            f"/api/books/{book['id']}/download?format=original"
        ).content.decode("utf-8-sig")
        self.assertNotIn("第一卷 新增卷名", download)

    def test_reader_edit_updates_volume_and_chapter_titles(self) -> None:
        self._restart_environment(auto_translate=False)
        queued = self.post(
            "/api/crawl", {"url": f"{self.fixture.base_url}/read/9004/"}
        )
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book_title("卷章示例")

        detail = self.get(f"/api/books/{book['id']}/chapters/5").json()[
            "chapter"
        ]
        self.assertEqual(detail["volume_title"], "第一卷 風起")
        updated = self.post(
            f"/api/books/{book['id']}/chapters/5/replace",
            {
                "content": detail["content"],
                "title": "第一章 新名",
                "volume_title": "第一卷 新卷名",
            },
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        data = updated.json()
        self.assertEqual(data["chapter"]["title"], "第一章 新名")
        self.assertEqual(data["chapter"]["volume_title"], "第一卷 新卷名")

        listing = self.get(f"/api/books/{book['id']}/chapters").json()
        by_idx = {item["idx"]: item for item in listing["chapters"]}
        self.assertEqual(by_idx[5]["title"], "第一章 新名")
        self.assertEqual(by_idx[4]["title"], "第一卷 新卷名")
        self.assertEqual(by_idx[5]["volume_title"], "第一卷 新卷名")
        self.assertEqual(by_idx[6]["volume_title"], "第一卷 新卷名")
        self.assertEqual(by_idx[2]["volume_title"], "楔子")
        self.assertEqual(by_idx[8]["volume_title"], "第二卷 雲湧")

        next_detail = self.get(f"/api/books/{book['id']}/chapters/6").json()
        self.assertEqual(next_detail["chapter"]["volume_title"], "第一卷 新卷名")
        self.assertEqual(next_detail["prev"]["title"], "第一章 新名")
        self.assertEqual(next_detail["prev"]["volume_title"], "第一卷 新卷名")

        download = self.get(
            f"/api/books/{book['id']}/download?format=original"
        )
        self.assertEqual(download.status_code, 200, download.text)
        text = download.content.decode("utf-8-sig")
        self.assertIn("第一卷 新卷名\n第一章 新名\n", text)
        self.assertNotIn("第一卷 風起", text)

        # 只说章节名时，所属卷名保持不变。
        renamed = self.post(
            f"/api/books/{book['id']}/chapters/6/replace",
            {"title": "第二章 新名"},
        )
        self.assertEqual(renamed.status_code, 200, renamed.text)
        self.assertEqual(renamed.json()["chapter"]["volume_title"], "第一卷 新卷名")
        listing = self.get(f"/api/books/{book['id']}/chapters").json()
        by_idx = {item["idx"]: item for item in listing["chapters"]}
        self.assertEqual(by_idx[6]["title"], "第二章 新名")
        self.assertEqual(by_idx[6]["volume_title"], "第一卷 新卷名")

        empty_volume = self.post(
            f"/api/books/{book['id']}/chapters/5/replace",
            {"volume_title": "   "},
        )
        self.assertEqual(empty_volume.status_code, 200, empty_volume.text)
        self.assertEqual(empty_volume.json()["chapter"]["volume_title"], "")
        listing = self.get(f"/api/books/{book['id']}/chapters").json()
        by_idx = {item["idx"]: item for item in listing["chapters"]}
        self.assertEqual(by_idx[5]["volume_title"], "")
        self.assertEqual(by_idx[6]["volume_title"], "")
        self.assertEqual(by_idx[8]["volume_title"], "第二卷 雲湧")
        restored = self.post(
            f"/api/books/{book['id']}/chapters/5/replace",
            {"volume_title": "第一卷 恢复卷名"},
        )
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(restored.json()["chapter"]["volume_title"], "第一卷 恢复卷名")

    def test_insert_chapter_after_inherits_volume_and_auto_numbers(self) -> None:
        self._restart_environment(auto_translate=False)
        queued = self.post(
            "/api/crawl", {"url": f"{self.fixture.base_url}/read/9004/"}
        )
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book_title("卷章示例")
        listing = self.get(f"/api/books/{book['id']}/chapters").json()
        chapter_items = [
            item for item in listing["chapters"] if item["kind"] != "volume"
        ]
        anchor = next(
            item for item in chapter_items if item["title"] == "第一章 起始"
        )
        anchor_position = next(
            index
            for index, item in enumerate(chapter_items)
            if item["idx"] == anchor["idx"]
        )
        inserted_text = "插入的第一段正文。\n\n插入的第二段正文。"
        response = self.post(
            f"/api/books/{book['id']}/chapters/{anchor['idx']}/insert",
            {"position": "after", "text": inserted_text},
        )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(len(data["inserted"]), 1)
        inserted = data["inserted"][0]
        # 锚点是「第一章 起始」，自动编号取章名里的数字 +1。
        self.assertEqual(inserted["title"], "第二章")
        self.assertEqual(inserted["volume_title"], "第一卷 風起")
        self.assertEqual(data["book"]["total_chapters"], len(chapter_items) + 1)

        detail = self.get(
            f"/api/books/{book['id']}/chapters/{inserted['idx']}"
        ).json()["chapter"]
        self.assertEqual(detail["title"], "第二章")
        self.assertEqual(detail["volume_title"], "第一卷 風起")
        self.assertEqual(detail["content"], inserted_text)

        after_listing = self.get(f"/api/books/{book['id']}/chapters").json()
        after_items = [
            item
            for item in after_listing["chapters"]
            if item["kind"] != "volume"
        ]
        self.assertEqual(len(after_items), len(chapter_items) + 1)
        self.assertEqual(
            after_items[anchor_position + 1]["title"], "第二章"
        )
        self.assertEqual(
            after_items[anchor_position + 1]["idx"], inserted["idx"]
        )
        existing_titles = {item["title"] for item in after_items}
        self.assertIn("第一章 起始", existing_titles)
        self.assertIn("第二章 發展", existing_titles)
        self.assertIn("第一章 再起", existing_titles)
        following = next(
            item for item in after_items if item["title"] == "第二章 發展"
        )
        self.assertEqual(following["volume_title"], "第一卷 風起")

        # 必须同时包含章节标题和正文；位置和正文非法时不会修改数据。
        title_only = self.post(
            f"/api/books/{book['id']}/chapters/{inserted['idx']}/insert",
            {"position": "after", "text": "第十二章 只有标题"},
        )
        self.assertEqual(title_only.status_code, 400, title_only.text)
        empty = self.post(
            f"/api/books/{book['id']}/chapters/{inserted['idx']}/insert",
            {"position": "after", "text": "   "},
        )
        self.assertEqual(empty.status_code, 400, empty.text)
        bad_position = self.post(
            f"/api/books/{book['id']}/chapters/{inserted['idx']}/insert",
            {"position": "middle", "text": "第十二章 正文\n正文。"},
        )
        self.assertEqual(bad_position.status_code, 400, bad_position.text)
        unchanged = self.get(f"/api/books/{book['id']}/chapters").json()
        self.assertEqual(
            len(
                [
                    item
                    for item in unchanged["chapters"]
                    if item["kind"] != "volume"
                ]
            ),
            len(after_items),
        )

    def test_insert_chapter_before_uses_pasted_volume_and_keeps_neighbours(self) -> None:
        self._restart_environment(auto_translate=False)
        queued = self.post(
            "/api/crawl", {"url": f"{self.fixture.base_url}/read/9004/"}
        )
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book_title("卷章示例")
        listing = self.get(f"/api/books/{book['id']}/chapters").json()
        chapter_items = [
            item for item in listing["chapters"] if item["kind"] != "volume"
        ]
        anchor = next(
            item for item in chapter_items if item["title"] == "第二章 發展"
        )
        anchor_position = next(
            index
            for index, item in enumerate(chapter_items)
            if item["idx"] == anchor["idx"]
        )
        response = self.post(
            f"/api/books/{book['id']}/chapters/{anchor['idx']}/insert",
            {
                "position": "before",
                "text": (
                    "第二卷 雲湧\n"
                    "第一章 插入章\n\n"
                    "来自第二卷的插入正文。"
                ),
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        inserted = response.json()["inserted"][0]
        self.assertEqual(inserted["title"], "第一章 插入章")
        self.assertEqual(inserted["volume_title"], "第二卷 雲湧")

        after_listing = self.get(f"/api/books/{book['id']}/chapters").json()
        after_items = [
            item
            for item in after_listing["chapters"]
            if item["kind"] != "volume"
        ]
        self.assertEqual(after_items[anchor_position]["title"], "第一章 插入章")
        self.assertEqual(after_items[anchor_position]["volume_title"], "第二卷 雲湧")
        self.assertEqual(after_items[anchor_position + 1]["title"], "第二章 發展")
        self.assertEqual(
            after_items[anchor_position + 1]["volume_title"], "第一卷 風起"
        )
        first_chapter = next(
            item for item in after_items if item["title"] == "第一章 起始"
        )
        self.assertEqual(first_chapter["volume_title"], "第一卷 風起")
        second_volume_chapter = next(
            item for item in after_items if item["title"] == "第一章 再起"
        )
        self.assertEqual(second_volume_chapter["volume_title"], "第二卷 雲湧")

        # 粘贴里带一个书里没有的卷，应该新建卷关系；之后的原有章节不受影响。
        new_volume = self.post(
            f"/api/books/{book['id']}/chapters/{inserted['idx']}/insert",
            {
                "position": "after",
                "text": "第三卷 新卷\n第九章 新章标题\n\n新卷正文。",
            },
        )
        self.assertEqual(new_volume.status_code, 200, new_volume.text)
        new_inserted = new_volume.json()["inserted"][0]
        self.assertEqual(new_inserted["title"], "第九章 新章标题")
        self.assertEqual(new_inserted["volume_title"], "第三卷 新卷")
        final_listing = self.get(f"/api/books/{book['id']}/chapters").json()
        final_items = [
            item
            for item in final_listing["chapters"]
            if item["kind"] != "volume"
        ]
        self.assertEqual(
            next(
                item
                for item in final_items
                if item["title"] == "第二章 發展"
            )["volume_title"],
            "第一卷 風起",
        )

    def test_simplified_book_displays_simplified_titles(self) -> None:
        self._restart_environment(auto_translate=False)
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()

        before = self.get(f"/api/books/{book['id']}/chapters").json()
        first_before = next(
            item for item in before["chapters"] if item["idx"] == 1
        )
        self.assertIsNone(first_before["simplified_title"])
        detail_before = self.get(
            f"/api/books/{book['id']}/chapters/1"
        ).json()["chapter"]
        self.assertIsNone(detail_before["simplified_title"])

        conversion = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        simplified = self.wait_for_simplified(book["id"])
        self.assertEqual(simplified["simplified_status"], "done")

        listing = self.get(f"/api/books/{book['id']}/chapters").json()
        first = next(item for item in listing["chapters"] if item["idx"] == 1)
        self.assertEqual(first["title"], "第一章 初見")
        self.assertEqual(first["simplified_title"], "第一章 初见")
        self.assertIsNone(first["simplified_volume_title"])

        detail = self.get(f"/api/books/{book['id']}/chapters/1").json()
        self.assertEqual(detail["chapter"]["simplified_title"], "第一章 初见")
        self.assertEqual(
            detail["next"]["simplified_title"], "第二章 远行"
        )

    def test_downloads_include_noncompliant_and_skip_failed_chapters(self) -> None:
        self._restart_environment(fail_once={"20002"}, auto_translate=False)
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1002.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "partial")

        threshold = self.post(
            "/api/chapter-settings", {"noncompliant_word_threshold": 100000}
        )
        self.assertEqual(threshold.status_code, 200, threshold.text)
        listing = self.get(f"/api/books/{book['id']}/chapters").json()
        self.assertEqual(listing["noncompliant_count"], 2)
        self.assertEqual(listing["failed_count"], 1)

        original = self.get(
            f"/api/books/{book['id']}/download?format=original"
        )
        self.assertEqual(original.status_code, 200, original.text)
        text = original.content.decode("utf-8-sig")
        self.assertIn("第一章 雨夜", text)
        self.assertIn("第三章 天明", text)
        self.assertNotIn("第二章 燈火", text)
        self.assertNotIn("燈火在風裡輕輕搖晃", text)

        conversion = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        simplified = self.wait_for_simplified(book["id"])
        self.assertEqual(simplified["simplified_status"], "done")
        simplified_download = self.get(
            f"/api/books/{book['id']}/download?format=simplified"
        )
        self.assertEqual(simplified_download.status_code, 200, simplified_download.text)
        simplified_text = simplified_download.content.decode("utf-8-sig")
        self.assertIn("第一章 雨夜", simplified_text)
        self.assertIn("第三章 天明", simplified_text)
        self.assertNotIn("第二章 燈火", simplified_text)

        self.post("/api/chapter-settings", {"noncompliant_word_threshold": 1})
        listing = self.get(f"/api/books/{book['id']}/chapters").json()
        self.assertEqual(listing["noncompliant_count"], 0)
        plain_download = self.get(
            f"/api/books/{book['id']}/download?format=original"
        )
        plain_text = plain_download.content.decode("utf-8-sig")
        self.assertIn("第一章 雨夜", plain_text)
        self.assertIn("第三章 天明", plain_text)
        self.assertNotIn("第二章 燈火", plain_text)

    def test_download_omits_volume_heading_without_any_downloaded_chapter(self) -> None:
        self._restart_environment(auto_translate=False)
        queued = self.post(
            "/api/crawl", {"url": f"{self.fixture.base_url}/read/9004/"}
        )
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book_title("卷章示例")
        self.post("/api/chapter-settings", {"noncompliant_word_threshold": 100000})

        deleted = self.delete(f"/api/books/{book['id']}/chapters/8")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        download = self.get(
            f"/api/books/{book['id']}/download?format=original"
        )
        self.assertEqual(download.status_code, 200, download.text)
        text = download.content.decode("utf-8-sig")
        self.assertIn("第一卷 風起", text)
        self.assertNotIn("第二卷 雲湧", text)
        self.assertNotIn("第一章 再起", text)

    def test_chapter_detail_rejects_failed_chapter(self) -> None:
        self._restart_environment(fail_once={"20002"})
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1002.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "partial")

        failed = self.get(f"/api/books/{book['id']}/chapters/2")
        self.assertEqual(failed.status_code, 409)
        self.assertIn("还没有下载正文", failed.json()["error"])

        first = self.get(f"/api/books/{book['id']}/chapters/1")
        self.assertEqual(first.status_code, 200, first.text)
        first_data = first.json()
        self.assertEqual(first_data["downloaded_count"], 2)
        self.assertEqual(first_data["downloaded_position"], 1)
        self.assertEqual(first_data["next"]["idx"], 3)

        third = self.get(f"/api/books/{book['id']}/chapters/3")
        self.assertEqual(third.status_code, 200, third.text)
        third_data = third.json()
        self.assertEqual(third_data["downloaded_position"], 2)
        self.assertEqual(third_data["prev"]["idx"], 1)
        self.assertIsNone(third_data["next"])

    def test_chapter_detail_returns_simplified_text_when_ready(self) -> None:
        self.service.auto_translate_on_complete = False
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "completed")

        before = self.get(f"/api/books/{book['id']}/chapters/1")
        self.assertEqual(before.status_code, 200, before.text)
        before_chapter = before.json()["chapter"]
        self.assertFalse(before_chapter["simplified_available"])
        self.assertIsNone(before_chapter["simplified_content"])
        self.assertIn("這是一段測試正文。", before_chapter["content"])

        conversion = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        simplified = self.wait_for_simplified(book["id"])
        self.assertEqual(simplified["simplified_status"], "done")
        # 简体正文也要按章落到数据库，不再只存在整本 TXT 里。
        self.assertGreaterEqual(
            self.service.db.count_simplified_contents(book["id"]), 1
        )
        self.assertIn(
            "这是一段测试正文",
            self.service.db.get_chapter_simplified_content(book["id"], 1) or "",
        )

        first = self.get(f"/api/books/{book['id']}/chapters/1")
        self.assertEqual(first.status_code, 200, first.text)
        chapter = first.json()["chapter"]
        self.assertTrue(chapter["simplified_available"])
        self.assertIn("這是一段測試正文。", chapter["content"])
        self.assertIn("这是一段测试正文。", chapter["simplified_content"])
        self.assertNotIn("第一章 初見", chapter["simplified_content"])
        self.assertFalse(
            any(
                line.startswith(" ")
                for line in chapter["simplified_content"].splitlines()
                if line
            )
        )
        self.assertGreater(first.json()["downloaded_count"], 0)

        last = self.get(f"/api/books/{book['id']}/chapters/3")
        self.assertEqual(last.status_code, 200, last.text)
        last_chapter = last.json()["chapter"]
        self.assertTrue(last_chapter["simplified_available"])
        self.assertTrue(last_chapter["simplified_content"].startswith("終章內容。"))
        self.assertIn("旅程在这裡結束。", last_chapter["simplified_content"])
        self.assertNotIn("旅程在這裡結束。", last_chapter["simplified_content"])

    def test_chapter_detail_only_exposes_simplified_for_converted_chapters(self) -> None:
        self._restart_environment(fail_once={"20002"})
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1002.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "partial")
        self.assertEqual(book["crawled_chapters"], 2)

        conversion = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        simplified = self.wait_for_simplified(book["id"])
        self.assertEqual(simplified["simplified_status"], "done")

        first = self.get(f"/api/books/{book['id']}/chapters/1")
        self.assertEqual(first.status_code, 200, first.text)
        first_chapter = first.json()["chapter"]
        self.assertTrue(first_chapter["simplified_available"])
        self.assertIn("他点亮", first_chapter["simplified_content"])
        self.assertNotIn("第一章 雨夜", first_chapter["simplified_content"])

        third = self.get(f"/api/books/{book['id']}/chapters/3")
        self.assertEqual(third.status_code, 200, third.text)
        third_chapter = third.json()["chapter"]
        self.assertTrue(third_chapter["simplified_available"])
        self.assertIn("他推开門", third_chapter["simplified_content"])
        self.assertNotIn("他推開門", third_chapter["simplified_content"])

        failed = self.get(f"/api/books/{book['id']}/chapters/2")
        self.assertEqual(failed.status_code, 409)

        replaced = self.post(
            f"/api/books/{book['id']}/chapters/1/replace",
            {"content": "手動修改後的正文。"},
        )
        self.assertEqual(replaced.status_code, 200, replaced.text)
        refreshed = self.get(f"/api/books/{book['id']}/chapters/1")
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        refreshed_chapter = refreshed.json()["chapter"]
        self.assertFalse(refreshed_chapter["simplified_available"])
        self.assertIsNone(refreshed_chapter["simplified_content"])
        self.assertEqual(refreshed_chapter["content"], "手動修改後的正文。")

    def test_split_simplified_chapters_falls_back_to_title_matching(self) -> None:
        chapters = [
            {"idx": 1, "title": "第一章 初見", "content": "第一段。"},
            {"idx": 2, "title": "第二章 遠行", "content": "第二段。"},
            {"idx": 3, "title": "終章", "content": "第三段。"},
        ]
        # 模拟转换接口改动了行数、导致缩进恢复失败的情况。
        text = (
            "第一章 初见\n第一段。\n\n第二段。\n"
            "第二章 远行\n第二段。\n"
            "终章\n第三段。\n"
        )
        blocks = self.service._split_simplified_chapters(text, chapters)
        self.assertEqual(blocks[1], "第一段。\n\n第二段。")
        self.assertEqual(blocks[2], "第二段。")
        self.assertEqual(blocks[3], "第三段。")

        legacy = (
            "《测试之书》\n作者：作者甲\n来源：http://example.test\n"
            + "=" * 60
            + "\n\n"
            + "第一章 初见\n\n    第一段。\n\n第二章 远行\n\n    第二段。\n"
        )
        legacy_blocks = self.service._split_simplified_chapters(legacy, chapters[:2])
        self.assertEqual(legacy_blocks[1], "第一段。")
        self.assertEqual(legacy_blocks[2], "第二段。")

    def test_split_simplified_chapters_does_not_mistake_volumes_for_mismatch(
        self,
    ) -> None:
        chapters = [
            {"idx": 1, "kind": "volume", "title": "第一卷", "crawled": True},
            {"idx": 2, "kind": "chapter", "title": "第一章", "crawled": True},
            {"idx": 3, "kind": "volume", "title": "第二卷", "crawled": True},
            {"idx": 4, "kind": "chapter", "title": "第二章", "crawled": True},
        ]
        text = (
            "第一卷\n第一章\n\n    正文一。\n"
            "第二卷\n第二章\n\n    正文二。\n"
        )
        # 顶头行数和「有正文的章节数」不一样（多了两条卷标题），但结构
        # 是对的：走按位置切分的快路径，不应逐行规范化标题。
        with patch(
            "ebook_crawler.service._normalize_chapter_heading",
            side_effect=AssertionError("不应走标题匹配的慢路径"),
        ):
            blocks = self.service._split_simplified_chapters(text, chapters)
        self.assertEqual(blocks[2], "正文一。")
        self.assertEqual(blocks[4], "正文二。")

    def test_replace_downloaded_chapter_from_big5_file_invalidates_simplified(self) -> None:
        self.service.auto_translate_on_complete = False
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
        self.assertIn(_indent_paragraphs(manual_text), text)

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
        self.assertNotIn("爬取章节", text)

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
        self.assertNotIn("爬取章节", text)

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
        self.assertNotIn("爬取章节", text)

    def test_update_check_without_new_chapters_keeps_simplified_version(self) -> None:
        self.service.auto_translate_on_complete = False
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
        paused_task = self._find_task(task["id"])
        self.assertEqual(paused_task["book_title"], book["title"])
        self.assertIn(f"《{book['title']}》已暂停", paused_task["message"])
        self.assertIn(f"已爬取 {before}/{book['total_chapters']} 章", paused_task["message"])

        resumed = self.post(f"/api/tasks/{task['id']}/resume")
        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.assertEqual(resumed.json()["task"]["status"], "queued")
        self.assertEqual(resumed.json()["task"]["book_title"], book["title"])
        completed = self.wait_for_book()
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["crawled_chapters"], 3)

    def test_running_crawl_task_reports_remaining_seconds(self) -> None:
        task = self.start_slow_crawl()

        def find_eta() -> dict | None:
            current = self._find_task(task["id"])
            if (
                current
                and current["status"] == "running"
                and current.get("eta_seconds") is not None
            ):
                return current
            return None

        current = self.wait_for(find_eta, timeout=5)
        self.assertIsInstance(current["eta_seconds"], int)
        self.assertGreaterEqual(current["eta_seconds"], 0)

        completed = self.wait_for_book()
        self.assertEqual(completed["status"], "completed")
        finished = self.service.db.get_task(task["id"])
        self.assertIsNone(self.service._public_task(finished)["eta_seconds"])

    def test_crawl_message_names_book_and_directory_position(self) -> None:
        self._stop_environment()
        original = BOOKS["1001"]
        BOOKS["1001"] = replace(
            original,
            chapters=(
                replace(original.chapters[0], title="第九十一章 初見"),
                replace(original.chapters[1], title="第九十九章 遠行"),
                replace(original.chapters[2], title="第一百二十章 終章"),
            ),
        )
        try:
            self._start_environment(request_delay=0.8)
            response = self.post(
                "/api/crawl", {"url": f"{self.book_url}/book/1001.html"}
            )
            self.assertEqual(response.status_code, 202, response.text)
            task_id = response.json()["task"]["id"]

            def find_current_task() -> dict | None:
                task = self._find_task(task_id)
                if task and "目录第 2 条" in task["message"]:
                    return task
                return None

            task = self.wait_for(find_current_task)
            self.assertEqual(task["book_title"], "測試之書")
            self.assertIn("《測試之書》", task["message"])
            self.assertIn("已爬取 1/3 章", task["message"])
            # 原站标题里的「第九十九章」和目录位置（第 2 条）不一致，提示要明确
            # 区分已爬取数量和目录序号，不能再把两者当成同一个章节号。
            self.assertIn("目录第 2 条：第九十九章 遠行", task["message"])
        finally:
            self._stop_environment()
            BOOKS["1001"] = original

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
        self.wait_for_book_title("雨夜手記")
        completed = self.dashboard()["tasks"]
        self.assertEqual(completed, [])
        self.assertEqual(
            self.service.db.get_task(queued_task["id"])["status"], "completed"
        )

    def test_convert_task_pause_then_resume(self) -> None:
        self._stop_environment()
        self._start_environment(
            translator=SlowTranslator(steps=30, delay=0.05), auto_translate=False
        )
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
        self._start_environment(
            translator=SlowTranslator(steps=30, delay=0.05), auto_translate=False
        )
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


class ConvertCheckpointTests(ApiTestBase):
    def _crawl_book(self) -> dict:
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        return self.wait_for_book()

    def _read_checkpoint(self, book_id: str) -> dict:
        return self.service.db.get_simplified_checkpoint(book_id)

    def test_failed_conversion_resumes_from_next_chapter(self) -> None:
        translator = ChapterFailingTranslator(fail_on_call=2)
        self._restart_environment(translator=translator, auto_translate=False)
        book = self._crawl_book()

        conversion = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        failed = self.wait_for_simplified(book["id"])
        self.assertEqual(failed["simplified_status"], "failed")
        self.assertIn("模拟转换中断", failed["simplified_error"])
        self.assertEqual(len(translator.calls), 2)
        self.assertTrue(translator.calls[0].startswith("第一章 初見"))
        self.assertTrue(translator.calls[1].startswith("第二章 遠行"))
        self.assertEqual(self._read_checkpoint(book["id"])["next_segment"], 1)
        self.assertGreater(failed["simplified_progress"], 0)

        retry = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(retry.status_code, 202, retry.text)
        done = self.wait_for_simplified(book["id"])
        self.assertEqual(done["simplified_status"], "done")
        self.assertTrue(done["has_simplified"])
        # 重试只转换第 2 章和终章，第 1 章不会再次送给翻译接口。
        self.assertEqual(len(translator.calls), 4)
        self.assertTrue(translator.calls[2].startswith("第二章 遠行"))
        self.assertTrue(translator.calls[3].startswith("終章"))
        self.assertNotIn(translator.calls[0], translator.calls[2:])

        self.assertIsNone(self._read_checkpoint(book["id"]))
        original = self.get(
            f"/api/books/{book['id']}/download?format=original"
        ).content.decode("utf-8-sig")
        simplified = self.get(
            f"/api/books/{book['id']}/download?format=simplified"
        ).content.decode("utf-8-sig")
        self.assertEqual(simplified, FakeTranslator().convert(original))
        chapter = self.get(f"/api/books/{book['id']}/chapters/1").json()["chapter"]
        self.assertFalse(chapter["is_simplified"])

    def test_stop_keeps_completed_chapters_and_retry_continues(self) -> None:
        translator = BlockingChapterTranslator(block_on_call=2)
        self._restart_environment(translator=translator, auto_translate=False)
        book = self._crawl_book()

        conversion = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        task_id = conversion.json()["task"]["id"]
        self.assertTrue(translator.started.wait(10))
        stopped = self.post(f"/api/tasks/{task_id}/stop")
        self.assertEqual(stopped.status_code, 200, stopped.text)
        self.assertEqual(stopped.json()["task"]["status"], "cancelled")
        translator.release.set()

        failed = self.wait_for_simplified(book["id"])
        self.assertEqual(failed["simplified_status"], "failed")
        self.assertIn("已完成", failed["simplified_error"])
        # 停止请求发生在第 2 章转换途中，当前章节处理完后已保存为断点。
        self.assertEqual(self._read_checkpoint(book["id"])["next_segment"], 2)

        retry = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(retry.status_code, 202, retry.text)
        done = self.wait_for_simplified(book["id"])
        self.assertEqual(done["simplified_status"], "done")
        self.assertEqual(len(translator.calls), 3)
        self.assertTrue(translator.calls[2].startswith("終章"))

    def test_checkpoint_survives_service_restart_recovery(self) -> None:
        translator = ChapterFailingTranslator(fail_on_call=2)
        self._restart_environment(translator=translator, auto_translate=False)
        book = self._crawl_book()
        conversion = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        task_id = conversion.json()["task"]["id"]
        failed = self.wait_for_simplified(book["id"])
        self.assertEqual(failed["simplified_status"], "failed")
        self.assertGreater(failed["simplified_progress"], 0)

        # 模拟服务重启时任务仍在运行：恢复逻辑应保留进度和断点，等用户重试。
        self.service.db.update_task(task_id, status="running")
        self.service.db.update_book(
            book["id"], simplified_status="converting", simplified_error=None
        )
        settings = self.service.settings
        self.service.shutdown(wait=True, timeout=5)
        self.service = LibraryService(settings, translator=translator, start_workers=True)

        recovered = self.service.db.get_book(book["id"])
        self.assertEqual(recovered["simplified_status"], "failed")
        self.assertGreater(recovered["simplified_progress"], 0)
        self.assertIn("重试转换", recovered["simplified_error"])

        retry = self.service.request_simplify(book["id"])
        self.assertEqual(retry["type"], "queued")
        done = self.wait_for(
            lambda: next(
                (
                    item
                    for item in self.service.dashboard()["books"]
                    if item["id"] == book["id"]
                    and item["simplified_status"] in ("done", "failed")
                ),
                None,
            )
        )
        self.assertEqual(done["simplified_status"], "done")
        self.assertEqual(len(translator.calls), 4)
        self.assertTrue(translator.calls[2].startswith("第二章 遠行"))

    def test_modified_chapter_invalidates_conversion_checkpoint(self) -> None:
        translator = ChapterFailingTranslator(fail_on_call=2)
        self._restart_environment(translator=translator, auto_translate=False)
        book = self._crawl_book()
        conversion = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        failed = self.wait_for_simplified(book["id"])
        self.assertEqual(failed["simplified_status"], "failed")
        self.assertIsNotNone(self._read_checkpoint(book["id"]))

        replaced = self.post(
            f"/api/books/{book['id']}/chapters/1/replace",
            {"content": "全新的第一章正文。"},
        )
        self.assertEqual(replaced.status_code, 200, replaced.text)
        self.assertIsNone(self._read_checkpoint(book["id"]))

        retry = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(retry.status_code, 202, retry.text)
        done = self.wait_for_simplified(book["id"])
        self.assertEqual(done["simplified_status"], "done")
        # 原文变化后断点失效，三章都会重新转换。
        self.assertEqual(len(translator.calls), 5)
        self.assertIn("全新的第一章正文", translator.calls[2])

    def test_uncommitted_partial_tail_is_ignored_on_resume(self) -> None:
        translator = ChapterFailingTranslator(fail_on_call=2)
        self._restart_environment(translator=translator, auto_translate=False)
        book = self._crawl_book()
        conversion = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        failed = self.wait_for_simplified(book["id"])
        self.assertEqual(failed["simplified_status"], "failed")

        # 模拟写完第 2 章正文、还没来得及更新断点元数据就异常退出。
        extra = FakeTranslator().convert(translator.calls[1])
        self.service.db.append_simplified_checkpoint_text(book["id"], extra)
        retry = self.post(f"/api/books/{book['id']}/simplify")
        self.assertEqual(retry.status_code, 202, retry.text)
        done = self.wait_for_simplified(book["id"])
        self.assertEqual(done["simplified_status"], "done")
        self.assertEqual(len(translator.calls), 4)
        self.assertEqual(translator.calls[2], translator.calls[1])
        original = self.get(
            f"/api/books/{book['id']}/download?format=original"
        ).content.decode("utf-8-sig")
        simplified = self.get(
            f"/api/books/{book['id']}/download?format=simplified"
        ).content.decode("utf-8-sig")
        self.assertEqual(simplified, FakeTranslator().convert(original))

    def test_render_book_segments_round_trips_rendered_text(self) -> None:
        chapters = [
            {"idx": 1, "title": "第一卷", "kind": "volume", "content": None},
            {
                "idx": 2,
                "title": " 第一章 初見 ",
                "content": "第一段。\n\n    已有縮進。\n單行換行。",
            },
            {"idx": 3, "title": "第二章", "content": None},
            {"idx": 4, "title": "第三章", "content": "  "},
            {"idx": 5, "title": "第四章", "content": "第二段。"},
        ]
        text = self.service._render_book_text({}, chapters)
        segments = self.service._render_book_segments(chapters)
        self.assertEqual("".join(segment for _, segment in segments), text)
        self.assertEqual([chapter["idx"] for chapter, _ in segments], [1, 2, 4, 5])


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


class AutoTranslateAndSerialStatusTests(ApiTestBase):
    def _add_simplified_fixture_book(self) -> None:
        from tests.fixture_site import IXDZS_BOOKS

        IXDZS_BOOKS["9005"] = {
            "id": "9005",
            "title": "简体之书",
            "author": "作者丁",
            "status": "已完结",
            "word_count": "1万字",
            "intro": "原文已经是简体中文的测试书。",
            "chapters": (
                (
                    "第一章 开始",
                    ("这是已经简体的正文，没有任何繁体字。", "故事从这里开始。"),
                ),
            ),
        }
        self.addCleanup(IXDZS_BOOKS.pop, "9005", None)

    def _add_simplified_title_edge_fixture_book(self) -> None:
        from tests.fixture_site import IXDZS_BOOKS

        paragraph = (
            "这是已经简体的中文正文，窗外下着雨，他翻开书页，故事从这里开始。"
        )
        IXDZS_BOOKS["9006"] = {
            "id": "9006",
            "title": "简体边界之书",
            "author": "作者己",
            "status": "已完结",
            "word_count": "2万字",
            "intro": "原文已经是简体，但有几个标题的字会被 tw2sp 词库改写。",
            "chapters": (
                ("第四百九十二章乾蓝珠", (paragraph * 4,)),
                ("第七百二十五章支援", (paragraph * 4,)),
                ("第一千四百九十三章九宫天乾符", (paragraph * 4,)),
                ("第四章 风起云涌", (paragraph * 4,)),
            ),
        }
        self.addCleanup(IXDZS_BOOKS.pop, "9006", None)

    def test_traditional_book_auto_starts_translation_after_crawl(self) -> None:
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "completed")
        self.assertFalse(book["original_simplified"])
        self.assertEqual(book["simplified_status"], "done")
        self.assertTrue(book["has_simplified"])

        tasks = [
            task
            for task in self.service.db.list_recent_tasks()
            if task["book_id"] == book["id"]
        ]
        self.assertEqual(sorted(task["kind"] for task in tasks), ["convert", "crawl"])
        self.assertTrue(all(task["status"] == "completed" for task in tasks))

        original = self.get(
            f"/api/books/{book['id']}/download?format=original"
        ).content.decode("utf-8-sig")
        simplified = self.get(
            f"/api/books/{book['id']}/download?format=simplified"
        ).content.decode("utf-8-sig")
        self.assertEqual(simplified, FakeTranslator().convert(original))

    def test_simplified_original_skips_translation_and_hides_original_download(self) -> None:
        self._add_simplified_fixture_book()
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/read/9005/"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "completed")
        self.assertTrue(book["original_simplified"])
        self.assertEqual(book["simplified_status"], "done")
        self.assertTrue(book["has_simplified"])
        self.assertIsNone(book["simplified_provider"])
        # 原文已经是简体时只保留原文，不在数据库里再存一份简体正文。
        self.assertEqual(
            self.service.db.count_simplified_contents(book["id"]), 0
        )
        self.assertFalse(
            any(
                task["kind"] == "convert"
                for task in self.service.db.list_recent_tasks()
            )
        )

        original = self.get(
            f"/api/books/{book['id']}/download?format=original"
        ).content.decode("utf-8-sig")
        simplified = self.get(
            f"/api/books/{book['id']}/download?format=simplified"
        ).content.decode("utf-8-sig")
        self.assertEqual(simplified, original)
        self.assertIn("这是已经简体的正文", simplified)
        chapter = self.get(f"/api/books/{book['id']}/chapters/1").json()["chapter"]
        self.assertTrue(chapter["is_simplified"])

        script = self.get("/static/app.js").text
        self.assertIn("original_simplified", script)
        self.assertIn("serial_status", script)
        page = self.get("/").text
        self.assertIn('id="serialStatusModal"', page)
        self.assertIn('id="serialStatusOptions"', page)

    def test_simplified_original_with_rewritten_titles_skips_translation(
        self,
    ) -> None:
        self._add_simplified_title_edge_fixture_book()
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/read/9006/"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["status"], "completed")
        self.assertTrue(book["original_simplified"])
        self.assertEqual(book["simplified_status"], "done")
        self.assertTrue(book["has_simplified"])
        tasks = [
            task["kind"]
            for task in self.service.db.list_recent_tasks()
            if task["book_id"] == book["id"]
        ]
        self.assertEqual(tasks, ["crawl"])

    def test_editing_original_simplified_book_rechecks_and_keeps_it_ready(
        self,
    ) -> None:
        self._add_simplified_fixture_book()
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/read/9005/"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertTrue(book["original_simplified"])

        replaced = self.post(
            f"/api/books/{book['id']}/chapters/1/replace",
            {"content": "改写的简体正文，仍然是简体中文。"},
        )
        self.assertEqual(replaced.status_code, 200, replaced.text)
        data = replaced.json()
        self.assertFalse(data["simplified_invalidated"])
        self.assertTrue(data["book"]["original_simplified"])
        self.assertEqual(data["book"]["simplified_status"], "done")
        self.assertTrue(data["book"]["has_simplified"])

        replaced = self.post(
            f"/api/books/{book['id']}/chapters/1/replace",
            {"content": "這是繁體正文，必須重新轉換。"},
        )
        self.assertEqual(replaced.status_code, 200, replaced.text)
        data = replaced.json()
        self.assertTrue(data["simplified_invalidated"])
        self.assertFalse(data["book"]["original_simplified"])
        self.assertEqual(data["book"]["simplified_status"], "none")
        self.assertFalse(data["book"]["has_simplified"])

    def test_b111_serial_status_from_detail_page(self) -> None:
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["serial_status"], "completed")

    def test_b111_serial_status_from_directory_page(self) -> None:
        queued = self.post(
            "/api/crawl", {"url": f"{self.book_url}/novel/1/1001/index.html"}
        )
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["serial_status"], "completed")
        self.assertIn("/book/1001.html", self.fixture.state.requests)

    def test_ixdzs_serial_status_is_saved(self) -> None:
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/read/9001/"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["serial_status"], "completed")

        queued = self.post("/api/crawl", {"url": f"{self.book_url}/read/9002/"})
        self.assertEqual(queued.status_code, 202, queued.text)
        second = self.wait_for_book_title("測試續篇")
        self.assertEqual(second["serial_status"], "ongoing")

    def test_hjwzw_serial_status_stays_unknown(self) -> None:
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/Book/1001"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["serial_status"], "unknown")

    def test_serial_status_can_be_edited_and_persists(self) -> None:
        queued = self.post("/api/crawl", {"url": f"{self.book_url}/book/1001.html"})
        self.assertEqual(queued.status_code, 202, queued.text)
        book = self.wait_for_book()
        self.assertEqual(book["serial_status"], "completed")

        updated = self.post(
            f"/api/books/{book['id']}/serial-status",
            {"serial_status": "ongoing"},
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["book"]["serial_status"], "ongoing")

        invalid = self.post(
            f"/api/books/{book['id']}/serial-status",
            {"serial_status": "not-a-status"},
        )
        self.assertEqual(invalid.status_code, 400)

        patch = self.session.patch(
            f"{self.base_url}/api/books/{book['id']}/serial_status",
            json={"serial_status": "未知"},
            timeout=10,
        )
        self.assertEqual(patch.status_code, 200, patch.text)
        self.assertEqual(patch.json()["book"]["serial_status"], "unknown")

        settings = self.service.settings
        self.service.shutdown(wait=True, timeout=5)
        self.service = LibraryService(settings, translator=FakeTranslator())
        persisted = next(
            item
            for item in self.service.dashboard()["books"]
            if item["id"] == book["id"]
        )
        self.assertEqual(persisted["serial_status"], "unknown")

    def test_browse_selection_status_hint_fills_missing_detail_status(self) -> None:
        from unittest.mock import patch

        from tests import fixture_site as fixture_module

        original_render_detail = fixture_module.render_detail

        def detail_without_status(book):
            html = original_render_detail(book)
            return html.replace("文章狀態：已完結", "")

        with patch.object(fixture_module, "render_detail", detail_without_status):
            queued = self.post(
                "/api/crawl",
                {
                    "urls": [f"{self.book_url}/book/1001.html"],
                    "statuses": {
                        f"{self.book_url}/book/1001.html": "連載中",
                    },
                },
            )
            self.assertEqual(queued.status_code, 202, queued.text)
            book = self.wait_for_book()
        self.assertEqual(book["serial_status"], "ongoing")


if __name__ == "__main__":
    unittest.main()
