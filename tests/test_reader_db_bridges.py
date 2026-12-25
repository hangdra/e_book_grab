"""DB-authoritative reader bridges through isolated HTTP and sync entry points."""
from pathlib import Path

from ebook_crawler.book_sync import export_book, receive
from ebook_crawler.local_books import _scan_origins
from tests.test_service import ApiTestBase


class ReaderDBBridgeTests(ApiTestBase):
    def test_db_reader_catalog_cache_and_open(self):
        shelf = self.admin_server.library
        text = "第一章 第一节\n这是供测试的第一句。\n第二句不同。\n"
        original = Path(self.tempdir.name) / "legacy.txt"
        original.write_bytes(text.encode("utf-8"))
        key = shelf.add_book({"name": "DB正文测试", "book_path": str(original)})["book"]["id"]
        # Ensure the imported legacy edition is present in the DB.
        shelf.edition(key)
        original.unlink()
        row = shelf.get_book_raw(key)
        identity = shelf.book_content_identity(row)
        authority=self.service.canonical_snapshot(row.get("canonical_ref") or row.get("work_id"))
        current_text=authority["text"]
        uid = "reader:" + key
        snapshots = []
        _scan_origins(self.admin_server, snapshots.append)
        self.assertEqual(snapshots[-1]["book_md5s"][uid], identity["book_md5"])
        response = self.get("/api/local-books")
        self.assertTrue(response.ok, response.text)
        self.assertIn(uid, [b["id"] for b in response.json()["books"]])
        opened = self.post("/api/local-books/open", {"id": uid, "target": "tts"})
        self.assertTrue(opened.ok, opened.text)
        self.assertEqual(opened.json()["text"], current_text)
        self.assertEqual(export_book(self.admin_server, "reader", key)["text"], current_text)
        self.assertFalse(original.exists())

    def test_sync_receive_no_persistent_txt_and_dedup(self):
        shelf = self.admin_server.library
        text = "第一章 测试\n独立同步正文。\n"
        before = set(shelf.books_dir.glob("*.txt"))
        payload = {"kind": "reader", "title": "同步DB", "text": text}
        self.assertTrue(receive(self.admin_server, payload))
        self.assertFalse(receive(self.admin_server, dict(payload, text=text.replace("\n", "\r\n"))))
        books = self.get("/api/library/books").json()["books"]
        self.assertEqual(len(books), 1)
        authority=self.service.canonical_snapshot(books[0]["work_id"])
        self.assertEqual(export_book(self.admin_server, "reader", books[0]["id"])["text"], authority["text"])
        self.assertEqual(set(shelf.books_dir.glob("*.txt")), before)

    def test_single_canonical_id_batch_reader_sync_revision(self):
        from unittest.mock import patch
        shelf=self.admin_server.library
        raw="第一章 开始\n一个测试段落。\n".encode("utf-8")
        first=shelf.import_book_bytes(raw,"统一正文")["book"]
        work=first["work_id"]
        current=self.service.canonical_snapshot(work)
        with patch.object(self.admin_server.local_speech,"proxy_target",return_value=None):
            upload=self.session.post(self.base_url+"/api/v1/reader/import?filename=repeat.txt",data=raw)
            self.assertEqual(upload.status_code,503,upload.text)
            self.assertEqual(upload.json()["work_id"],work)
            self.assertEqual(upload.json()["book_md5"],current["book_md5"])
            listed=self.get("/api/v1/reader/books").json()
            self.assertEqual(len(listed["books"]),1)
            self.assertEqual(listed["books"][0]["book_id"],current["book_id"])
            ebook=self.get("/api/v1/reader/books/"+current["book_id"]+"/ebook")
            self.assertTrue(ebook.ok,ebook.text)
            self.assertEqual(ebook.content,current["text"].encode("utf-8"))
            self.assertIsNone(listed["books"][0]["registered"])
            self.assertFalse(receive(self.admin_server,dict(kind="reader",title="统一正文",text=current["text"],book_md5=current["book_md5"])))
            new=self.service.canonical_commit(work,current["revision"],current["text"].replace("测试","新测试"))
            self.assertNotEqual(new["book_md5"],current["book_md5"])
            stale=self.session.post(self.base_url+"/api/v1/reader/import",params={"canonical_ref":work,"expected_md5":current["book_md5"]},data=b"")
            self.assertEqual(stale.status_code,409,stale.text)
            right=self.session.post(self.base_url+"/api/v1/reader/import",params={"canonical_ref":work,"expected_md5":new["book_md5"]},data=b"")
            self.assertEqual(right.status_code,503,right.text)
            self.assertEqual(right.json()["tts_book_id"],new["book_id"])
            self.assertEqual(self.service.canonical_snapshot(work)["book_md5"],new["book_md5"])
            after=self.get("/api/v1/reader/books").json()["books"]
            self.assertEqual(len(after),1)
            self.assertEqual(after[0]["book_id"],new["book_id"])

    def test_current_catalog_joins_worker_history_without_duplicate_current(self):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from unittest.mock import patch
        raw="第一章 测试\n第一句。\n"
        snap=self.service.canonical_import(raw,"当前")
        old_id=snap["book_id"]
        new=self.service.canonical_commit(snap["work_id"],snap["revision"],snap["text"].replace("第一句","新句"))
        rows=[{"book_id":old_id,"md5":snap["book_md5"],"name":"旧版"},
              {"book_id":new["book_id"],"md5":new["book_md5"],"variants":2,"name":"合成显示名","canonical_ref":new["work_id"],"canonical_revision":new["revision"],"id_version":2}]
        class Worker(BaseHTTPRequestHandler):
            def do_GET(worker):
                body=json.dumps({"books":rows},ensure_ascii=False).encode("utf-8")
                worker.send_response(200)
                worker.send_header("Content-Length",str(len(body)))
                worker.end_headers()
                worker.wfile.write(body)
            def log_message(self,*args):
                pass
        worker=ThreadingHTTPServer(("127.0.0.1",0),Worker)
        threading.Thread(target=worker.serve_forever,daemon=True).start()
        self.addCleanup(worker.server_close)
        self.addCleanup(worker.shutdown)
        with patch.object(self.admin_server.local_speech,"proxy_target",return_value=worker.server_address):
            data=self.get("/api/v1/reader/books").json()
            self.assertEqual(len(data["books"]),1)
            current=data["books"][0]
            self.assertEqual(current["book_id"],new["book_id"])
            self.assertEqual(current["canonical_ref"],snap["work_id"])
            self.assertTrue(current["registered"])
            self.assertEqual(current["variants"],2)
            self.assertEqual([r["book_id"] for r in data["historical_books"]],[old_id])
            rows[-1].pop("id_version")
            self.assertFalse(self.get("/api/v1/reader/books").json()["books"][0]["registered"])
            rows[-1]["id_version"]=2
            rows[-1]["canonical_revision"]="0"*64
            data=self.get("/api/v1/reader/books").json()
            self.assertFalse(data["books"][0]["registered"])
            self.assertTrue(data["books"][0]["legacy_registration"])
            rows.pop()
            data=self.get("/api/v1/reader/books").json()
            self.assertFalse(data["books"][0]["registered"])

    def test_versioned_wire_id_rejects_other_splitter_and_accepts_verified_legacy(self):
        from synthesis.src.novel_tts.services import identity
        from reader_app import bookid
        from ebook_crawler.errors import ApiError
        text="第一章 测试\n核对分句身份。\n"
        result=bookid.parse_book_identity(text)
        digest=result["summary"]["book_md5"]
        versioned=result["book_id"]
        self.assertEqual(versioned,identity.book_id_from_md5(digest))
        self.assertNotEqual(versioned,"bk_"+digest)
        self.assertNotEqual(versioned,identity.book_id_from_md5(digest,splitter_version=999))
        wire={"kind":"reader","title":"LAN版本","text":text,"book_md5":digest,
              "book_id":versioned,"id_version":2,"splitter_signature":identity.splitter_signature()}
        with self.assertRaises(ApiError):
            receive(self.admin_server,dict(wire,splitter_signature="other"))
        self.assertEqual(len(self.service.canonical_list()),0)
        with self.assertRaises(ApiError):
            receive(self.admin_server,dict(wire,book_id="bk_"+digest))
        self.assertEqual(len(self.service.canonical_list()),0)
        old={"kind":"reader","title":"LAN旧版","text":text,"book_md5":digest,
             "book_id":"bk_"+digest}
        self.assertTrue(receive(self.admin_server,old))
        saved=self.service.canonical_list()[0]
        self.assertEqual(saved["book_id"],versioned)
        self.assertFalse(receive(self.admin_server,wire))
        self.assertEqual(len(self.service.canonical_list()),1)
