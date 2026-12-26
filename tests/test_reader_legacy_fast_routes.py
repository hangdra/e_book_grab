"""Regression: old public reader/sync routes delegate to current snapshots."""
import json
import threading
import time
from unittest.mock import patch
from tests import test_reader_local_first as fixtures
from tests import test_local_reader_migration as migration_tests
from tests.test_service import ApiTestBase
from ebook_crawler import book_sync,canonical


class ReaderLegacyFastRoutes(fixtures.ReaderLocalFirstTests):
    test_local_lookup_ignores_wrong_historical_then_exact_current_after_update=None
    test_actual_chromium_click_auto_current_then_history_and_resume=None

    def test_old_routes_do_not_wait_for_writer_or_scan_whole_library(self):
        done=migration_tests.LocalReaderMigrationTest.launch(self);self.assertEqual(done["job"]["status"],"completed")
        shelf=self.admin.library;shelf.edition(self.work)
        held=threading.Event();release=threading.Event()
        def writer():
            with shelf.lock:held.set();release.wait(8)
        t=threading.Thread(target=writer,daemon=True);t.start();self.assertTrue(held.wait(2))
        try:
            with (patch.object(shelf,"get_book_raw",side_effect=AssertionError("legacy global read")),
                  patch.object(shelf,"get_book_public",side_effect=AssertionError("full-book stats forbidden")),
                  patch.object(shelf,"_scan_corpus_index",side_effect=AssertionError("directory scan forbidden")),
                  patch.object(shelf.clips,"refresh",side_effect=AssertionError("whole-library clip scan")),
                  patch.object(self.svc,"canonical_snapshot",side_effect=AssertionError("full-book parse forbidden"))):
                now=time.monotonic()
                r=self.session.get(self.entry+"/voices?with_indexes=1",timeout=2)
                self.assertEqual(r.status_code,200,r.text[:500]);data=r.json()
                self.assertEqual(data["stats_source"],"registered_index");voice=data["voices"][0]
                idx=self.session.get(self.entry+"/index.json",params={"voice":voice["key"]},timeout=2)
                self.assertEqual(idx.status_code,200,idx.text[:500])
                old=self.session.post(self.base_url+"/api/library/books/"+self.work+"/sentence-audio",
                    json=dict(chapter=1,position=2,revision=self.before["revision"],voice="v_test",speed=1,offline=True),timeout=2)
                self.assertEqual(old.status_code,200,old.text[:500]);clip=old.json();self.assertEqual(clip["end_ms"],480)
                res=self.session.get(self.base_url+clip["url"],headers={"Range":"bytes=0-63"},timeout=2)
                self.assertEqual(res.status_code,206)
                self.assertLess(time.monotonic()-now,2)
                print("old voices/index/sentence-audio/Range while writer held ms",round(1000*(time.monotonic()-now),1))
        finally:release.set();t.join(5)


class BookSyncReadSnapshotTests(ApiTestBase):
    def test_catalog_and_export_same_revision_under_lock_and_during_edit(self):
        snap=self.service.canonical_import("第一章 春\n    原始正文。\n第二章 秋\n    第二个章节。\n","同步快照测试",source="migration")
        work=snap["work_id"];self.admin_server.library.ensure_canonical_views()
        entered=threading.Event();release=threading.Event()
        def writer():
            with self.service._state_lock:entered.set();release.wait(8)
        t=threading.Thread(target=writer,daemon=True);t.start();self.assertTrue(entered.wait(2))
        try:
            # Exercise the real LAN handshake HTTP entry with a separate peer.
            peer=ApiTestBase();peer.setUp();self.addCleanup(peer.tearDown)
            r=self.session.post(self.base_url+"/api/sync/connect",json={"address":peer.base_url},timeout=2)
            self.assertEqual(r.status_code,200,r.text[:300]);self.assertEqual(r.json()["books"][0]["book_id"],snap["book_id"])
        finally:release.set();t.join(5)
        # Block after source snapshot read while a real concurrent commit
        # changes SQL text. Export sections and book identity must both come
        # from the old committed read transaction, not a subsequent revision.
        got=threading.Event();finish=threading.Event();result={};original=canonical._snapshot
        def wrapped(service,key,conn,**kwargs):
            value=original(service,key,conn,**kwargs)
            if threading.current_thread().name=="sync-read-fixture":got.set();finish.wait(5)
            return value
        def export():
            result["old"]=book_sync.export_book(self.admin_server,"crawler",work)
        with patch.object(canonical,"_snapshot",side_effect=wrapped):
            t=threading.Thread(target=export,name="sync-read-fixture",daemon=True);t.start();self.assertTrue(got.wait(3))
            try:
                changed=self.service.canonical_commit(work,snap["revision"],snap["text"].replace("原始正文","新的正文"))
                self.assertNotEqual(changed["book_md5"],snap["book_md5"])
            finally:finish.set();t.join(8)
        packet=result["old"]
        self.assertEqual(packet["book_id"],snap["book_id"]);self.assertIn("原始正文",packet["text"])
        self.assertTrue(any("原始正文" in s["content"] for s in packet["chapters"]))
        self.assertEqual(book_sync.export_book(self.admin_server,"crawler",work)["book_id"],changed["book_id"])
