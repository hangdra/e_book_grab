from unittest.mock import patch

from tests.test_service import ApiTestBase
from ebook_crawler.book_sync import export_book


class BookSyncTests(ApiTestBase):
    def test_handshake_guards(self):
        for address in (self.base_url, "8.8.8.8", "192.168.1.1/other", "file:///tmp"):
            self.assertEqual(self.post("/api/sync/connect", {"address": address}).status_code, 400)
        self.assertEqual(self.post("/api/sync/send").status_code, 409)
        self.assertEqual(self.post("/api/sync/receive").status_code, 409)

    @patch("ebook_crawler.server.AdminHandler._is_local_client", return_value=False)
    def test_remote_browser_can_send_when_lan_enabled(self, _local):
        target = ApiTestBase()
        target.setUp()
        self.addCleanup(target.tearDown)
        book = self.admin_server.library.publish("demo", "远端书籍", "第一章 远端正文。", "原版")
        payload = dict(address=target.base_url)
        self.assertEqual(self.post("/api/sync/connect", payload).status_code, 403)
        self.admin_server.lan_pages = True
        target.admin_server.lan_pages = True
        self.assertTrue(self.get("/static/sync.html").ok)
        response = self.post("/api/sync/connect", payload)
        self.assertTrue(response.ok, response.text)
        result = response.json()
        self.assertEqual(result["books"][0]["id"], book["id"])
        sent = self.post("/api/sync/send", dict(token=result["token"], kind="reader", id=book["id"]))
        self.assertTrue(sent.ok, sent.text)
        self.assertTrue(sent.json()["created"])
        received, = target.get("/api/library/books").json()["books"]
        self.assertEqual(received["name"], "远端书籍")

    def test_content_only(self):
        target = ApiTestBase()
        target.setUp()
        self.addCleanup(target.tearDown)
        shelf = self.admin_server.library
        text = "第一章 修订\n　　修订后的段落。\n"
        shelf.publish("source", "读本", text, "修订")
        target.admin_server.library.publish("other", "读本", "保留旧版。", "原版")
        db = self.service.db
        db.create_book(book_id="abc", title="预处理", author="作者", status="completed",
                       source_url="upload://abc", directory_url="upload://abc", complete_snapshot=True,
                       chapters=[dict(idx=1, kind="volume", title="第一卷"),
                                 dict(idx=2, title="第一章", content="　　清洗后的正文。")])
        response = self.post("/api/sync/connect", dict(address=target.base_url))
        self.assertTrue(response.ok, response.text)
        result = response.json()
        self.assertEqual(len(result["books"]), 2)
        for book in result["books"]:
            for created in (True, False):
                response = self.post("/api/sync/send", dict(token=result["token"], **book))
                self.assertTrue(response.ok, response.text)
                self.assertEqual(response.json()["created"], created)
        books = target.get("/api/library/books").json()["books"]
        self.assertEqual(len(books), 2)
        self.assertCountEqual([export_book(target.admin_server, "reader", b["id"])["text"]
                               for b in books], [text, "保留旧版。"])
        crawler, = target.service.db.list_books()
        self.assertEqual(crawler["crawled_chapters"], 1)
        self.assertEqual(export_book(self.admin_server, "crawler", "abc"),
                         export_book(target.admin_server, "crawler", crawler["id"]))
