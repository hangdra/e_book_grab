"""Remote split contract upgrade: exact source, real HTTP entry, no real TTS or data."""
import hashlib,json,tempfile,threading,time,unittest
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from unittest.mock import patch
from ebook_crawler.config import Settings
from ebook_crawler.service import LibraryService
from reader_app.shelf import Shelf
from reader_app import bookid,split_contract
from synthesis.src.novel_tts.services import identity

class RemoteSplitUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()));self.svc=LibraryService(Settings(data_dir=self.root,web_dir=self.root),start_workers=False);self.addCleanup(self.svc.shutdown)
        self.before=self.svc.canonical_import("第一章 春\n    春风到了。测试句。\n第二章 夏\n    蝉鸣。下雨了。\n","test",source="migration")
        self.shelf=Shelf(self.root/"reader",canonical_service=self.svc);self.work=self.before["work_id"];self.book=self.shelf.get_book_raw(self.work)
        text=self.before["text"];reg=bookid.parse_book_identity(text)["chapters"]
        for row in reg:row["sentences"]=["".join(row["sentences"])];row["md5"]=bookid.chapter_md5(row["sentences"])
        c=identity.book_id_contract();c["splitter_version"]+=1;md5=identity.book_md5({str(r["index"]):r for r in reg})
        self.remote=dict(version=1,id_version=2,book_id=identity.book_id_from_md5(md5,**c),book_md5=md5,book_id_contract=c,source_sha256=hashlib.sha256(text.encode()).hexdigest(),revision="a"*64,work_id="remote",chapters=reg)

    def test_upgrade_noop_bookmark_source_edit_invalidation(self):
        old_audio=self.shelf.resolve_audio(self.book);old_audio.mkdir(parents=True);(old_audio/"index.json").write_text(json.dumps(dict(book_md5=self.before["book_md5"],book_id=self.before["book_id"],chapters=[dict(index=0,chunks=[])])))
        old=bookid.chapter_sentences(self.before["chapters"][0]);self.shelf.merge_bookmarks(dict(book_id=self.work,bookmarks=[dict(id="b1",chapter=0,sentence=1,text=old[1],createdAt="2026-12-01T00:00:00Z")]));self.shelf.set_progress(dict(book_id=self.work,chapter=1,frac=.4))
        self.assertTrue(self.shelf.adopt_remote_split(self.book,self.remote));snap=self.svc.canonical_snapshot(self.work);self.assertEqual(snap["book_id"],self.remote["book_id"]);self.assertEqual(snap["text"],self.before["text"]);self.assertEqual(self.svc.canonical_list()[0]["book_md5"],self.remote["book_md5"])
        self.assertEqual(self.shelf.edition(self.work)["chapters"][0]["sentence_lines"],[self.remote["chapters"][0]["sentences"]]);self.assertEqual(self.shelf.book_content_identity(self.shelf.get_book_raw(self.work))["book_id_candidate"],self.remote["book_id"])
        self.assertNotEqual(self.shelf.resolve_audio(self.shelf.get_book_raw(self.work)),old_audio);self.assertTrue((old_audio/"index.json").exists())
        marks=self.shelf.list_bookmarks("lib:"+self.work)["bookmarks"];self.assertEqual(marks[0]["sentence"],0);self.assertEqual(marks[0]["text"],self.remote["chapters"][0]["sentences"][0]);self.assertEqual(self.shelf.list_progress()["items"]["lib:"+self.work]["chapter"],1)
        self.assertFalse(self.shelf.adopt_remote_split(self.shelf.get_book_raw(self.work),self.remote));self.assertEqual(len(self.svc.canonical_list()),1)
        edited=self.svc.canonical_commit(self.work,snap["revision"],snap["text"].replace("春风","秋风"));self.assertFalse(edited.get("remote_split"));self.assertNotEqual(edited["book_id"],self.remote["book_id"])
        with self.assertRaises(Exception):self.shelf.adopt_remote_split(self.shelf.get_book_raw(self.work),self.remote)

    def test_http_download_entry_uses_new_geometry(self):
        remote=self.remote;bid=remote["book_id"];status=dict(book_id=bid,book_md5=remote["book_md5"],md5=remote["book_md5"],id_version=2,book_id_contract=remote["book_id_contract"],name="test",canonical=True,complete=True,registered=True,voice_id="v_test",voice_name="Test",done_chapters=2,total_chapters=2,chapters=[dict(index=r["index"],title=r["title"],md5=r["md5"],chunks_done=1,chunks_total=1,ready=True) for r in remote["chapters"]])
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path=self.path.split("?",1)[0]
                if path=="/api/v1/reader/books":data={"books":[status]}
                elif path.endswith("/status"):data=status
                elif path.endswith("/split-contract"):data=remote
                else:self.send_error(404);return
                raw=json.dumps(data).encode();self.send_response(200);self.send_header("Content-Type","application/json");self.send_header("Content-Length",str(len(raw)));self.end_headers();self.wfile.write(raw)
            def log_message(self,*args):pass
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start();self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        sid=self.shelf.add_service(dict(name="remote",url=f"http://127.0.0.1:{server.server_port}"))["service"]["id"]
        calls=[]
        def observed(*args,**kwargs):calls.append(kwargs["expected_chapter_md5"]);return dict(downloaded_chunks=0,skipped=True)
        with patch.object(self.shelf,"_sync_one_chapter",side_effect=observed):
            job=self.shelf.start_readaloud_sync(self.work,dict(service_id=sid,remote_book_id=bid,mode="missing",chapters=[0,1]))["job"]
            for _ in range(100):
                state=self.shelf.get_sync_job(self.work,job["id"])["job"]
                if state["status"] not in ("running","queued"):break
                time.sleep(.02)
        self.assertEqual(state["status"],"done",state);self.assertEqual(calls,[r["md5"] for r in remote["chapters"]]);self.assertEqual(self.svc.canonical_snapshot(self.work)["book_id"],bid)

    def test_actual_producer_endpoint_contract(self):
        try:
            from fastapi import FastAPI
            from fastapi.testclient import TestClient
        except ImportError:self.skipTest("optional TTS HTTP runtime unavailable")
        from novel_tts.api.reader import router
        from novel_tts.services import library as lib
        from unittest.mock import patch
        raw=self.before["text"].encode("utf8");remote=self.remote
        meta=dict(id=remote["book_id"],content_id=remote["book_id"],id_version=2,book_id_contract=remote["book_id_contract"],md5=remote["book_md5"],canonical_ref="remote",canonical_revision=remote["revision"],canonical_content_sha256=remote["source_sha256"],chapters={str(c["index"]):c for c in remote["chapters"]})
        app=FastAPI();app.include_router(router)
        with patch.object(lib,"_read_book",return_value=meta),patch.object(lib,"_atomic_write_json",side_effect=AssertionError("metadata GET must not write")):
            with TestClient(app) as client:
                response=client.get("/api/v1/reader/books/"+remote["book_id"]+"/split-contract")
                self.assertEqual(response.status_code,200,response.text);proof=split_contract.validate(raw,response.json());self.assertEqual(proof["book_id"],remote["book_id"])

    def test_manage_directory_uses_pinned_remote_contract_not_local_default(self):
        from reader_app.manage_catalog import directory,details
        self.assertTrue(self.shelf.adopt_remote_split(self.book,self.remote))
        self.shelf._canonical_rows={}
        with patch.object(self.svc,"canonical_snapshot",side_effect=AssertionError("reparsed verified remote geometry")):
            row=directory(self.shelf)["books"][0]
            self.assertEqual(row["book_id"],self.remote["book_id"]);self.assertFalse(row["identity_pending"])
            self.assertEqual(row["book_id_contract"],self.remote["book_id_contract"])
            ready=details(self.shelf,[self.work])["books"][0]
            import time
            deadline=time.monotonic()+5
            while ready["detail_state"] in ("queued","running") and time.monotonic()<deadline:
                time.sleep(.04);ready=details(self.shelf,[self.work],poll=True)["books"][0]
            self.assertEqual(ready["book_id"],self.remote["book_id"]);self.assertEqual(ready["detail_state"],"ready")
            self.assertEqual(ready["identity"]["sentences"],2)

    def test_invalid_contract_rejected(self):
        bad=json.loads(json.dumps(self.remote));bad["chapters"][0]["sentences"][0]=bad["chapters"][0]["sentences"][0][:-1]
        with self.assertRaises(ValueError):split_contract.validate(self.before["text"].encode(),bad)
        self.assertEqual(self.svc.canonical_snapshot(self.work)["book_id"],self.before["book_id"])
