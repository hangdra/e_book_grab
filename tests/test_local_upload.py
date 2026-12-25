from __future__ import annotations

import base64
import os
import unittest
from unittest.mock import patch

from ebook_crawler.errors import ParseError
from ebook_crawler.parser import parse_uploaded_txt
from tests.test_service import ApiTestBase


class UploadedTxtParserTests(unittest.TestCase):
    def test_splits_common_chapter_headings(self) -> None:
        text = (
            "第一章 初見\n"
            "第一段正文。\n"
            "\n"
            "第二段正文。\n"
            "\n"
            "第二章 再會\n"
            "第二章正文。\n"
        )
        chapters = parse_uploaded_txt(text)
        self.assertEqual([item.title for item in chapters], ["第一章 初見", "第二章 再會"])
        self.assertEqual(chapters[0].content, "第一段正文。\n\n第二段正文。")
        self.assertEqual(chapters[1].content, "第二章正文。")
        self.assertEqual([item.index for item in chapters], [1, 2])
        self.assertTrue(all(item.kind == "chapter" for item in chapters))

    def test_recognises_volume_and_special_titles(self) -> None:
        text = (
            "第一卷 風起\n"
            "楔子\n"
            "很久以前。\n"
            "第一章 初見\n"
            "正文。\n"
            "番外一 後日談\n"
            "番外正文。\n"
        )
        chapters = parse_uploaded_txt(text)
        self.assertEqual(
            [(item.kind, item.title) for item in chapters],
            [
                ("volume", "第一卷 風起"),
                ("chapter", "楔子"),
                ("chapter", "第一章 初見"),
                ("chapter", "番外一 後日談"),
            ],
        )
        self.assertEqual(chapters[0].content, "")
        self.assertEqual(chapters[1].content, "很久以前。")

    def test_keeps_text_before_first_chapter_as_preface(self) -> None:
        text = "《某書》\n作者：某人\n\n第一章 開始\n正文。\n"
        chapters = parse_uploaded_txt(text)
        self.assertEqual([item.title for item in chapters], ["前言", "第一章 開始"])
        self.assertEqual(chapters[0].content, "《某書》\n\n作者：某人")

    def test_prose_lines_ending_with_punctuation_are_not_headings(self) -> None:
        text = "第一章 開始\n第一章 他走了。\n第二章 結束\n结束。\n"
        chapters = parse_uploaded_txt(text)
        self.assertEqual([item.title for item in chapters], ["第一章 開始", "第二章 結束"])
        self.assertIn("第一章 他走了。", chapters[0].content)

    def test_book_without_headings_is_chunked_into_parts(self) -> None:
        paragraphs = [f"第{i}段：" + "正文內容" * 200 for i in range(40)]
        text = "\n\n".join(paragraphs)
        chapters = parse_uploaded_txt(text)
        self.assertGreater(len(chapters), 1)
        self.assertEqual(chapters[0].title, "第1部分")
        joined = "".join(item.content for item in chapters)
        for paragraph in paragraphs:
            self.assertIn(paragraph, joined)

    def test_short_book_without_headings_keeps_single_chapter(self) -> None:
        chapters = parse_uploaded_txt("只寫了一段正文，沒有章節標題。")
        self.assertEqual(len(chapters), 1)
        self.assertEqual(chapters[0].title, "正文")

    def test_ixdzs_marker_txt_still_uses_ixdzs_parser(self) -> None:
        text = (
            "------章节内容开始-------\n"
            "第一卷 風起\n"
            "第一章 初見\n"
            "    正文第一段。\n"
            "    正文第二段。\n"
            "=已完结=\n"
        )
        chapters = parse_uploaded_txt(text)
        self.assertEqual([item.kind for item in chapters], ["volume", "chapter"])
        self.assertEqual(chapters[1].title, "第一章 初見")
        self.assertIn("正文第一段。", chapters[1].content)

    def test_empty_text_raises_parse_error(self) -> None:
        with self.assertRaises(ParseError):
            parse_uploaded_txt("  \n\r\n ")


class LocalTxtUploadApiTests(ApiTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.service.auto_translate_on_complete = False

    def payload(self, text: str, *, filename: str = "上传测试.txt", **extra) -> dict:
        return {
            "filename": filename,
            "file_base64": base64.b64encode(text.encode("utf-8")).decode("ascii"),
            **extra,
        }

    def upload(self, text: str, *, filename: str = "上传测试.txt", **extra):
        return self.post("/api/library/upload", self.payload(text, filename=filename, **extra))

    def test_upload_txt_creates_completed_book(self) -> None:
        response = self.upload(
            "第一章 初見\n第一段正文。\n\n第二段正文。\n\n第二章 再會\n第二章正文。\n",
            title="上傳的書",
            author="某作者",
        )
        self.assertEqual(response.status_code, 201, response.text)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["chapter_count"], 2)
        book = data["book"]
        self.assertEqual(book["title"], "上傳的書")
        self.assertEqual(book["author"], "某作者")
        self.assertEqual(book["status"], "completed")
        self.assertEqual(book["total_chapters"], 2)
        self.assertEqual(book["crawled_chapters"], 2)
        self.assertGreater(book["word_count"], 0)
        self.assertTrue(book["is_local_upload"])

        dashboard = self.dashboard()
        self.assertEqual(dashboard["books"][0]["id"], book["id"])

        listing = self.get(f"/api/books/{book['id']}/chapters")
        self.assertEqual(listing.status_code, 200, listing.text)
        chapters = listing.json()["chapters"]
        self.assertEqual([item["title"] for item in chapters], ["第一章 初見", "第二章 再會"])
        self.assertTrue(all(item["crawled"] for item in chapters))

        detail = self.get(f"/api/books/{book['id']}/chapters/1").json()
        self.assertEqual(detail["chapter"]["content"], "第一段正文。\n\n第二段正文。")

        download = self.get(f"/api/books/{book['id']}/download?format=original")
        self.assertEqual(download.status_code, 200, download.text)
        text = download.content.decode("utf-8-sig")
        self.assertIn("第一章 初見", text)
        self.assertIn("第一段正文。", text)
        self.assertIn("第二章 再會", text)

    def test_batch_txt_upload_reuses_workbench_and_registers_its_export(self) -> None:
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from reader_app import bookid
        from synthesis.src.novel_tts.services import book_import, identity
        seen = []
        class Worker(BaseHTTPRequestHandler):
            def do_POST(worker):
                raw = worker.rfile.read(int(worker.headers["Content-Length"]))
                chapters = book_import.chapters_for_register(book_import.parse_book(raw.decode("utf8")))
                digest = identity.book_md5({str(row["index"]): {"sentences": row["sentences"]} for row in chapters})
                seen.append((worker.path, raw, digest))
                from urllib.parse import parse_qs,urlsplit
                proof=parse_qs(urlsplit(worker.path).query)
                output = json.dumps({"book_id": identity.book_id_from_md5(digest), "md5": digest,
                    "canonical_ref":proof["canonical_ref"][0],"canonical_revision":proof["canonical_revision"][0],
                    "id_version":2,"chapters":chapters}).encode()
                worker.send_response(200)
                worker.send_header("Content-Length", str(len(output)))
                worker.end_headers()
                worker.wfile.write(output)
            def log_message(self, *args):
                pass
        worker = ThreadingHTTPServer(("127.0.0.1", 0), Worker)
        thread = threading.Thread(target=worker.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(worker.server_close)
        self.addCleanup(worker.shutdown)
        raw = "第一章 初見\n正文一。\n\n第二章 再會\n正文二。\n".encode("utf-8")
        path = "/api/v1/reader/import?filename=some.txt"
        # Failed second stage leaves a workbench record, retry uses precisely it.
        with patch.object(self.admin_server.local_speech, "proxy_target", return_value=None):
            failed = self.session.post(self.base_url+path,data=raw,timeout=10)
        self.assertEqual(failed.status_code,503,failed.text)
        original = failed.json()["workbench_book_id"]
        self.assertTrue(failed.json()["workbench_saved"])
        with patch.object(self.admin_server.local_speech,"proxy_target",return_value=worker.server_address):
            one = self.session.post(self.base_url+path,data=raw,timeout=10)
            two = self.session.post(self.base_url+path,data=raw,timeout=10)
        self.assertEqual(one.status_code,200,one.text)
        self.assertEqual(two.status_code,200,two.text)
        self.assertEqual(one.json()["workbench_book_id"],original)
        self.assertEqual(two.json()["workbench_book_id"],original)
        self.assertTrue(two.json()["workbench_reused"])
        self.assertEqual(len(self.dashboard()["books"]),1)
        self.assertEqual(self.dashboard()["books"][0]["upload_source"],"IP上传")
        canonical=self.service.download_info(original,"original")[0].encode("utf8")
        self.assertEqual(seen[0][1],canonical)
        self.assertEqual(seen[1][1],canonical)
        self.assertEqual(one.json()["md5"],one.json()["workbench_book_md5"])
        self.assertEqual(one.json()["md5"],bookid.book_md5_for("",bookid.parse_book(canonical.decode())["chapters"]))

    def test_upload_defaults_title_to_filename(self) -> None:
        response = self.upload("第一章 開始\n正文。\n", filename="我的电子书.txt")
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["book"]["title"], "我的电子书")

    def test_upload_accepts_gbk_text(self) -> None:
        payload = {
            "filename": "gbk测试.txt",
            "file_base64": base64.b64encode("第一章 開始\n正文内容。\n".encode("gbk")).decode("ascii"),
        }
        response = self.post("/api/library/upload", payload)
        self.assertEqual(response.status_code, 201, response.text)
        book = response.json()["book"]
        detail = self.get(f"/api/books/{book['id']}/chapters/1").json()
        self.assertEqual(detail["chapter"]["content"], "正文内容。")

    def test_upload_without_chapter_headings_uses_fallback_chunks(self) -> None:
        text = "\n\n".join(f"第{i}段：" + "正文內容" * 200 for i in range(40))
        response = self.upload(text)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertGreater(response.json()["chapter_count"], 1)
        self.assertEqual(response.json()["book"]["status"], "completed")

    def test_upload_rejects_invalid_input(self) -> None:
        bad_name = self.upload("第一章 開始\n正文。\n", filename="book.pdf")
        self.assertEqual(bad_name.status_code, 400)
        self.assertIn("TXT", bad_name.json()["error"])

        empty = self.post(
            "/api/library/upload",
            {"filename": "empty.txt", "file_base64": ""},
        )
        self.assertEqual(empty.status_code, 400)

        bad_base64 = self.post(
            "/api/library/upload",
            {"filename": "bad.txt", "file_base64": "!!!not-base64!!!"},
        )
        self.assertEqual(bad_base64.status_code, 400)

        blank = self.upload("  \n\n  ")
        self.assertEqual(blank.status_code, 400)

        with patch("ebook_crawler.service._MAX_UPLOAD_TXT_BYTES", 100):
            too_big = self.upload("第一章 開始\n" + "正文。" * 100)
        self.assertEqual(too_big.status_code, 400)
        self.assertIn("过大", too_big.json()["error"])

    def test_uploaded_book_can_use_normal_simplify_flow(self) -> None:
        self.service.auto_translate_on_complete = True
        response = self.upload("第一章 測試\n這是測試正文。\n\n第二章 閱讀\n點擊閱讀。\n")
        self.assertEqual(response.status_code, 201, response.text)
        book_id = response.json()["book"]["id"]
        book = self.wait_for_simplified(book_id)
        self.assertEqual(book["simplified_status"], "done", book)
        download = self.get(f"/api/books/{book_id}/download?format=simplified")
        self.assertEqual(download.status_code, 200, download.text)
        text = download.content.decode("utf-8-sig")
        self.assertIn("测试", text)
        self.assertIn("阅读", text)

    def test_uploaded_book_cannot_resume_crawl(self) -> None:
        response = self.upload("第一章 開始\n正文。\n")
        self.assertEqual(response.status_code, 201, response.text)
        book_id = response.json()["book"]["id"]
        resumed = self.post(f"/api/books/{book_id}/resume", {})
        self.assertEqual(resumed.status_code, 409)
        self.assertIn("本地上传", resumed.json()["error"])

    def test_uploaded_book_chapters_can_be_replaced(self) -> None:
        response = self.upload("第一章 開始\n舊正文。\n")
        book_id = response.json()["book"]["id"]
        replaced = self.post(
            f"/api/books/{book_id}/chapters/1/replace",
            {"content": "替換後的新正文。"},
        )
        self.assertEqual(replaced.status_code, 200, replaced.text)
        detail = self.get(f"/api/books/{book_id}/chapters/1").json()
        self.assertEqual(detail["chapter"]["content"], "替換後的新正文。")
        download = self.get(f"/api/books/{book_id}/download?format=original")
        self.assertIn("替換後的新正文。", download.content.decode("utf-8-sig"))

    def test_uploaded_book_can_be_deleted(self) -> None:
        response = self.upload("第一章 開始\n正文。\n")
        book_id = response.json()["book"]["id"]
        deleted = self.delete(f"/api/books/{book_id}")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(self.dashboard()["books"], [])

    def test_frontend_exposes_upload_entry(self) -> None:
        page = self.get("/").text
        self.assertIn('id="uploadBookBtn"', page)
        self.assertIn('id="emptyUploadBtn"', page)
        self.assertIn('id="uploadModal"', page)
        self.assertIn('id="uploadForm"', page)
        self.assertIn('id="uploadFileInput"', page)
        self.assertIn("添加电子书", page)
        script = self.get("/static/app.js").text
        self.assertIn("/api/library/upload", script)
        self.assertIn("openUploadModal", script)
        self.assertIn("submitUploadForm", script)
        self.assertIn("is_local_upload", script)

    def test_upload_limit_is_50mb(self) -> None:
        from ebook_crawler import service as service_module

        self.assertEqual(service_module._MAX_UPLOAD_TXT_BYTES, 50 * 1024 * 1024)
        page = self.get("/").text
        self.assertIn("单个文件不超过 50 MB", page)
        script = self.get("/static/app.js").text
        self.assertIn("const UPLOAD_FILE_LIMIT = 50 * 1024 * 1024;", script)

    def test_chapter_detail_uses_metadata_only_and_db_simplified(self) -> None:
        response = self.upload("第一章 初見\n第一段。\n\n第二章 再會\n第二段。\n")
        book_id = response.json()["book"]["id"]
        # 简体正文只放在数据库里：章节阅读直接按章读取，不需要任何 TXT 文件。
        self.service.db.save_simplified_contents(
            book_id, {1: "第一段。", 2: "第二段。"}
        )
        self.service.db.save_simplified_titles(
            book_id, {1: "第一章 初见", 2: "第二章 再会"}
        )
        self.service.db.update_book(book_id, simplified_status="done")

        original_get_all = self.service.db.get_all_chapters
        calls: list[bool] = []

        def spy(book, *, include_content=True):
            calls.append(include_content)
            return original_get_all(book, include_content=include_content)

        with patch.object(
            self.service.db, "get_all_chapters", side_effect=spy
        ), patch.object(
            self.service,
            "_split_simplified_chapters",
            side_effect=AssertionError("不应再读整本简体 TXT"),
        ) as split:
            first = self.get(f"/api/books/{book_id}/chapters/1")
            self.assertEqual(first.status_code, 200, first.text)
            first_data = first.json()
            self.assertTrue(first_data["chapter"]["simplified_available"])
            self.assertEqual(first_data["chapter"]["content"], "第一段。")
            self.assertEqual(first_data["chapter"]["simplified_title"], "第一章 初见")
            self.assertEqual(first_data["next"]["simplified_title"], "第二章 再会")

            second = self.get(f"/api/books/{book_id}/chapters/2")
            self.assertEqual(second.status_code, 200, second.text)
            self.assertIn("第二段。", second.json()["chapter"]["simplified_content"])
            third = self.get(f"/api/books/{book_id}/chapters/1")
            self.assertEqual(third.status_code, 200, third.text)
            self.assertEqual(split.call_count, 0)

        self.assertTrue(calls)
        self.assertNotIn(True, calls)

        # 直接更新数据库里的简体正文后，下一次阅读立即拿到新内容。
        self.service.db.save_simplified_contents(book_id, {1: "第一段新版。"})
        refreshed = self.get(f"/api/books/{book_id}/chapters/1")
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.assertIn(
            "第一段新版。", refreshed.json()["chapter"]["simplified_content"]
        )


if __name__ == "__main__":
    unittest.main()
