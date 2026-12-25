"""Run with EBOOK_TEST_MOCK_TTS=1 and the optional synthesis environment installed."""
import base64
import os
from pathlib import Path
import json
import socket
import threading
import time
import unittest
from unittest.mock import patch

import requests

from ebook_crawler.config import Settings
from ebook_crawler.server import LibraryService, create_server
from tests.test_service import ApiTestBase


@unittest.skipUnless(os.environ.get("EBOOK_TEST_MOCK_TTS") == "1", "requires optional mock TTS environment")
class MockTtsRoundTrip(ApiTestBase):
    def setUp(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = patch.dict(os.environ, NOVEL_TTS_ENGINE="mock", NOVEL_TTS_READER_FORMAT="wav",
                         EBOOK_TTS_URL="", EBOOK_TTS_PROFILE="mock", EBOOK_TTS_DATA_DIR="",
                         EBOOK_TTS_LOCAL_PORT=str(port), EBOOK_TTS_LOCAL_HOST="127.0.0.1")
        env.start()
        self.addCleanup(env.stop)
        super().setUp()
        self.main = self.base_url + "/api/library"

    def api(self, url, body=None, status=None):
        response = self.session.request("GET" if body is None else "POST", url, json=body, timeout=30)
        if status:
            self.assertEqual(response.status_code, status, response.text[:500])
        else:
            self.assertTrue(response.ok, response.text[:500])
        return response.json()

    def wait_for_sync(self, base, job):
        for _ in range(240):
            state = self.api(base + "/readaloud/sync/status?job_id=" + job["id"])["job"]
            if state["status"] not in ("queued", "running", "stopping"):
                self.assertEqual(state["status"], "done", state)
                self.assertEqual(state["failed"], 0, state)
                return state
            time.sleep(.25)
        self.fail(f"Sync timeout: {state}")

    def register(self, admin):
        return self.api(admin + "/services", dict(name="占位", url=self.url, is_default=True))["service"]["id"]

    def start_mock(self):
        self.control = self.main + "/local-speech"
        self.url = self.api(self.control, {"action":"start"})["url"]
        for _ in range(150):
            try:
                if self.session.get(self.url + "/healthz", timeout=1).ok:
                    break
            except requests.RequestException:
                pass
            time.sleep(.2)
        else:
            self.fail("Mock worker failed to start")

    def assert_same_canonical_text(self,actual,expected):
        # Unified SQL renders canonical indentation/newlines. Preserve the
        # exact normalized paragraph characters, punctuation, headings and MD5.
        from reader_app import bookid
        def normalized(text):
            parsed=bookid.parse_book(text)
            return (parsed["volumes"],[(c["title"],c["vol"],
                    [line.strip() for line in c["text"].splitlines() if line.strip()],
                    bookid.chapter_sentences(c)) for c in parsed["chapters"]])
        self.assertEqual(normalized(actual),normalized(expected))
        self.assertEqual(bookid.parse_book_identity(actual)["summary"]["book_md5"],
                         bookid.parse_book_identity(expected)["summary"]["book_md5"])

    def test_ebook_only(self):
        self.start_mock()
        sid = self.register(self.main)
        shelf = self.admin_server.library
        text = "第一章 春天\n　　春风来了。阳光很好。\n第二章 夏天\n　　蝉鸣。下雨了。"
        key = shelf.publish("source", "四季", text, "原版")["id"]
        push = self.main + "/services/" + sid + "/push-ebook"
        self.assertTrue(self.api(push, dict(book_id=key))["imported"])
        with patch.object(shelf, "_tts_bytes", wraps=shelf._tts_bytes) as calls:
            self.assertFalse(self.api(push, dict(book_id=key))["imported"])
            self.assertEqual(calls.call_count, 1)
        remote = self.url + "/api/v1/reader"
        books = self.api(remote + "/books")["books"]
        self.assertEqual(len(books), 1)
        book = books[0]
        self.assertEqual(book["name"], "四季")
        self.assertEqual(book["work_id"], shelf.get_book_raw(key)["work_id"])
        self.assert_same_canonical_text(self.session.get(remote + "/books/" + book["book_id"] + "/ebook",
                                          timeout=10).content.decode(), text)
        self.assertFalse(self.api(remote + "/corpus")["books"])
        response = self.session.post(remote + "/ebook-sync/" + "0"*32,
                                     params={"name":"错误"}, data=text.encode(), timeout=10)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(len(self.api(remote + "/books")["books"]), 1)
        self.assertIn("reader",book["sources"])
        self.assertIn("本机阅读库", self.api(self.base_url + "/api/local-books/origins")[book["md5"]])
        upload = self.session.post(remote + "/import?filename=test.txt", data=text.encode(), timeout=10)
        self.assertTrue(upload.json()["reused"])
        updated = self.api(remote + "/books")["books"]
        self.assertEqual(len(updated), 1)
        self.assertIn("reader",updated[0]["sources"])
        self.assertIn(updated[0]["work_id"],[row["work_id"] for row in self.service.canonical_list()])
        url = remote + "/collection/" + book["book_id"]
        self.assertEqual(self.session.delete(url, params={"md5":"0"*32}, timeout=10).status_code, 409)
        response=self.session.delete(url,params={"md5":book["md5"]},timeout=10)
        self.assertIn(response.status_code,(200,404),response.text)
        # This deletes derived TTS collection data, never the authority book.
        self.assertEqual(len(self.api(remote+"/books")["books"]),1)
        self.assertEqual(self.service.canonical_snapshot(key)["book_md5"],book["md5"])
        self.assert_same_canonical_text(shelf.book_bytes(shelf.get_book_raw(key)).decode("utf8"),text)
        clean_id = self.service.import_txt_book("clean.txt", base64.b64encode(text.encode()).decode())["book"]["id"]
        original = self.service.download_info(clean_id, "original")[0]
        imported = self.session.post(remote + "/import?filename=clean.txt&origin=clean",
                                     data=original.encode(), timeout=10).json()
        self.assertTrue(imported.get("book_id"),imported)
        entry = self.api(remote + "/books")["books"][0]
        self.assertIn(entry["work_id"],[row["work_id"] for row in self.service.canonical_list()])
        response=self.session.delete(remote+"/collection/"+entry["book_id"],
                                      params={"md5":entry["md5"]},timeout=10)
        self.assertIn(response.status_code,(200,404),response.text)
        self.assert_same_canonical_text(self.service.download_info(clean_id,"original")[0],original)
        self.assertEqual(list(shelf.books_dir.glob("*.txt")),[])

    def test_round_trip(self):
        self.start_mock()
        voice = self.api(self.url + "/api/v1/voices")["voices"][0]["voice_id"]
        sid = self.register(self.main)
        self.assertTrue(self.api(self.main + "/services/" + sid + "/probe", {})["ok"])
        shelf = self.admin_server.library
        text = "第一卷 测试\n第一章 春天\n　　春风来了。阳光很好。我们出发。\n第二章 夏天\n　　蝉鸣。下雨了。"

        def synthesize(source, expected, existing=None):
            key = existing or shelf.publish("source", "四季", source, "原版")["id"]
            base = self.main + "/books/" + key
            action = base + "/readaloud/voices/sync"
            opts = dict(service_id=sid, engine="mock", format="wav",
                        voices=[dict(voice_id=voice, chapters=[0, 1])])
            plan = self.api(action, opts, 409)["needs_synth"]
            self.assertEqual(plan[0]["chapter_titles"], expected)
            job = self.api(action, dict(opts, confirm_synth=True))["job"]
            result = self.wait_for_sync(base, job)
            self.assertEqual(result["downloaded_chunks"], 1 if existing else 2)
            return self.api(self.main + "/services/" + sid + "/browse")["books"]

        rows = synthesize(text, ["第一章 春天", "第二章 夏天"])
        self.assertEqual(len(rows), 1)
        svc = LibraryService(Settings(data_dir=Path(self.tempdir.name)/"second", web_dir=Path("web").resolve()))
        server = create_server(svc, host="127.0.0.1", port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            origin = f"http://127.0.0.1:{server.server_port}"
            dst = origin + "/api/library"
            download = dst + "/services/" + self.register(dst) + "/browse/" + rows[0]["book_id"] + "/download-all"
            server.library.clips.refresh()
            result = self.api(download, {})
            self.assertFalse(result["reused"])
            target = dst + "/books/" + result["book"]["id"]
            self.assertTrue(result["job"]["download_only"])
            self.wait_for_sync(target, result["job"])
            self.assert_same_canonical_text(self.session.get(target + "/text", timeout=10).content.decode(),text)
            self.assertEqual(result["book"]["book_id"],rows[0]["book_id"])
            self.assertTrue(self.api(download, {})["reused"])

            def audio(position, offline=True, status=200):
                return self.api(target + "/sentence-audio", dict(
                    voice=voice, service=self.url, chapter=0, position=position,
                    revision=self.api(target + "/edition")["revision"], offline=offline), status)

            def change(old, new):
                self.api(target + "/sentence", dict(chapter=0, position=0, old=old, text=new,
                                                    revision=self.api(target + "/edition")["revision"]))

            original = audio(0)
            self.assertTrue(self.session.get(origin + original["url"], timeout=10).content.startswith(b"RIFF"))
            change("春风来了。", "春雨来了。")
            self.assertGreater(audio(1)["start_ms"], 0)
            audio(0, status=503)
            changed = audio(0, offline=False)
            self.assertNotEqual(changed["key"], original["key"])
            self.assertEqual(audio(0), changed)
            change("春雨来了。", "春风来了。")
            self.assertEqual(audio(0), original)
            server.narration.profile = "v1"
            audio(0, status=503)
            audio(0, offline=False, status=502)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            svc.shutdown(wait=True, timeout=5)

        key = rows[0]["local_book_id"]
        base = self.main + "/books/" + key
        self.api(base + "/sentence", dict(chapter=0, position=0, old="春风来了。", text="变冷了。",
                                           revision=self.api(base + "/edition")["revision"]))
        synthesize(text, ["第一章 春天"], existing=key)
        folder = shelf.resolve_audio(shelf.get_book_raw(key))
        updated = next(folder.glob("voices/edition-*/c0000-000.json"))
        data = json.loads(updated.read_text(encoding="utf8"))
        self.assertEqual(len(data["reusable_parts"]), 3)
        self.assertEqual(data["reused_parts"], 2)
        self.assertTrue((folder / "c0000-000.wav").exists())

        revised = "第一卷 测试\n第二章 夏天\n　　蝉鸣。下雨了。\n第三章 秋天\n　　秋风起了。"
        versions = synthesize(revised, ["第三章 秋天"])
        self.assertEqual(len({v["work_id"] for v in versions}),len(versions))
        self.assertEqual({v["work_id"] for v in versions},
                         {v["work_id"] for v in self.service.canonical_list()})
        # Old TTS identities remain historical derived assets, not duplicate
        # current books. Distinct explicitly imported bodies are not merged by title.
        self.assertGreaterEqual(len(versions),2)
        self.assertFalse(self.api(self.control, {"action":"block"})["running"])
