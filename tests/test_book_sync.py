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
        book = self.admin_server.library.import_book_bytes("第一章 开头\n远端正文。\n".encode("utf8"),"远端书籍")["book"]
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
        shelf.import_book_bytes(text.encode("utf8"), "同步")
        target.admin_server.library.import_book_bytes("本地旧版。".encode("utf8"),"同步")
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
        self.assertEqual(len(books), 3)  # all canonical current books, including crawler
        source_reader=self.admin_server.library.get_book_raw(next(b["id"] for b in result["books"] if b["kind"]=="reader"))
        reader_digests=[export_book(target.admin_server,"reader",b["id"])["book_md5"] for b in books]
        self.assertIn(self.service.canonical_snapshot(source_reader["work_id"])["book_md5"],reader_digests)
        crawler=next(b for b in target.service.db.list_books() if b["title"]==self.service.db.get_book("abc")["title"])
        self.assertEqual(crawler["crawled_chapters"], 1)
        source=export_book(self.admin_server,"crawler","abc")
        target_copy=export_book(target.admin_server,"crawler",crawler["id"])
        self.assertEqual(source["book_md5"],target_copy["book_md5"])
        self.assertEqual(source["book_id"],target_copy["book_id"])
        self.assertEqual(source["text"],target_copy["text"])
        self.assertEqual([r["title"] for r in source["chapters"]],
                         [r["title"] for r in target_copy["chapters"]])
