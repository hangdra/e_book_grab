"""Real isolated gateway and Chromium coverage for the manage data dialog."""
from pathlib import Path
import json
import os
import subprocess
import threading
import time
import urllib.request
from unittest.mock import patch

from tests.test_service import ApiTestBase
from reader_app.server import ApiError


class ManageCorpusLoadingTests(ApiTestBase):
    def _fixture_book(self,chapters=2):
        # Original synthetic text, no user corpus.
        text="\n\n".join(f"第{i+1}章 测试{i+1}\n    这段话仅用于测试。天气不错，大家回家。" for i in range(chapters))
        snap=self.service.canonical_import(text,"目录速度测试",source="sync")
        lib=self.admin_server.library
        lib.ensure_canonical_views()
        return lib,snap

    def _get(self,path):
        r=self.session.get(self.base_url+path,timeout=10)
        self.assertEqual(r.status_code,200,r.text[:1000]);return r.json()

    def test_actual_directory_revision_guard_and_full_matrix(self):
        lib,snap=self._fixture_book(100)
        key=snap["work_id"]
        book=lib.get_book_raw(key)
        tick=time.perf_counter();old,error=lib.identity_for_book(book)
        old_ms=(time.perf_counter()-tick)*1000
        self.assertFalse(error)
        route="/api/library/books/"+key+"/readaloud/"
        with (patch.object(self.service,"canonical_snapshot",side_effect=AssertionError("unexpected full book parse")),
              patch.object(lib,"_local_corpus_map",side_effect=AssertionError("directory scanned corpus")),
              patch.object(lib,"get_book_public",side_effect=AssertionError("directory scanned public audio")),
              patch.object(lib,"_remote_books",side_effect=AssertionError("directory called network"))):
            tick=time.perf_counter();directory=self._get(route+"directory")
            new_ms=(time.perf_counter()-tick)*1000
        self.assertTrue(directory["directory_only"])
        self.assertEqual(directory["identity"]["book_md5"],old["book_md5"])
        self.assertEqual(len(directory["chapters"]),100)
        self.assertEqual([r["md5"] for r in directory["chapters"]],[r["md5"] for r in old["chapters"]])
        print("manage isolated canonical old identity / new HTTP directory ms",round(old_ms,2),round(new_ms,2))
        with (patch.object(self.service,"canonical_snapshot",side_effect=AssertionError("matrix reparsed book")),
              patch.object(lib,"_service_raw",side_effect=ApiError(404,"isolated no remote"))):
            data=self._get(route+"corpora?refresh=1")
        self.assertEqual(data["identity"]["book_md5"],old["book_md5"])
        self.assertEqual(len(data["chapters"]),100)
        self.assertFalse(data["remote"]["available"])
        # A compact SQL header now supplies the new directory without
        # reparsing the entire book. Never accept the prior geometry.
        updated=self.service.canonical_commit(key,snap["revision"],snap["text"].replace("天气不错","天气阴沉",1))
        with patch.object(self.service,"canonical_snapshot",wraps=self.service.canonical_snapshot) as full:
            fresh=self._get(route+"directory")
            full.assert_not_called()
        self.assertNotEqual(fresh["geometry_token"],directory["geometry_token"])
        self.assertEqual(self.session.get(self.base_url+route+"local-matrix?geometry="+directory["geometry_token"],timeout=5).status_code,409)
        if fresh["directory_pending"]:
            self._get(route+"local-matrix?refresh=1")
            deadline=time.monotonic()+8
            while fresh["directory_pending"] and time.monotonic()<deadline:
                time.sleep(.05)
                fresh=self._get(route+"directory")
            self.assertFalse(fresh["directory_pending"],fresh.get("error"))
        self.assertEqual(fresh["identity"]["book_md5"],updated["book_md5"])
        self.assertNotEqual(fresh["identity"]["book_md5"],old["book_md5"])
        with patch.object(self.service,"canonical_snapshot",side_effect=AssertionError("new cached revision reparsed")):
            self.assertEqual(self._get(route+"directory")["identity"]["book_md5"],updated["book_md5"])

    def test_batch_audio_updates_tab(self):
        from tests.test_batch_progress_layout import CDP,BROWSER
        if not BROWSER:self.skipTest("Chromium not installed")
        from websockets.sync.client import connect
        from reader_app import audio_updates
        lib,snap=self._fixture_book()
        other=self.service.canonical_import("第1章 测试\n这是另一本测试书。","更新测试二",source="sync")
        lib.ensure_canonical_views()
        done=set()
        conflict=False
        for i in range(2):
            lib.add_service(dict(name=f"模拟服务{i}",url=f"http://127.0.0.1:{31002+i}",is_default=i==0))
        def fake(shelf,book,req):
            if req["action"]=="voices":
                return dict(voices=[dict(key="one",name="音色")])
            if req["action"]=="apply":
                self.assertEqual(len(req["items"]),1)
                done.add(book)
                return dict(updated=1)
            self.assertEqual(req["action"],"check")
            pack=req["service_id"] if conflict else "same"
            return dict(scope="test",items=[] if book in done else [dict(key=[0,0,0],pack=pack)])
        profile=Path(self.tempdir.name)/"updates-chromium"
        op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with (patch.object(audio_updates,"handle",side_effect=fake),
              patch.object(lib,"_tts_get_json",side_effect=ApiError(502,"fixture")),
              patch.object(lib,"_tts_post_json",side_effect=ApiError(502,"fixture"))):
            proc=subprocess.Popen([BROWSER,"--headless=new","--disable-gpu","--disable-background-networking",
                "--no-first-run","--no-default-browser-check","--disable-extensions","--no-proxy-server",
                "--mute-audio","--user-data-dir="+str(profile),"--remote-debugging-port=0","about:blank"],
                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                deadline=time.monotonic()+12
                while not (profile/"DevToolsActivePort").exists() and time.monotonic()<deadline:time.sleep(.05)
                port=(profile/"DevToolsActivePort").read_text().splitlines()[0]
                tab=next(v for v in json.load(op.open("http://127.0.0.1:"+port+"/json/list",timeout=5)) if v["type"]=="page")
                with connect(tab["webSocketDebuggerUrl"],proxy=None) as ws:
                    c=CDP(ws);c.call("Runtime.enable");c.call("Page.enable")
                    c.call("Page.navigate",url=self.base_url+"/manage#updates")
                    c.until("document.querySelectorAll('#bookUpdateList article').length===2 && !document.querySelector('#bookUpdateAll').disabled")
                    c.js("window.confirm=()=>true;document.querySelector('#bookUpdateAll').click()")
                    self.assertIn("2 本 · 2 片",c.js("document.querySelector('#bookUpdateApply').textContent"))
                    c.js("document.querySelector('#bookUpdateList input').click();document.querySelector('#bookUpdateApply').click()")
                    c.until("document.querySelectorAll('#bookUpdateList article').length===1 && !document.querySelector('#bookUpdateAll').disabled")
                    self.assertEqual(len(done),1)
                    c.js("document.querySelector('#bookUpdateAll').click();document.querySelector('#bookUpdateApply').click()")
                    c.until("!document.querySelector('#bookUpdateList article') && !document.querySelector('#bookUpdateCheck').disabled")
                    self.assertEqual(done,{snap["work_id"],other["work_id"]})
                    done.clear();conflict=True
                    c.js("document.querySelector('#bookUpdateCheck').click()")
                    c.until("document.querySelectorAll('#bookUpdateList select').length===2 && !document.querySelector('#bookUpdateCheck').disabled")
                    self.assertTrue(c.js("document.querySelector('#bookUpdateAll').disabled"))
                    c.js("const source=document.querySelector('#bookUpdateList select');source.selectedIndex=1;source.dispatchEvent(new Event('change'));document.querySelector('#bookUpdateAll').click()")
                    self.assertIn("1 本 · 1 片",c.js("document.querySelector('#bookUpdateApply').textContent"))
                    self.assertFalse(c.errors,c.errors)
            finally:
                proc.terminate();proc.wait(timeout=12)

    def test_actual_manage_chromium_directory_before_both_slow_requests(self):
        from tests.test_batch_progress_layout import CDP,BROWSER
        if not BROWSER:self.skipTest("Chromium not installed")
        from websockets.sync.client import connect
        lib,snap=self._fixture_book()
        key=snap["work_id"]
        active_gate=threading.Event();matrix_gate=threading.Event()
        active_entered=threading.Event();matrix_entered=threading.Event()
        arm=threading.Event()
        from reader_app import voices_catalog
        original=voices_catalog.local_matrix
        def active():
            if arm.is_set():
                active_entered.set()
                if not active_gate.wait(12):raise RuntimeError("active fixture timeout")
            return {"jobs":[]}
        def matrix(*args,**kwargs):
            matrix_entered.set()
            if not matrix_gate.wait(12):raise RuntimeError("matrix fixture timeout")
            return original(*args,**kwargs)
        profile=Path(self.tempdir.name)/"manage-chromium"
        op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with (patch.object(lib,"get_active_sync_job",side_effect=active),
              patch.object(voices_catalog,"local_matrix",side_effect=matrix),
              patch.object(lib,"_service_raw",side_effect=ApiError(404,"isolated no remote")),
              patch.object(lib,"_tts_get_json",side_effect=ApiError(502,"isolated no upstream")),
              patch.object(lib,"_tts_post_json",side_effect=ApiError(502,"isolated no upstream"))):
            proc=subprocess.Popen([BROWSER,"--headless=new","--disable-gpu","--disable-background-networking",
                "--no-first-run","--no-default-browser-check","--disable-extensions","--no-proxy-server",
                "--mute-audio","--user-data-dir="+str(profile),"--remote-debugging-port=0","about:blank"],
                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                deadline=time.monotonic()+12
                while not (profile/"DevToolsActivePort").exists() and time.monotonic()<deadline:time.sleep(.05)
                port=(profile/"DevToolsActivePort").read_text().splitlines()[0]
                tab=next(v for v in json.load(op.open("http://127.0.0.1:"+port+"/json/list",timeout=5)) if v["type"]=="page")
                with connect(tab["webSocketDebuggerUrl"],proxy=None) as ws:
                    c=CDP(ws);c.call("Runtime.enable");c.call("Page.enable")
                    c.call("Page.navigate",url=self.base_url+"/manage")
                    selector=f'article[data-id="{key}"] button[data-act="view-audio"]'
                    c.until("!!document.querySelector("+json.dumps(selector)+")")
                    arm.set();tick=time.perf_counter()
                    c.js("document.querySelector("+json.dumps(selector)+").click()")
                    c.until("document.querySelector('#voicesDialog').open===true")
                    c.until("document.querySelectorAll('#voicesChapterList [data-voices-chapter]').length===2")
                    self.assertTrue(active_entered.wait(2) and matrix_entered.wait(2))
                    self.assertTrue(c.js("document.querySelector('#btnVoicesStart').disabled && document.querySelector('#btnVoicesDelete').disabled"))
                    self.assertIn("本地语料待核验",c.js("document.querySelector('#voicesChapterList').innerText"))
                    self.assertNotIn("暂无朗读数据",c.js("document.querySelector('#voicesChapterList').innerText"))
                    print("manage real Chromium click→directory before delayed active + matrix ms",round((time.perf_counter()-tick)*1000,2))
                    c.js("document.querySelector('#voicesChapterList [data-voices-chapter=\"1\"]').click()")
                    self.assertIn("测试2",c.js("document.querySelector('#voicesChapterTitle').innerText"))
                    matrix_gate.set()
                    c.until("document.querySelector('#voicesChapterData').innerText.includes('这一章还没有本地朗读数据')")
                    self.assertIn("测试2",c.js("document.querySelector('#voicesChapterTitle').innerText"))
                    self.assertFalse(active_gate.is_set())
                    c.js("document.querySelector('#voicesDialog [data-close]').click()")
                    c.until("!document.querySelector('#voicesDialog').open")
                    active_gate.set()
                    self.assertFalse(c.errors,c.errors)
            finally:
                active_gate.set();matrix_gate.set();proc.terminate();proc.wait(timeout=12)
