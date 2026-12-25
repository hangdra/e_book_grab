"""Isolated HTTP UI contract: actual gateway and actual FastAPI worker, no model execution."""
from pathlib import Path
import base64
import os
import socket
import subprocess
import sys
import threading
import time
from unittest.mock import patch

from tests.test_service import ApiTestBase

class CanonicalHTTPUITest(ApiTestBase):
    def tearDown(self):
        if hasattr(self,"_stop_worker"):self._stop_worker()
        super().tearDown()

    def test_all_pages_same_current_book_and_old_content_pinned(self):
        self.service.auto_translate_on_complete=False
        root=Path(self.tempdir.name)/"tts"
        root.mkdir()
        repo=Path(__file__).resolve().parents[1]
        env={f"NOVEL_TTS_{key}":str(root/name) for key,name in
            {"DATA_DIR":"data","CACHE_DIR":"cache","TMP":"tmp","BACKUPS":"backups","EXPORTS":"exports"}.items()}
        env.update(NOVEL_TTS_ENGINE="mock",NOVEL_TTS_HOME=str(repo/"synthesis"))
        self.enterContext(patch.dict(os.environ,env))
        self.enterContext(patch.object(sys,"path",[str(repo/"synthesis"/"src"),*sys.path]))
        from novel_tts.services import library as lib
        self.enterContext(patch.object(lib,"_INDEX",None))
        self.enterContext(patch.object(lib,"_BOOK_CACHE",{}))
        self.enterContext(patch.object(lib,"_JOBS",{}))
        from novel_tts.api.app import app
        import uvicorn
        # Socket opened by this test only; use real HTTP requests, not in-process
        # ASGI mocks. Skip startup lifespan (Windows C: temp test path allowed),
        # no model loading, no user PID or production port touched.
        sock=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
        sock.bind(("127.0.0.1",0))
        worker=sock.getsockname()
        serving=uvicorn.Server(uvicorn.Config(app,log_level="error",lifespan="off"))
        thread=threading.Thread(target=lambda:serving.run(sockets=[sock]),daemon=True)
        thread.start()
        def stop_worker():
            serving.should_exit=True
            thread.join(10)
            sock.close()
        self._stop_worker=stop_worker
        for _ in range(100):
            if serving.started:break
            time.sleep(.03)
        self.assertTrue(serving.started)
        self.enterContext(patch.object(self.admin_server.local_speech,"proxy_target",return_value=worker))
        def get(path):
            r=self.session.get(self.base_url+path,timeout=15)
            self.assertTrue(200<=r.status_code<300,(path,r.status_code,r.text[:800]))
            return r.json()
        def post(path,body=None):
            r=self.session.post(self.base_url+path,json=body,timeout=15)
            self.assertTrue(200<=r.status_code<300,(path,r.status_code,r.text[:800]))
            return r.json()
        def rows(work,expected):
            dashboard=get("/api/dashboard")["books"]
            shelf=get("/api/library/books")["books"]
            manage=get("/api/library/state")["books"]
            batch=get("/api/v1/reader/books")["books"]
            ids=set()
            for listing in [dashboard,shelf,manage,batch]:
                matches=[x for x in listing if (x.get("work_id") or x.get("canonical_ref") or x.get("id"))==work]
                self.assertEqual(len(matches),1,listing)
                row=matches[0]
                self.assertEqual(row.get("book_md5") or row.get("md5") or row.get("identity",{}).get("book_md5"),expected)
                ids.add(row.get("book_id") or row.get("tts_book_id"))
            self.assertEqual(len(ids),1);self.assertNotIn(None,ids)
            return batch[0]
        text='第一章 测试\n    甲说。乙答。\n\n第二章 雨落\n    丙问。'
        raw=base64.b64encode(text.encode()).decode()
        result=post("/api/library/upload",{"filename":"test.txt","file_base64":raw,"title":"synthetic"})
        work=result["book"]["id"]
        edition=get("/api/library/books/"+work+"/edition")
        original=edition["book_md5"]
        before=rows(work,original)
        self.assertFalse(before["registered"])
        # All actual pages are served by the isolated gateway.
        for path,needle in [("/","/static/app.js"),("/manage","/api/library/state"),("/reader","getPrefetchedAudio"),("/tts/batch","ensureCanonicalRegistered")]:
            r=self.session.get(self.base_url+path,timeout=15)
            self.assertEqual(r.status_code,200,(path,r.status_code))
            self.assertIn(needle,r.text)
        query="/api/v1/reader/import?canonical_ref="+work+"&expected_md5="+original+"&expected_book_id="+before["book_id"]
        r=self.session.post(self.base_url+query,data=b"",headers={"content-type":"application/octet-stream"},timeout=15)
        self.assertEqual(r.status_code,200,r.text[:800]);old=r.json()["book_id"]
        self.assertTrue(rows(work,original)["registered"])
        # Plan and record a simulated QC failure from old snapshot; never invoke audio generation.
        from novel_tts.assets.model import VoiceAsset
        job,ctx=lib._prepare_book_job(old,None,VoiceAsset("v_test","test","preset",engine_hint="mock"),1.,False,"mock",lib.reader_profile())
        chapter=ctx["meta"]["chapters"]["0"];sentences=chapter["sentences"]
        context=dict(book_id=old,variant=job["variant_id"],meta=ctx["meta"],job={"task_id":"ui-old-job"})
        lib._record_group_failure((context,0,0,0,sentences,chapter),
            dict(sentence_index=0,part_index=0,text=sentences[0],reason="duration_too_long"),"ui-old-batch")
        new=post("/api/library/books/"+work+"/sentence",{
            "revision":edition["revision"],"chapter":0,"position":0,"old":sentences[0],"text":"甲问。","action":"replace"})
        self.assertEqual(new["work_id"],work)
        self.assertNotEqual(new["book_md5"],original)
        self.assertFalse(rows(work,new["book_md5"])["registered"])
        old_edit=self.session.post(self.base_url+"/api/library/books/"+work+"/sentence",json={
            "revision":edition["revision"],"chapter":0,"position":0,"old":sentences[0],"text":"stale","action":"replace"},timeout=15)
        self.assertEqual(old_edit.status_code,409,old_edit.text[:500])
        old_workbench=self.session.post(self.base_url+"/api/books/"+work+"/chapters/1/replace",json={
            "expected_revision":edition["revision"],"content":"stale"},timeout=15)
        self.assertEqual(old_workbench.status_code,409,old_workbench.text[:500])
        self.assertEqual(get("/api/library/books/"+work+"/edition")["book_md5"],new["book_md5"])
        self.assertEqual(get("/api/v1/reader/books/"+old+"/status")["book_md5"],original)
        self.assertEqual(ctx["job"]["book_id"],old)
        # Stale registration must refuse to silently switch.
        stale=self.session.post(self.base_url+query,data=b"",headers={"content-type":"application/octet-stream"},timeout=15)
        self.assertEqual(stale.status_code,409,stale.text[:800])
        records=get("/api/v1/reader/batch/failures?book_id="+old+"&status=unresolved")["items"]
        self.assertEqual(len(records),1)
        self.assertEqual(records[0]["book_id"],old)
        # Current edit, using workbench text tool, visible on all four pages.
        req={"book_ids":[work],"pattern":"甲问。","replacement":"甲回答。"}
        found=post("/api/text/find",req)["results"][0]
        post("/api/text/replace",dict(req,confirm=True,revision=found["revision"]))
        final=get("/api/library/books/"+work+"/edition")
        self.assertNotEqual(final["book_md5"],new["book_md5"])
        rows(work,final["book_md5"])
        self.assertEqual(len(self.service.db.list_books()),1)
        if os.environ.get("EBOOK_TEST_HEADLESS_UI")=="1":
            chrome=Path(os.environ.get("ProgramFiles","C:/Program Files"))/"Google/Chrome/Application/chrome.exe"
            if not chrome.is_file():
                chrome=Path(os.environ.get("ProgramFiles(x86)","C:/Program Files (x86)"))/"Microsoft/Edge/Application/msedge.exe"
            self.assertTrue(chrome.is_file(),"headless browser not installed")
            # Browser may only read this test gateway. No user's profile, GPU,
            # extensions or normal background networking; no real library.
            for index,path in enumerate(["/#library","/manage","/reader?book="+work,"/tts/batch"]):
                profile=Path(self.tempdir.name)/("browser-profile-"+str(index))
                result=subprocess.run([str(chrome),"--headless=new","--disable-gpu",
                    "--disable-background-networking","--disable-extensions","--no-first-run",
                    "--no-default-browser-check","--disable-sync","--disable-component-update",
                    "--hide-scrollbars","--user-data-dir="+str(profile),"--virtual-time-budget=8000",
                    "--dump-dom",self.base_url+path],capture_output=True,timeout=45)
                dom=result.stdout.decode("utf8",errors="replace")
                self.assertEqual(result.returncode,0,(path,result.stderr.decode(errors="replace")[-500:]))
                self.assertTrue(final["book_id"] in dom,path+" rendered content ID missing")
                self.assertTrue(final["book_md5"] in dom,path+" rendered MD5 missing")
        self.assertEqual(get("/api/v1/reader/books/"+old+"/status")["book_md5"],original)
