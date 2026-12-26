"""Real isolated migrated/old scope UI and current download planning."""
import copy
import json
import subprocess
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

import requests
from tests import test_local_reader_migration as migration_fixture
from reader_app import stats_cache,voices_catalog


class ManageAudioScopesTest(unittest.TestCase):
    def setUp(self):
        f=migration_fixture.LocalReaderMigrationTest("test_aac_old_geometry_and_exact_current_refs")
        f.setUp();self.addCleanup(f.tearDown);self.f=f;self.lib=f.admin.library
        self.af,self.mp,self.old=f.fixture();self.base=f.base+"/api/library/books/"+f.work
        self.svc_id=self.lib.add_service(dict(name="隔离语料服务",url="http://127.0.0.1:9999",is_default=True))["service"]["id"]

    def get(self,path):
        r=requests.get(self.base+path,timeout=8);self.assertEqual(r.status_code,200,r.text[:300]);return r.json()
    def local(self):
        d=self.get("/readaloud/directory");url="/readaloud/local-matrix?geometry="+d["geometry_token"]
        m=self.get(url+"&refresh=1");deadline=time.monotonic()+15
        while m["detail_state"] in ("queued","running") and time.monotonic()<deadline:
            time.sleep(.05);m=self.get(url)
        self.assertEqual(m["detail_state"],"ready");return m

    def migrate(self):
        r=self.f.launch();self.assertEqual(r["job"]["status"],"completed",r)
        return next((self.f.root_audio/"voices").iterdir())

    def remote_lookup(self,complete=True):
        i=self.f.snap["identity"];chapter=i["chapters"][0];vid="v_test-s0100"
        cell=dict(book_id=self.f.snap["book_id"],variant_id=vid,voice_id="v_test",voice_name="旧音色",chunks_done=1,chunks_total=1,ready=True,chapter_index=0)
        row=dict(index=0,title=chapter["title"],md5=chapter["md5"],voices=[cell] if complete else [])
        return dict(query={"matched_by":["book_md5"]},book=dict(book_id=self.f.snap["book_id"],md5=i["book_md5"],name="语料迁移测试",file_md5=i["file_md5"],text_md5=i["text_md5"]),books=[],voices=[cell] if complete else [],chapters=[row])

    def mocked_remote(self,complete=True):
        from contextlib import ExitStack
        stack=ExitStack()
        stack.enter_context(patch.object(self.lib,"_remote_book_by_md5",return_value=self.remote_lookup(complete)))
        stack.enter_context(patch.object(self.lib,"_remote_chapters_by_md5s",return_value={"by_md5":{}}))
        stack.enter_context(patch.object(self.lib,"_remote_books",return_value=[]))
        stack.enter_context(patch.object(self.lib,"_remote_voice_catalog",return_value=[dict(voice_id="v_test",name="旧音色")]))
        return stack

    def test_old_only_mixed_post_update_and_exact_download_plan(self):
        before=self.local();self.assertTrue(before["local_stats_known"]);self.assertEqual(before["historical_scope_count"],1)
        self.assertEqual(before["chapters"][0]["local"],[])
        folder=self.migrate();current=self.local();self.assertTrue(current["local_stats_known"]);self.assertTrue(current["local_proof_ready"])
        self.assertFalse(current["all_scopes_known"]);self.assertEqual(current["historical_scope_count"],1)
        cell=current["chapters"][0]["local"][0];self.assertEqual((cell["covered_sentences"],cell["expected_sentences"],cell["complete"]),(2,3,False))
        # Exactly one remote chunk may contain all three sentences; the
        # two migrated single-sentence chunks must never be called complete.
        self.assertGreater(cell["chunks"],1)
        book=self.lib.get_book_raw(self.f.work)
        _,_,dest,_,key=self.lib._read_local_sync_index(book,voice_id="v_test",edition_md5=self.f.snap["book_md5"])
        self.assertNotEqual(dest,folder)
        self.assertTrue(key.startswith("voices/edition-"))
        # Simulate already cleaned old root only inside fixture. Native sync
        # must still isolate from the migrated same-MD5 first matching voice.
        history=self.get("/historical-audio/scopes")["scopes"][0]
        preview=self.get("/historical-audio/preview?scope_id="+history["scope_id"])
        r=requests.post(self.base+"/historical-audio/delete",json={"scope_id":history["scope_id"],"token":preview["token"],"confirm":True},timeout=8)
        self.assertEqual(r.status_code,200,r.text)
        self.assertTrue(folder.exists())
        _,_,same_dest,_,same_key=self.lib._read_local_sync_index(book,voice_id="v_test",edition_md5=self.f.snap["book_md5"])
        self.assertEqual((same_dest,same_key),(dest,key))
        g=self.get("/readaloud/directory")["geometry_token"];called=threading.Event()
        def no_actual_download(jobid):called.set()
        with self.mocked_remote(),patch.object(self.lib,"_run_voices_sync",side_effect=no_actual_download):
            r=requests.post(self.base+"/readaloud/voices/sync",json=dict(service_id=self.svc_id,modal_geometry=g,download_only=True,voices=[dict(voice_id="v_test",chapters=[0])]),timeout=8)
            self.assertEqual(r.status_code,202,r.text);self.assertTrue(called.wait(3));job=self.lib.sync_jobs[r.json()["job"]["id"]]
            self.assertEqual(job["voices"][0]["tasks"][0]["expected_chunks"],1);self.assertFalse(job["needs_synth"])
            job["status"]="done"
        # Current chapter deletion remains exact and works after old cleanup.
        after=self.local();self.assertEqual(after["chapters"][0]["local"][0]["covered_sentences"],2)
        r=requests.post(self.base+"/readaloud/delete",json=dict(modal_geometry=after["geometry_token"],chapters=[0],voices=[dict(key=cell["key"])]),timeout=8)
        self.assertEqual(r.status_code,200,r.text);self.assertEqual(r.json()["deleted"]["chapters"],1)

    def test_chromium_old_scope_then_partial_current_scope(self):
        from tests.test_batch_progress_layout import CDP
        from tests.manage_cdp import chromium,connect
        browser=chromium()
        if not browser:self.skipTest("Chromium unavailable")
        old=self.local();self.assertTrue(old["local_stats_known"]);self.assertEqual(old["historical_scope_count"],1)
        folder=self.migrate();m=self.local();self.assertEqual(m["chapters"][0]["local"][0]["covered_sentences"],2)
        profile=self.f.root/"scope-chrome";proc=None
        with self.mocked_remote(False),patch.object(self.f.admin.local_speech,"proxy_target",return_value=None):
            try:
                proc=subprocess.Popen([browser,"--headless=new","--disable-gpu","--disable-background-networking","--no-first-run","--no-default-browser-check","--disable-extensions","--no-proxy-server","--mute-audio","--user-data-dir="+str(profile),"--remote-debugging-port=0","about:blank"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                f=profile/"DevToolsActivePort";deadline=time.monotonic()+10
                while not f.exists() and time.monotonic()<deadline:time.sleep(.05)
                port=f.read_text().splitlines()[0];op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
                tab=next(v for v in json.load(op.open("http://127.0.0.1:"+port+"/json/list",timeout=5)) if v["type"]=="page")
                with connect(tab["webSocketDebuggerUrl"],proxy=None) as ws:
                    c=CDP(ws);c.call("Runtime.enable");c.call("Page.enable");c.call("Page.navigate",url=self.f.base+"/manage")
                    c.until("!!document.querySelector('.book-card [data-act=view-audio]')")
                    c.js("document.querySelector('.book-card [data-act=view-audio]').click()")
                    c.until("document.querySelector('#voicesChapterData').textContent.includes('2 / 3 句')&&!!document.querySelector('#voicesChapterData button:not(:disabled)')")
                    c.js("document.querySelector('[data-voices-tab=voice]').click()")
                    c.until("document.querySelector('#voicesNote').textContent.includes('服务端语料已核验')")
                    c.js("document.querySelector('#voicesList input[data-voice-id=v_test]').click();document.querySelector('#voicesAllChapters').click()")
                    c.until("!document.querySelector('#btnVoicesStart').disabled&&document.querySelector('#btnVoicesStart').textContent==='合成并下载'")
                    self.assertTrue(c.js("document.querySelector('#btnVoicesDownloadOnly').disabled"))
                    self.assertFalse(c.js("document.querySelector('#btnVoicesDelete').disabled"))
                    c.js("document.querySelector('[data-voices-tab=history]').click()")
                    c.until("!!document.querySelector('#voicesHistoryList button[data-history-scope]:not(:disabled)')&&document.querySelector('#voicesHistoryList').textContent.includes('历史分句版本')")
                    # Click real preview+confirm but explicitly cancel. No
                    # actual delete is triggered by the browser.
                    c.js("window._confirmText='';window.confirm=t=>{window._confirmText=t;return false;};document.querySelector('#voicesHistoryList button[data-history-scope]').click()")
                    c.until("window._confirmText.includes('共享资产保留：2')&&window._confirmText.includes('只移除本旧范围')")
                    self.assertTrue((self.f.root_audio/"index.json").exists());self.assertTrue(folder.exists())
                    c.js("document.querySelector('[data-voices-tab=chapter]').click()")
                    c.until("document.querySelector('#voicesChapterData').textContent.includes('2 / 3 句')")
                    self.assertFalse(c.errors,c.errors)
            finally:
                if proc:proc.terminate();proc.wait(10);time.sleep(.2)
        print("Mixed migrated 2/3 sentence coverage, independent current deletion/synthesis and historical preview in real Chromium",flush=True)

    def test_same_raw_different_split_modal_preview_and_explicit_commit(self):
        import hashlib
        from reader_app import bookid
        from synthesis.src.novel_tts.services import identity
        old=self.f.svc.canonical_snapshot(self.f.work);raw=old["text"].encode("utf8")
        chapters=bookid.parse_book_identity(old["text"])["chapters"]
        for row in chapters:
            row["sentences"]=["".join(row["sentences"])]
            row["md5"]=bookid.chapter_md5(row["sentences"])
        # The contract may not join across separate paragraphs/line breaks;
        # use a fresh canonical same-line fixture with immutable raw source.
        new=self.f.svc.canonical_import("第一章 测试\n    春风来了。秋雨停了。\n","同原文分句测试")
        work=new["work_id"];self.base=self.f.base+"/api/library/books/"+work
        old=self.f.svc.canonical_snapshot(work);raw=old["text"].encode("utf8")
        chapters=bookid.parse_book_identity(old["text"])["chapters"]
        for row in chapters:
            row["sentences"]=["".join(row["sentences"])]
            row["md5"]=bookid.chapter_md5(row["sentences"])
        c=identity.book_id_contract();c["splitter_version"]+=1
        md5=identity.book_md5({str(r["index"]):r for r in chapters});bid=identity.book_id_from_md5(md5,**c)
        self.assertNotEqual(md5,old["book_md5"])
        remote=dict(version=1,id_version=2,book_id=bid,book_md5=md5,book_id_contract=c,source_sha256=hashlib.sha256(raw).hexdigest(),revision="a"*64,work_id="remote",chapters=chapters)
        ci=chapters[0];cell=dict(book_id=bid,variant_id="v_test-s0100",voice_id="v_test",voice_name="旧音色",chunks_done=1,chunks_total=1,ready=True,chapter_index=0)
        lookup=dict(query={"matched_by":["file_md5"]},book=dict(book_id=bid,md5=md5,name="同原文分句测试",file_md5=old["identity"]["file_md5"],text_md5=old["identity"]["text_md5"]),books=[],voices=[cell],chapters=[dict(index=0,title=ci["title"],md5=ci["md5"],voices=[cell])])
        status=dict(book_id=bid,book_md5=md5,md5=md5,id_version=2)
        local=self.local();g=local["geometry_token"];path="/readaloud/remote-matrix?geometry="+g+"&service_id="+self.svc_id
        def remote_result():
            m=self.get(path+"&refresh=1");deadline=time.monotonic()+10
            while m["detail_state"] in ("queued","running") and time.monotonic()<deadline:
                time.sleep(.05);m=self.get(path)
            self.assertEqual(m["detail_state"],"ready",m);return m["data"]
        called=threading.Event()
        with patch.object(self.lib,"_remote_book_by_md5",return_value=lookup),patch.object(self.lib,"_remote_chapters_by_md5s",return_value={"by_md5":{}}),patch.object(self.lib,"_remote_books",return_value=[]),patch.object(self.lib,"_remote_voice_catalog",return_value=[dict(voice_id="v_test",name="旧音色")]),patch.object(self.lib,"_remote_split_contract",return_value=remote),patch.object(self.lib,"_tts_get_json",return_value=status),patch.object(self.lib,"_run_voices_sync",side_effect=lambda jid:called.set()):
            preview=remote_result();proof=preview["remote"]["split_upgrade"]
            self.assertTrue(proof["available"],proof)
            row=preview["chapters"][0];self.assertFalse(row["remote"]["matched"]);self.assertTrue(row["remote"]["upgrade_match"])
            self.assertEqual(row["remote"]["target_md5"],ci["md5"]);self.assertEqual(row["voices"][0]["chunks_done"],1)
            self.assertEqual(self.f.svc.canonical_snapshot(work)["book_id"],old["book_id"])
            body=dict(service_id=self.svc_id,modal_geometry=g,download_only=True,remote_upgrade=proof,voices=[dict(voice_id="v_test",chapters=[0])])
            r=requests.post(self.base+"/readaloud/voices/sync",json=body,timeout=8);self.assertEqual(r.status_code,409,r.text)
            with patch.object(self.lib,"_remote_split_contract",return_value=dict(remote,revision="b"*64)):
                r=requests.post(self.base+"/readaloud/voices/sync",json=dict(body,confirm_upgrade=True),timeout=8);self.assertEqual(r.status_code,409,r.text)
            self.assertEqual(self.f.svc.canonical_snapshot(work)["book_id"],old["book_id"])
            r=requests.post(self.base+"/readaloud/voices/sync",json=dict(body,confirm_upgrade=True),timeout=8)
            self.assertEqual(r.status_code,202,r.text);self.assertTrue(called.wait(3));job=self.lib.sync_jobs[r.json()["job"]["id"]]
            self.assertEqual(job["voices"][0]["tasks"][0]["md5"],ci["md5"]);self.assertEqual(job["pinned_book_id"],bid);job["status"]="done"
            committed=self.f.svc.canonical_snapshot(work);self.assertEqual(committed["book_id"],bid);self.assertEqual(committed["text"].encode(),raw)
