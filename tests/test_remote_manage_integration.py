"""Real Reader HTTP + Chromium against a separate fake remote synthesis HTTP server.
All novels, compressed audio, databases and browser profile are disposable fixtures.
"""
import copy
import io
import sqlite3
import zipfile
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit, urlencode
from unittest.mock import patch
from types import SimpleNamespace

from tests.test_service import ApiTestBase
from reader_app import bookid


class RemoteManageIntegrationTests(ApiTestBase):
    def setUp(self):
        super().setUp()
        try:
            import numpy as np
            from novel_tts.services import library as lib, synth, pool_corpus, corpus_transfer, identity, asset_pool
            from novel_tts.platform import audio
        except ImportError as exc:
            self.skipTest(str(exc))
        if not audio.ffmpeg_available():
            self.skipTest("FFmpeg required for real Opus fixtures")
        self.np=np;self.asset_pool=asset_pool;self.audio=audio
        self.root=Path(self.tempdir.name)
        self.local=self.service.canonical_import("第一章 春\n    春风到了。树叶生长。小鸟飞来。花开了。\n第二章 夏\n    雨停了。蝉鸣起来。云散开了。阳光出现。\n","联调演示书",source="migration")
        self.work=self.local["work_id"];self.library=self.admin_server.library
        self.library.ensure_canonical_views()
        self.old_audio=self.library.resolve_audio(self.library.get_book_raw(self.work));self.old_audio.mkdir(parents=True,exist_ok=True)
        (self.old_audio/"index.json").write_text(json.dumps(dict(book_id=self.local["book_id"],book_md5=self.local["book_md5"],chapters=[])))
        raw=self.local["text"].encode()
        self.library.set_progress(dict(book_id=self.work,chapter=1,frac=.4))
        self.library.merge_bookmarks(dict(book_id=self.work,bookmarks=[dict(id="marker",chapter=0,sentence=1,text="树叶生长。",createdAt="2026-12-01T00:00:00Z")]))
        chapters=bookid.parse_book_identity(self.local["text"])["chapters"]
        for ch in chapters:
            src=ch["sentences"];ch["sentences"]=["".join(src[i:i+2]) for i in range(0,len(src),2)]
            ch["md5"]=bookid.chapter_md5(ch["sentences"])
        contract=identity.book_id_contract();contract["splitter_version"]+=1
        md5=identity.book_md5({str(r["index"]):r for r in chapters})
        self.bid=identity.book_id_from_md5(md5,**contract)
        self.contract=dict(version=1,id_version=2,book_id=self.bid,book_md5=md5,book_id_contract=contract,
              source_sha256=hashlib.sha256(raw).hexdigest(),revision="a"*64,work_id="remote-fixture",chapters=chapters)
        self.packages={};self.details={};self.lookups={};self.sample_counts={}
        index={"version":1,"books":{}}
        def generate(jobs,**kwargs):
            return [np.sin(np.arange(4800,dtype=np.float32)*.015*(1+sum(map(ord,t))%3))*.14 for t,_ in jobs]
        voice=synth.VoiceAsset("test","测试音色","preset")
        self.variant=lib.variant_id_for("test",1)
        with (patch.dict(os.environ,NOVEL_TTS_DATA_DIR=str(self.root/"remote"),NOVEL_TTS_CACHE_DIR=str(self.root/"remote-cache"),
                           NOVEL_TTS_TMP=str(self.root/"remote-tmp"),NOVEL_TTS_ENGINE="mock",NOVEL_TTS_SENTENCE_VARIANTS="1",NOVEL_TTS_SHARED_POOL="1"),
              patch.object(lib,"_load_index",return_value=index),patch.object(lib,"_save_index"),
              patch.object(synth,"_engine_for",return_value=SimpleNamespace(name="mock",synthesize_batch=generate)),
              patch.object(synth.quality,"check_audio",return_value=synth.quality.QualityReport()),patch.object(synth,"_slow_rate",return_value=None)):
            (self.root/"remote-tmp").mkdir()
            lib.register(self.bid,self.local["title"],chapters,total=len(chapters))
            lib._save_voices(self.bid,dict(version=2,default=self.variant,voices={self.variant:lib._variant_meta("test","测试音色",1,"mock",1)}))
            meta=lib._read_book(self.bid)
            for ch in chapters:
                ci=ch["index"];lines=ch["sentences"];results={}
                synth.synthesize_groups_streaming([[s] for s in lines],voice,auto_markup=False,
                    partial_dir=lib._variant_dir(self.bid,self.variant)/"partial",
                    group_keys=[(ci,i) for i in range(len(lines))],
                    checkpoint_factory=lambda *args:pool_corpus.pending_chunk(*args,fmt="opus",bitrate=24000),
                    on_group=lambda i,r:results.update({i:r}))
                for i,s in enumerate(lines):
                    manifest=lib._save_chunk(self.bid,self.variant,meta,ci,i,i,[s],results[i],voice,1.,1,{"format":"opus","bitrate":24000})
                    self.sample_counts[(ci,i)]=manifest["pool"]["count"]
                detail=lib.chapter_detail(self.bid,ci,self.variant);self.details[ci]=detail
                for ids in ([0],[1],[0,1]):
                    if max(ids)<len(lines):
                        self.packages[(ci,tuple(ids))]=corpus_transfer.export(lib,self.bid,ci,self.variant,ids,ch["md5"])
            self.status=lib.status(self.bid,self.variant)
            self.directory=lib.corpus_detail(self.bid,directory_only=True)
            self.matrix=lib.corpus_detail(self.bid,published_only=True)
            lookup=lib.lookup_book_by_md5(md5,self.bid)
        common=dict(book_id=self.bid,book_md5=md5,md5=md5,file_md5=self.local["file_md5"],
                    text_md5=self.local["text_md5"],canonical_ref="remote-fixture",canonical_revision=self.contract["revision"],
                    id_version=2,book_id_contract=contract,work_id="remote-fixture",registered=True,complete=True,
                    name=self.local["title"])
        for item in (self.status,self.directory,self.matrix):item.update(common)
        lookup["book"].update(common)
        for value in (md5,self.local["file_md5"],self.local["text_md5"]):
            self.lookups[value]=copy.deepcopy(lookup)
            self.lookups[value]["query"]["matched_by"]=["book_md5" if value==md5 else "file_md5"]
        self.raw=raw;self.requests=[];self.matrix_gate=threading.Event();self.matrix_gate.set();self.matrix_entered=threading.Event()
        self.fail_chapter=None;self.corrupt_contract=False;self.offline=False
        fixture=self
        class Remote(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def reply(self,body,ctype="application/json",status=200):
                if not isinstance(body,bytes):body=json.dumps(body,ensure_ascii=False).encode()
                try:
                    self.send_response(status);self.send_header("Content-Type",ctype);self.send_header("Content-Length",str(len(body)));self.end_headers();self.wfile.write(body)
                except (BrokenPipeError,ConnectionResetError):pass
            def do_POST(self):
                fixture.requests.append(("POST",self.path))
                if self.path.endswith("/by-chapter-md5"):
                    self.rfile.read(int(self.headers.get("Content-Length",0)));self.reply({"by_md5":{}});return
                self.reply({"detail":"fixture rejects synthesis or mutation"},status=405)
            def do_GET(self):
                fixture.requests.append(("GET",self.path))
                p=urlsplit(self.path);q=parse_qs(p.query);path=p.path
                if fixture.offline:self.reply({"detail":"fixture disconnected"},status=503);return
                if path=="/api/v1/reader/books":self.reply({"books":[fixture.status]});return
                if path=="/api/v1/voices":self.reply({"voices":[{"voice_id":"test","voice_name":"测试音色"}]});return
                if "/by-md5/" in path:
                    data=fixture.lookups.get(path.rsplit("/",1)[1]);self.reply(data or {},status=200 if data else 404);return
                prefix="/api/v1/reader/books/"+fixture.bid
                if not path.startswith(prefix+"/"):self.reply({},status=404);return
                suffix=path[len(prefix):]
                if suffix=="/status":self.reply(fixture.status)
                elif suffix=="/voices":self.reply({"voices":fixture.status["voices"]})
                elif suffix=="/ebook":self.reply(fixture.raw,"text/plain")
                elif suffix=="/split-contract":
                    data=copy.deepcopy(fixture.contract)
                    if fixture.corrupt_contract:data["source_sha256"]="0"*64
                    self.reply(data)
                elif suffix=="/corpus":
                    if "directory_only" in q:self.reply(fixture.directory)
                    else:
                        fixture.matrix_entered.set()
                        if not fixture.matrix_gate.wait(10):self.reply({},status=504);return
                        self.reply(fixture.matrix)
                elif suffix.startswith("/chapters/"):
                    parts=suffix.split("/");ci=int(parts[2])
                    if len(parts)==3:self.reply(fixture.details[ci])
                    elif parts[3]=="pool-transfer":
                        if ci==fixture.fail_chapter:self.reply({"detail":"fixture interrupted"},status=503);return
                        if q.get("md5")!=[fixture.details[ci]["md5"]] or q.get("voice")!=[fixture.variant]:
                            self.reply({},status=409);return
                        ids=tuple(map(int,q["chunks"][0].split(",")));self.reply(fixture.packages[(ci,ids)],"application/zip")
                    else:self.reply({"detail":"legacy audio path forbidden"},status=405)
                else:self.reply({},status=404)
        self.remote=ThreadingHTTPServer(("127.0.0.1",0),Remote)
        self.remote_thread=threading.Thread(target=self.remote.serve_forever,daemon=True);self.remote_thread.start()
        self.addCleanup(self.remote.server_close);self.addCleanup(self.remote.shutdown);self.addCleanup(self.matrix_gate.set)
        self.enterContext(patch.dict(os.environ,NOVEL_TTS_DATA_DIR=str(self.root/"reader-pool"),NOVEL_TTS_CACHE_DIR=str(self.root/"reader-cache")))
        self.sid=self.library.add_service(dict(name="测试远端",url="http://127.0.0.1:"+str(self.remote.server_port)))["service"]["id"]
        self.service_url="/api/library/services/"+self.sid+"/browse"
        self.book_url="/api/library/books/"+self.work

    def get(self,path,timeout=10):
        r=self.session.get(self.base_url+path,timeout=timeout);self.assertEqual(r.status_code,200,r.text[:1000]);return r.json()

    def post(self,path,payload):
        return self.session.post(self.base_url+path,json=payload,timeout=30)

    def wait_job(self,job):
        for _ in range(300):
            current=self.get(self.book_url+"/readaloud/sync/status?"+urlencode({"job_id":job["id"]}))["job"]
            if current["status"] not in ("queued","running","paused","stopping"):return current
            time.sleep(.05)
        self.fail("sync job did not terminate")

    def transfers(self):
        return [path for method,path in self.requests if "/pool-transfer?" in path]

    def test_real_http_upgrade_download_resume_playback_and_offline(self):
        directory=self.get(self.service_url+"?directory=1")
        self.assertEqual([row["book_id"] for row in directory["books"]],[self.bid])
        before=self.service.canonical_snapshot(self.work)
        self.corrupt_contract=True
        r=self.post(self.service_url+"/"+self.bid+"/download-all",{})
        self.assertEqual(r.status_code,409,r.text);self.assertEqual(self.service.canonical_snapshot(self.work)["book_id"],before["book_id"])
        self.assertFalse(self.transfers());self.corrupt_contract=False
        self.fail_chapter=1
        r=self.post(self.service_url+"/"+self.bid+"/download-all",{})
        self.assertEqual(r.status_code,202,r.text);job=self.wait_job(r.json()["job"])
        self.assertGreater(job["failed"],0,job)
        snap=self.service.canonical_snapshot(self.work)
        self.assertEqual(snap["book_id"],self.bid);self.assertEqual(snap["text"],before["text"]);self.assertEqual(len(self.service.canonical_list()),1)
        self.assertTrue((self.old_audio/"index.json").exists())
        # The right-side matrix must never be joined to a previous remote
        # directory when the remote changed revision between requests.
        base=self.service_url+"/"+self.bid
        directory=self.get(base+"/directory?"+urlencode({"local_book_id":self.work}))
        matrix_query=urlencode({"local_book_id":self.work,"local_revision":snap["revision"],"geometry_token":directory["geometry_token"]})
        saved=self.matrix["canonical_revision"];self.matrix["canonical_revision"]="changed"
        try:
            stale=self.session.get(self.base_url+base+"/matrix?"+matrix_query,timeout=5)
            self.assertEqual(stale.status_code,409,stale.text[:500])
        finally:self.matrix["canonical_revision"]=saved
        self.assertEqual(self.library.list_progress()["items"]["lib:"+self.work]["chapter"],1)
        self.assertEqual(self.library.list_bookmarks("lib:"+self.work)["bookmarks"][0]["sentence"],0)
        first=[p for p in self.transfers() if "/chapters/0/" in p];self.assertEqual(len(first),1)
        self.fail_chapter=None
        r=self.post(self.service_url+"/"+self.bid+"/download-all",{})
        self.assertEqual(r.status_code,202,r.text);done=self.wait_job(r.json()["job"])
        self.assertEqual(done["status"],"done",done);self.assertEqual(done["failed"],0,done)
        self.assertEqual(len([p for p in self.transfers() if "/chapters/0/" in p]),1)
        voices=self.get(self.book_url+"/readaloud/voices")["voices"]
        voice=next(v for v in voices if v["voice_id"]=="test")
        query="?"+urlencode({"voice":voice["key"]})
        idx=self.get(self.book_url+"/readaloud/index.json"+query)
        self.assertEqual(len(idx["chapters"]),2)
        for chapter in idx["chapters"]:
            self.assertEqual(chapter["md5"],self.details[chapter["index"]]["md5"])
            for chunk in chapter["chunks"]:
                manifest=self.get(self.book_url+"/readaloud/"+chunk["manifest"]+query)
                self.assertNotIn("pool_owner",manifest);self.assertIn("segments",manifest)
                response=self.session.get(self.base_url+self.book_url+"/readaloud/"+chunk["file"]+query,headers={"Range":"bytes=0-63"},timeout=10)
                self.assertEqual(response.status_code,206,response.text[:50] if response.status_code!=206 else "")
                self.assertTrue(response.content.startswith(b"RIFF"))
                import soundfile
                full=self.session.get(self.base_url+self.book_url+"/readaloud/"+chunk["file"]+query,timeout=10)
                self.assertEqual(full.status_code,200)
                pcm,rate=soundfile.read(io.BytesIO(full.content))
                self.assertEqual(rate,24000)
                self.assertEqual(len(pcm),self.sample_counts[(chapter["index"],chunk["index"])])
        pool=self.asset_pool.AssetPool(self.root/"reader-pool"/"readaloud"/"asset-pool")
        self.assertEqual(pool.stats()["references"],4)
        # Verify exact persisted source compressed data, not a transcoded equivalent.
        expected_packs={}
        for package in self.packages.values():
            with zipfile.ZipFile(io.BytesIO(package)) as bundle:
                for name in bundle.namelist():
                    if name.startswith("packs/"):
                        blob=bundle.read(name);expected_packs[hashlib.sha256(blob).hexdigest()]=blob
        with closing(sqlite3.connect(pool.root/"pool.sqlite3")) as db:
            self.assertEqual(dict(db.execute("SELECT id,blob FROM packs")),expected_packs)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
        count=len(self.transfers());r=self.post(self.service_url+"/"+self.bid+"/download-all",{})
        self.assertEqual(r.status_code,202,r.text)
        if r.json().get("job"):self.wait_job(r.json()["job"])
        self.assertEqual(len(self.transfers()),count)
        self.assertFalse(any("/audio" in p or "/manifest" in p or (m!="GET" and "/by-chapter-md5" not in p) for m,p in self.requests),self.requests)
        self.offline=True
        t=time.monotonic()
        self.get("/api/library/books?directory=1",timeout=2);self.get(self.book_url+"/edition",timeout=2);self.get("/api/library/progress",timeout=2)
        self.assertLess(time.monotonic()-t,2)
        r=self.session.get(self.base_url+self.service_url+"?directory=1",timeout=5)
        self.assertEqual(r.status_code,200);self.assertTrue(r.json()["error"]);self.assertEqual(r.json()["books"],[])
        self.remote.shutdown();self.remote.server_close()
        disconnected=self.get(self.service_url+"?directory=1",timeout=5)
        self.assertTrue(disconnected["error"]);self.assertFalse(disconnected["books"])
        self.get(self.book_url+"/edition",timeout=2)

    def test_chromium_actual_remote_http_delayed_matrix(self):
        from tests.manage_cdp import chromium, connect
        from tests.test_batch_progress_layout import CDP
        browser=chromium()
        if not browser:self.skipTest("Chromium absent")
        # Initial upgrade has one interrupted chapter. Browser must complete only
        # its explicitly selected missing chapter, not start remote generation.
        self.fail_chapter=1
        r=self.post(self.service_url+"/"+self.bid+"/download-all",{})
        self.assertEqual(r.status_code,202,r.text);self.assertGreater(self.wait_job(r.json()["job"])["failed"],0)
        self.fail_chapter=None
        prior_transfers=len(self.transfers())
        self.matrix_gate.clear()
        profile=self.root/"chromium";op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        proc=subprocess.Popen([browser,"--headless=new","--disable-gpu","--disable-background-networking","--no-first-run","--no-default-browser-check",
              "--disable-extensions","--no-proxy-server","--mute-audio","--user-data-dir="+str(profile),"--remote-debugging-port=0","about:blank"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            deadline=time.monotonic()+12
            while not (profile/"DevToolsActivePort").exists() and time.monotonic()<deadline:time.sleep(.05)
            port=(profile/"DevToolsActivePort").read_text().splitlines()[0]
            tab=next(x for x in json.load(op.open("http://127.0.0.1:"+port+"/json/list",timeout=5)) if x["type"]=="page")
            with connect(tab["webSocketDebuggerUrl"],proxy=None) as ws:
                c=CDP(ws);c.call("Runtime.enable");c.call("Page.enable");c.call("Page.navigate",url=self.base_url+"/manage")
                c.until("Array.from(document.querySelectorAll('#services [data-act=browse]')).length>=2")
                c.js("document.querySelector('[data-tab=services]').click()")
                tick=time.monotonic()
                c.js("Array.from(document.querySelectorAll('#services [data-act=browse]')).find(x=>x.dataset.id==="+json.dumps(self.sid)+" || x.closest('.service-card')?.dataset.id==="+json.dumps(self.sid)+" || x.closest('tr')?.textContent.includes('测试远端'))?.click()")
                c.until("document.querySelectorAll('#browseChapters [data-browse-remote-index]').length===2")
                self.assertTrue(self.matrix_entered.wait(2))
                self.assertLess(time.monotonic()-tick,4)
                self.assertTrue(c.js("document.querySelector('#btnBrowseDownloadOnly').disabled && !document.querySelector('#browseChapters').textContent.includes('还没有音频')"))
                c.js("Array.from(document.querySelectorAll('#browseChapters input[data-browse-chapter]')).forEach(x=>{if(x.checked !== (x.dataset.browseChapter==='1'))x.click()});Array.from(document.querySelectorAll('#browseVoices input[data-browse-voice]')).forEach(x=>{if(!x.checked)x.click()})")
                start=time.monotonic()
                self.get(self.book_url+"/edition",timeout=2);self.get("/api/library/progress",timeout=2);self.get("/api/library/books?directory=1",timeout=2)
                self.assertLess(time.monotonic()-start,2)
                self.matrix_gate.set()
                c.until("document.querySelector('#browseChapterHint').textContent.includes('服务端已合成')")
                self.assertTrue(c.js("document.querySelector('#browseBookInfo').textContent.includes('联调演示书')"))
                c.until("!document.querySelector('#btnBrowseDownloadOnly').disabled")
                c.js("document.querySelector('#btnBrowseDownloadOnly').click()")
                deadline=time.monotonic()+10
                while len(self.transfers())==prior_transfers and time.monotonic()<deadline:time.sleep(.05)
                self.assertEqual(len(self.transfers()),prior_transfers+1)
                self.assertIn("/chapters/1/",self.transfers()[-1])
                while time.monotonic()<deadline:
                    voices=self.get(self.book_url+"/readaloud/voices")["voices"]
                    voice=next((v for v in voices if v.get("voice_id")=="test"),None)
                    if voice:
                        idx=self.get(self.book_url+"/readaloud/index.json?"+urlencode({"voice":voice["key"]}))
                        if len(idx.get("chapters") or [])==2:break
                    time.sleep(.05)
                self.assertEqual(len(idx["chapters"]),2)
                self.assertFalse(c.errors,c.errors)
        finally:
            self.matrix_gate.set();proc.terminate();proc.wait(12)
