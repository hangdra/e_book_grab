"""Isolated sentence-corpus management regressions; no production data or GPU."""
import io, os, sys, sqlite3, threading, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from contextlib import closing
import numpy as np

ROOT=Path(__file__).resolve().parents[1]

class CorpusSQLTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ,{"EBOOK_DATA_DIR":str(self.root/"ebook"),"NOVEL_TTS_DATA_DIR":str(self.root/"data"),
            "NOVEL_TTS_TMP":str(self.root),"NOVEL_TTS_CACHE_DIR":str(self.root/"cache"),"NOVEL_TTS_POOL_GC_ON_DELETE":"1"}))
        self.enterContext(patch.object(sys,"path",[str(ROOT/"synthesis/src"),*sys.path]))
        from novel_tts.services import library as lib,pool_corpus as pc,chapter_coverage as cc,synth
        from novel_tts.api.reader import router
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        self.lib,self.pc,self.cc,self.s=lib,pc,cc,synth
        self.enterContext(patch.object(lib,"_INDEX",None))
        for key in ("_BOOK_CACHE","_VOICES_CACHE","_STATS_CACHE","_SUMMARY_CACHE","_JOBS"):
            self.enterContext(patch.object(lib,key,{}))
        self.app=FastAPI();self.app.include_router(router);self.client=self.enterContext(TestClient(self.app))
        self.voice="corpusvoice";self.var=lib.variant_id_for(self.voice,1.0)
        self.lines=["One.","Two.","Three."]
        for book in ("sqlbooka","sqlbookb"):
            lib.register(book,book,[dict(index=i,title="chapter"+str(i),sentences=(self.lines if book=="sqlbooka" or i==0 else ["Another chapter."])) for i in range(2)],total=2)
            e=lib._variant_meta(self.voice,"Test",1.,"qwen3tts",10);vs=lib._empty_voices();vs["default"]=self.var;vs["voices"][self.var]=e
            lib._save_voices(book,vs)
        self.a=self.checkpoint("sqlbooka",0);self.b=self.checkpoint("sqlbookb",0)
        self.pcm=np.zeros(2400,dtype=np.float32)
        self.one=self.put(self.a,0);self.soft=self.put(self.a,1,soft=True);self.put(self.b,0)
        self.base="/api/v1/reader/books/sqlbooka/corpus"
    def checkpoint(self,book,ch,fmt="wav",group=None):
        scope=self.lib._variant_dir(book,self.var)/"partial"
        return self.pc.pending_chunk(scope,ch,0,group or self.lib._hash_sentences(self.lines),"test-config",24000,fmt,24000 if fmt=="opus" else 0)
    def put(self,cp,i,soft=False,wrong=False):
        expected=self.cc._expected_parts("test-config",self.lines[i],"","",False,False,True,False,self.s._engine_text_limit())
        k,r,_=expected[0]
        return cp.put((i,0),k if not wrong else 'wrong',self.s.streaming_reuse_key(r,0),0,self.pcm,seed=42,soft=dict(rate=1.2,budget=2) if soft else None)
    def menu(self,book="sqlbooka",ch=0,params=None):
        return self.client.get(f"/api/v1/reader/books/{book}/corpus/chapters/{ch}/playlist",params={"voice":self.var,**(params or {})})
    def listen(self,item,book="sqlbooka",ch=0):
        return self.client.get(f"/api/v1/reader/books/{book}/corpus/chapters/{ch}/parts/{item['first']}/{item['part']}/audio",
             params=dict(voice=self.var,generation=item["generation"],asset=item["asset"]))
    def test_directory_routes_do_not_audit_and_single_book_summary_matches_detail(self):
        from contextlib import ExitStack
        with ExitStack() as stack:
            for obj,name in ((self.lib,"_ensure_identity"),(self.lib,"variant_stats"),
                    (self.lib,"_partial_stats"),(self.lib.corpus_inventory,"state"),(self.pc,"get_pool")):
                stack.enter_context(patch.object(obj,name,side_effect=AssertionError("directory touched "+name)))
            catalog=self.client.get("/api/v1/reader/corpus",params={"directory_only":True})
            self.assertEqual(catalog.status_code,200,catalog.text)
            self.assertEqual(catalog.json()["book_count"],2)
            self.assertFalse(catalog.json()["stats_known"])
            self.assertTrue(all("chunks_done" not in row for row in catalog.json()["books"]))
            detail=self.client.get(self.base,params={"directory_only":True})
            self.assertEqual(detail.status_code,200,detail.text)
            self.assertEqual(len(detail.json()["chapters"]),2)
            self.assertFalse(detail.json()["stats_known"])
            self.assertNotIn("checkpoint_parts",detail.json()["voices"][0])
        summary=self.client.get(self.base,params={"summary_only":True}).json()
        full=self.client.get(self.base).json()
        self.assertEqual(summary["checkpoint_parts"],2)
        for k in ("checkpoint_parts","checkpoint_soft","checkpoint_ms","checkpoint_bytes","covered_chars","chunks_done"):
            self.assertEqual(summary["voices"][0][k],full["voices"][0][k])

    def test_bulk_published_recipe_verification_same_as_old(self):
        import copy,time
        pool=self.a.pool;asset=self.one["asset_id"]
        recipe=dict(version=1,sample_rate=24000,gain=1.,count=2400*10,
                    parts=[dict(asset_id=asset,start=2400*i,count=2400) for i in range(10)])
        manifests=[dict(storage_kind=self.pc.KIND,pool_owner="owner-"+str(i),pool_generation="g",pool=recipe)
                   for i in range(513)]
        with pool._tx() as db:
            db.executemany("INSERT INTO refs(owner,generation,position,asset) VALUES (?,?,?,?)",
                           [(m["pool_owner"],"g",j,asset) for m in manifests for j in range(10)])
        invalid=copy.deepcopy(manifests[-1]);invalid["pool_owner"]="missing";manifests.append(invalid)
        invalid=copy.deepcopy(manifests[-2]);invalid["pool"]["parts"][1]["count"]+=1;manifests.append(invalid)
        invalid=copy.deepcopy(manifests[-3]);invalid["pool"]["sample_rate"]=48000;manifests.append(invalid)
        start=time.perf_counter()
        old=[pool.has_owner(m["pool_owner"],m["pool_generation"]) and pool.validate(m["pool"]) for m in manifests]
        old_ms=(time.perf_counter()-start)*1000;start=time.perf_counter()
        new=self.pc.valid_many(manifests,cached=False);new_ms=(time.perf_counter()-start)*1000
        self.assertEqual(new,old);self.assertEqual(sum(new),513)
        print("isolated published validation",len(manifests),"old/new ms",round(old_ms,2),round(new_ms,2))
        # Corrupt length metadata in isolated DB, old and new both reject.
        with pool._tx() as db:db.execute("UPDATE packs SET bytes=bytes+1")
        self.assertEqual(self.pc.valid_many(manifests[:3],cached=False),[False]*3)
        self.assertFalse(pool.validate(recipe))

    def test_published_browse_matrix_matches_status_and_omits_pending(self):
        from novel_tts.platform import audio
        wave=self.lib.chunk_audio_path("sqlbooka",self.var,0,0,"wav")
        wave.parent.mkdir(parents=True,exist_ok=True);audio.save_wav(wave,self.pcm,24000)
        h=self.lib._hash_sentences(self.lines)
        self.lib._write_summary("sqlbooka",self.var,0,{"hash":h,"chunks":{"0":{"first":0,"count":3,"hash":h,"bytes":wave.stat().st_size,"duration_ms":100}}})
        self.lib._touch_variant("sqlbooka",self.var)
        status=self.client.get("/api/v1/reader/books/sqlbooka/status?voice="+self.var).json()
        with (patch.object(self.lib.corpus_inventory,"state",side_effect=AssertionError("published browse scanned pending")),
              patch.object(self.lib,"_partial_stats",side_effect=AssertionError("published browse walked partial files"))):
            data=self.client.get(self.base,params={"published_only":True})
        self.assertEqual(data.status_code,200,data.text);result=data.json();self.assertTrue(result["published_only"])
        self.assertEqual(result["voices"][0]["chunks_done"],1)
        cells=result["voices"][0]["chapters"]
        for row in status["chapters"]:
            self.assertEqual(cells[str(row["index"])],{k:row[k] for k in ("chunks_done","chunks_total","duration_ms","bytes","ready")})
            self.assertNotIn("checkpoint_parts",cells[str(row["index"])])
        directory=self.client.get(self.base,params={"directory_only":True}).json()
        self.assertEqual(directory["chapters"],result["chapters"]);self.assertFalse(directory["stats_known"])

    def test_mixed_inventory_list_without_blob_and_preview(self):
        self.put(self.a,2,wrong=True);self.put(self.checkpoint("sqlbooka",1,group="wrong-group"),0)
        old=self.a.pool._checkpoint_connection
        def guard():
            db=old();db.set_authorizer(lambda op,t,c,*_:sqlite3.SQLITE_DENY if op==sqlite3.SQLITE_READ and c=="blob" else sqlite3.SQLITE_OK);return db
        with patch.object(self.a.pool,"_checkpoint_connection",side_effect=guard):
            overview=self.client.get("/api/v1/reader/corpus").json()
            self.assertEqual(overview["checkpoint_parts"],3)
            self.assertEqual(overview["chunks_done"],0)
            cell=self.client.get(self.base).json()["voices"][0]["chapters"]["0"]
            self.assertEqual((cell["checkpoint_parts"],cell["checkpoint_soft"],cell["checkpoint_ms"]),(2,1,200))
            self.assertFalse(cell["ready"]);self.assertNotIn("1",self.client.get(self.base).json()["voices"][0]["chapters"])
            pl=self.menu().json();self.assertEqual(pl["total"],1)
        item=pl["items"][0]; res=self.listen(item)
        self.assertEqual(res.status_code,200);self.assertTrue(res.content.startswith(b"RIFF"))
        import soundfile as sf
        pcm,rate=sf.read(io.BytesIO(res.content));self.assertEqual((len(pcm),rate),(2400,24000))
        self.assertEqual(self.listen(dict(item,first=1)).status_code,404)
        self.assertEqual(self.listen(dict(item,asset="f"*64)).status_code,404)
        self.a.release();self.assertEqual(self.listen(item).status_code,404)
    def test_shared_delete_scope_and_active_guard(self):
        self.put(self.checkpoint("sqlbooka",1),0)
        other_item=self.menu("sqlbookb").json()["items"][0]
        with self.lib._GEN_LOCK:
            response=self.client.post(self.base+"/delete",json=dict(voices=[self.var],chapters=[0]));self.assertEqual(response.status_code,409)
        response=self.client.post(self.base+"/delete",json=dict(voices=[self.var],chapters=[0]))
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()["deleted_checkpoint_parts"],2)
        self.assertEqual(response.json()["deleted_chapters"],1)
        self.assertEqual(self.menu().json()["total"],0)
        self.assertEqual(self.menu(ch=1).json()["total"],1)
        self.assertEqual(self.listen(other_item,"sqlbookb").status_code,200)
        self.client.post(self.base+"/delete",json=dict(voices=[self.var],chapters=None)).raise_for_status()
        self.assertEqual(self.listen(other_item,"sqlbookb").status_code,200)
        self.client.post("/api/v1/reader/books/sqlbookb/corpus/delete",json=dict(voices=[self.var],chapters=None)).raise_for_status()
        self.assertEqual(self.a.pool.stats()["assets"],0)
        self.assertIsNotNone(self.lib._read_book("sqlbooka"))
    def test_sql_opus_and_cursor_with_published_precedence(self):
        self.put(self.checkpoint("sqlbooka",1,"opus"),0)
        item=self.menu(ch=1).json()["items"][0]
        response=self.listen(item,ch=1)
        self.assertEqual(response.status_code,200);self.assertTrue(response.content.startswith(b'OggS'))
        self.put(self.a,2)
        first=self.menu(params=dict(limit=1)).json()
        self.assertTrue(first["has_more"]);self.assertEqual(first["items"][0]["first"],0)
        nxt=self.menu(params=dict(limit=1,after=0,after_part=0)).json()
        self.assertEqual(nxt["items"][0]["first"],2);self.assertFalse(nxt["has_more"])
        # Legacy publication covers the same positions: never also list pending rows.
        from novel_tts.platform import audio
        wave=self.lib.chunk_audio_path("sqlbooka",self.var,0,0,"wav")
        wave.parent.mkdir(parents=True,exist_ok=True);audio.save_wav(wave,self.pcm,24000)
        h=self.lib._hash_sentences(self.lines)
        self.lib._write_summary("sqlbooka",self.var,0,{"hash":h,"chunks":{"0":{"first":0,"count":3,"hash":h,"bytes":wave.stat().st_size,"duration_ms":100}}})
        self.lib._touch_variant("sqlbooka",self.var)
        items=self.menu().json()["items"]
        self.assertEqual([r["kind"] for r in items],["chunk"])
        self.assertTrue(self.client.get("/api/v1/reader/books/sqlbooka/chapters/0/chunks/0/audio?voice="+self.var).content.startswith(b"RIFF"))

    def test_browser_entry(self):
        from tests.test_batch_progress_layout import CDP,BROWSER
        if not BROWSER:self.skipTest("Chromium not installed")
        import socket,subprocess,time,urllib.request,json
        from websockets.sync.client import connect
        from fastapi.responses import FileResponse
        import uvicorn
        @self.app.get("/tts/corpus")
        def page():return FileResponse(ROOT/"synthesis/web/corpus.html",media_type="text/html")
        gate=threading.Event();heavy_entered=threading.Event()
        actual=self.lib.corpus_detail
        def delayed(book_id,*,directory_only=False):
            if not directory_only:
                heavy_entered.set()
                if not gate.wait(12):raise RuntimeError("fixture statistics gate timeout")
            return actual(book_id,directory_only=directory_only)
        self.enterContext(patch.object(self.lib,"corpus_detail",side_effect=delayed))
        sk=socket.socket();sk.bind(("127.0.0.1",0))
        server=uvicorn.Server(uvicorn.Config(self.app,lifespan="off",log_level="error",access_log=False))
        th=threading.Thread(target=lambda:server.run(sockets=[sk]),daemon=True);th.start()
        host="http://127.0.0.1:"+str(sk.getsockname()[1]);profile=self.root/"browser"
        op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        proc=subprocess.Popen([BROWSER,"--headless=new","--disable-gpu","--disable-background-networking","--no-first-run","--no-default-browser-check","--disable-extensions","--no-proxy-server","--mute-audio","--autoplay-policy=no-user-gesture-required","--user-data-dir="+str(profile),"--remote-debugging-port=0","about:blank"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            deadline=time.monotonic()+12
            while not (profile/"DevToolsActivePort").exists() and time.monotonic()<deadline:time.sleep(.05)
            port=(profile/"DevToolsActivePort").read_text().splitlines()[0]
            tab=next(v for v in json.load(op.open("http://127.0.0.1:"+port+"/json/list",timeout=5)) if v["type"]=="page")
            with connect(tab["webSocketDebuggerUrl"],proxy=None) as ws:
                c=CDP(ws);c.call("Runtime.enable");c.call("Page.enable");c.call("Page.navigate",url=host+"/tts/corpus")
                tick=time.perf_counter()
                c.until("document.querySelectorAll('[data-book-open]').length===2")
                c.until("document.querySelector('#chapterList').innerText.includes('语料状态待核对')")
                self.assertTrue(heavy_entered.wait(2))
                self.assertTrue(c.js("document.querySelector('#deleteDetailBtn').disabled && document.querySelector('#deleteBooksBtn').disabled"))
                self.assertIn("汇总尚未完整",c.js("document.querySelector('#totalSummary').innerText"))
                print("corpus actual Chromium directory before delayed exact stats ms",round((time.perf_counter()-tick)*1000,2))
                c.js("Array.from(document.querySelectorAll('[data-book-row]')).find(r=>r.innerText.includes('sqlbooka')).querySelector('button').click()")
                gate.set()
                c.until("document.querySelector('#chapterList').innerText.includes('待择优 1')")
                c.js("document.querySelector('[data-preview-chapter]').click()")
                try:c.until("document.querySelector('#previewAudio').readyState>=2")
                except AssertionError as exc:
                    raise AssertionError(c.js("(()=>{const a=document.querySelector('audio'); return [a.src,a.error?.message,document.querySelector('#toast').innerText,document.querySelector('#previewInfo').innerText]})()")) from exc
                self.assertIn('/parts/',c.js("document.querySelector('#previewAudio').currentSrc"))
                c.js("document.querySelector('#previewStop').click();document.querySelector('[data-voice]').click();document.querySelector('[data-chapter]').click()")
                self.assertFalse(c.js("document.querySelector('#deleteDetailBtn').disabled"))
                c.js("window.confirm=()=>false;document.querySelector('#deleteDetailBtn').click()")
                self.assertEqual(self.menu().json()["total"],1)
                c.js("window.confirm=()=>true;document.querySelector('#deleteDetailBtn').click()")
                c.until("!document.querySelector('#chapterList [data-preview-chapter]') && document.querySelector('#toast').innerText.includes('2 个 SQL')")
                self.assertEqual(self.menu("sqlbookb").json()["total"],1)
                self.assertFalse(c.errors,c.errors)
        finally:
            gate.set();proc.terminate();proc.wait(timeout=12);server.should_exit=True;th.join(10)
