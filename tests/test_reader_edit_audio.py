import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from urllib.parse import urlsplit, parse_qs

from reader_app import bookid
from tests.test_service import ApiTestBase
from tests.test_narration import sample


class EditAudioTests(ApiTestBase):
    queue = "/api/library/edit-audio"

    def setUp(self):
        super().setUp()
        self.shelf = self.admin_server.library
        self.speaker = self.admin_server.narration
        snap = self.service.canonical_import("第一章 山中\n    春风吹来了。山间很安静。秋雨已经停了。\n第二章 夜晚\n    月亮升起了。","测试",source="reader")
        self.prepare_book(snap)

    def prepare_book(self,snap):
        self.key = snap["work_id"]
        self.path = "/api/library/books/"+self.key
        self.rev = snap["revision"]
        self.shelf.ensure_canonical_views()
        folder = self.shelf.resolve_audio(self.shelf.get_book_raw(self.key))
        folder.mkdir(parents=True)
        self.folder=folder
        rows = []
        for ci,ch in enumerate(self.get(self.path+"/edition").json()["chapters"]):
            texts = bookid.chapter_sentences(ch)
            chunks = []
            for pos,text in enumerate(texts):
                audio = folder/f"c{ci:04d}-{pos:03d}.wav"
                audio.write_bytes(sample())
                chunk = dict(index=pos,first=pos,count=1,duration_ms=100,bytes=len(sample()),
                             file=audio.name,manifest=audio.with_suffix(".json").name)
                manifest = dict(chunk,chapter=ci,chunk=pos,voice_id="v",variant_id="v-s0100",sample_rate=16000,segment_count=1,
                                segments=[dict(index=pos,part_count=1,part_index=0,start_ms=0,duration_ms=100,
                                               sentence_text=text,md5=bookid.sentence_md5(text))])
                audio.with_suffix(".json").write_text(json.dumps(manifest))
                chunks.append(chunk)
            rows.append(dict(index=ci,md5=bookid.chapter_md5(texts),chunks=chunks))
        (folder/"index.json").write_text(json.dumps(dict(book_id=snap["book_id"],book_md5=snap["book_md5"],
                                                          voice_id="v",variant_id="v-s0100",chapters=rows)))

    def edit(self,old,text,action="replace",*,ci=0,pos=1):
        response=self.post(self.path+"/sentence",dict(chapter=ci,position=pos,revision=self.rev,old=old,
                                                      text=text,voice="v",action=action))
        self.assertTrue(response.ok,response.text)
        self.rev=response.json()["revision"]
        return response.json()["sentence_lines"][0]

    def local(self,pos,ci=0):
        response=self.post(self.path+"/local-sentence-audio",dict(chapter=ci,position=pos,revision=self.rev,voice="v"))
        self.assertTrue(response.ok,response.text)
        return response.json()

    def start_tts(self):
        calls=[]
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):
                pass

            def reply(self,body,status=200):
                self.send_response(status)
                self.send_header("Content-Length",str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                assert self.path=="/api/v1/tts/prefetch"
                payload=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append([item["text"] for item in payload["items"]])
                self.server.rows=[dict(id=i["id"],status="ready") for i in payload["items"]]
                self.reply(json.dumps(dict(window_id="window",complete=False)).encode())

            def do_GET(self):
                url=urlsplit(self.path)
                if not url.path.startswith("/api/v1/tts/prefetch/window"):
                    return self.reply(b"{}",404)
                if url.path.endswith("/audio"):
                    if len(calls)==1 and parse_qs(url.query)["item_id"]==["2"]:
                        return self.reply(b"broken")
                    return self.reply(sample())
                self.reply(json.dumps(dict(window_id="window",complete=True,items=self.server.rows)).encode())

        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.shelf.add_service(dict(name="临时合成",url=f"http://127.0.0.1:{server.server_port}",is_default=True))
        return calls

    def adopt(self,r,s,choice):
        result=self.post(self.queue,dict(action="confirm",book=r["book"],revision=r["revision"],plan=r["id"],
            chapter=r["chapter"],position=s["position"],choice=choice,old=s.get("old")))
        self.assertTrue(result.ok,result.text)

    def batch(self,*,repeat=False,approve=True):
        state=self.get(self.queue).json()
        result=self.post(self.queue,dict(service=state["services"][0]["id"],ids=[
            i["id"]+":"+str(s["position"]) for i in state["items"] for s in i["sentences"]
            if repeat or not s.get("versions")]))
        self.assertTrue(result.ok,result.text)
        for _ in range(120):
            state=self.get(self.queue).json()
            if state["job"]["status"]!="running":
                if approve and state["job"]["status"]=="completed":
                    for r in state["items"]:
                        for s in r["sentences"]:
                            self.adopt(r,s,s["versions"][-1])
                    return self.get(self.queue).json()
                return state
            time.sleep(.05)
        self.fail("batch did not finish")

    def test_toggle_review_repeat_and_keep_old(self):
        calls=self.start_tts()
        def toggle():
            return self.post(self.queue,dict(action="toggle",book=self.key,chapter=0,position=1,
                revision=self.rev,expected="山间很安静。",voice="v",speed=1))
        self.assertTrue(toggle().json()["added"])
        self.assertFalse(toggle().json()["added"])
        self.assertFalse(self.get(self.queue).json()["items"])
        self.assertTrue(toggle().json()["added"])
        old=self.local(1)
        first=self.batch(approve=False)["items"][0]["sentences"][0]
        self.assertEqual(first["old"],old)
        self.assertEqual(self.local(1),old)
        row=self.batch(repeat=True,approve=False)["items"][0]
        sentence=row["sentences"][0]
        self.assertEqual(len(sentence["versions"]),2)
        for vid in sentence["versions"]:
            self.assertEqual(self.get(self.queue+"/"+vid).content,sample())
        self.adopt(row,sentence,first["versions"][0])
        self.assertTrue(self.local(1)["replaced"])
        self.assertFalse(self.get(self.queue).json()["items"])
        for vid in sentence["versions"]:
            self.assertEqual(self.get(self.queue+"/"+vid).status_code,404)
        self.assertTrue(toggle().json()["added"])
        row=self.batch(approve=False)["items"][0]
        sentence=row["sentences"][0]
        self.adopt(row,sentence,"old")
        self.assertEqual(self.local(1),sentence["old"])
        self.assertEqual(calls,[["山间很安静。"]]*3)

    def test_confirm_ready_sentence_during_batch(self):
        from unittest.mock import patch
        self.start_tts()
        for pos,text in enumerate(("春风吹来了。","山间很安静。")):
            result=self.post(self.queue,dict(action="toggle",book=self.key,chapter=0,position=pos,
                revision=self.rev,expected=text,voice="v"))
            self.assertTrue(result.ok,result.text)
        state=self.get(self.queue).json()
        pause=threading.Event()
        def download(speaker,items):
            yield 0,sample()
            pause.wait(5)
            yield 1,sample()
        with patch("reader_app.edit_audio.download",download):
            self.post(self.queue,dict(service=state["services"][0]["id"],ids=[state["items"][0]["id"]]))
            try:
                self.wait_for(lambda:self.get(self.queue).json()["job"]["downloaded"]==1)
                row=self.get(self.queue).json()["items"][0]
                first,second=row["sentences"]
                self.adopt(row,first,first["versions"][0])
                self.assertEqual(self.get(self.queue).json()["items"][0]["sentences"],[second])
                self.assertTrue(self.local(0)["replaced"])
                self.assertNotIn("replaced",self.local(1))
            finally:
                pause.set()
                self.wait_for(lambda:self.get(self.queue).json()["job"]["status"]!="running")
        row=self.get(self.queue).json()["items"][0]
        self.adopt(row,row["sentences"][0],"old")
        self.assertFalse(self.get(self.queue).json()["items"])

    def test_insert_reedit_and_atomic_retry(self):
        self.assertTrue(self.local(2)["found"])
        first=self.edit("山间很安静。","后来","before")
        self.assertEqual(first,["春风吹来了。","后来","山间很安静。","秋雨已经停了。"])
        self.assertFalse(self.local(1)["found"])
        for pos in (0,2,3):
            hit=self.local(pos)
            self.assertTrue(hit["found"],hit)
            response=self.session.get(self.base_url+hit["url"],headers={"Range":"bytes=0-3"},timeout=5)
            self.assertEqual(response.content,b"RIFF")
        self.assertTrue(self.local(0,1)["found"])
        lines=self.edit("后来","天气变了。随后")
        self.assertEqual(lines,self.get(self.path+"/edition").json()["chapters"][0]["sentence_lines"][0])
        calls=self.start_tts()
        failed=self.batch()
        self.assertEqual(failed["job"]["status"],"failed",failed)
        self.assertEqual([len(s.get("versions",[])) for s in failed["items"][0]["sentences"]],[1,0])
        self.assertEqual(lines,self.get(self.path+"/edition").json()["chapters"][0]["sentence_lines"][0])
        done=self.batch()
        self.assertEqual(done["job"]["status"],"completed",done)
        self.assertEqual(done["items"],[])
        self.assertEqual(calls,[["天气变了。","随后山间很安静。"],["随后山间很安静。"]])
        current=self.get(self.path+"/edition").json()["chapters"][0]
        self.assertEqual(current["sentence_lines"],bookid.chapter_sentence_lines(current))
        self.assertTrue(all(self.local(i)["found"] for i in range(4)))

    def test_browser_manage_and_continuous_playback(self):
        import subprocess
        import urllib.request
        from pathlib import Path
        from tests.manage_cdp import chromium,connect
        from tests.test_batch_progress_layout import CDP
        browser=chromium()
        if not browser:
            self.skipTest("Chromium absent")
        self.shelf.services_file.write_text(json.dumps(dict(version=1,services=[])))
        calls=self.start_tts()
        self.edit("山间很安静。","山间很幽静。")
        profile=Path(self.tempdir.name)/"edit-browser"
        proc=subprocess.Popen([browser,"--headless=new","--disable-gpu","--disable-background-networking",
              "--disable-extensions","--no-proxy-server","--mute-audio","--no-first-run",
              "--autoplay-policy=no-user-gesture-required","--user-data-dir="+str(profile),
              "--remote-debugging-port=0","about:blank"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            end=time.monotonic()+12
            while not (profile/"DevToolsActivePort").exists() and time.monotonic()<end:
                time.sleep(.05)
            port=(profile/"DevToolsActivePort").read_text().splitlines()[0]
            op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
            tab=next(x for x in json.load(op.open("http://127.0.0.1:"+port+"/json/list",timeout=5)) if x["type"]=="page")
            with connect(tab["webSocketDebuggerUrl"],proxy=None) as ws:
                c=CDP(ws)
                c.call("Runtime.enable")
                c.call("Page.enable")
                c.call("Page.navigate",url=self.base_url+"/reader?book="+self.key)
                c.until("document.querySelector('.sent[data-s=\"1\"]')?.textContent==='山间很幽静。'")
                x,y=c.js("""(()=>{const r=document.querySelector('.sent[data-s="0"]').getBoundingClientRect();
                    return [r.x+r.width/2,r.y+r.height/2]})()""")
                c.call("Input.dispatchMouseEvent",type="mouseMoved",x=x,y=y)
                for marked in ("true","false"):
                    c.call("Input.dispatchKeyEvent",type="keyDown",key="Delete",code="Delete")
                    c.call("Input.dispatchKeyEvent",type="keyUp",key="Delete",code="Delete")
                    c.until("document.querySelector('.sent:hover')?.classList.contains('queued')==="+marked)
                c.js("document.querySelector('.sent[data-s=\"0\"]').click()")
                c.until("performance.getEntriesByType('resource').some(e=>e.name.includes('edit-clip?')&&e.name.includes('position=2'))")
                self.assertFalse(calls)
                c.call("Page.navigate",url=self.base_url+"/manage#edits")
                c.until("document.querySelector('#editList summary')!==null")
                c.js("document.querySelector('#editList summary').click()")
                self.assertEqual(c.js("document.querySelector('#editList li label').textContent.trim()"),"山间很幽静。")
                c.js("document.querySelector('#editAll').click();document.querySelector('#editRun').click()")
                c.until("document.querySelector('#editStatus').textContent.includes('已完成')")
                self.assertEqual(calls,[["山间很幽静。"]])
                c.js("document.querySelector('[data-play]').click()")
                c.until("performance.getEntriesByType('resource').some(e=>e.name.includes('edit-audio/'))")
                c.js("document.querySelector('[data-use]').click()")
                c.until("!document.querySelector('#editList li')")
                c.call("Page.addScriptToEvaluateOnNewDocument",source="""
                    window.played=[];
                    const play=HTMLMediaElement.prototype.play;
                    HTMLMediaElement.prototype.play=function(...args){
                      this.addEventListener('playing',()=>window.played.push(this.currentSrc),{once:true});
                      return play.apply(this,args);
                    };""")
                c.call("Page.navigate",url=self.base_url+"/reader?book="+self.key)
                c.until("document.querySelector('.sent[data-s=\"1\"]')?.textContent==='山间很幽静。'")
                c.js("document.querySelector('.sent[data-s=\"0\"]').click()")
                c.until("window.played.length>=3")
                played=c.js("window.played.slice(0,3)")
                self.assertIn("position=0",played[0])
                self.assertIn("/api/speech/",played[1])
                self.assertIn("position=2",played[2])
                self.assertEqual(len(calls),1)
                self.edit("月亮升起了。","月亮落下了。",ci=1,pos=0)
                c.call("Page.navigate",url=self.base_url+"/manage#retired")
                c.until("document.querySelector('[data-retired]')!==null")
                self.assertIn("山间很安静。",c.js("document.querySelector('#retiredList').textContent"))
                self.assertIn("1 条分句录音 · 1 个音频块",c.js("document.querySelector('#retiredList').textContent"))
                c.js("window.confirm=q=>{window.preview=q;return false};document.querySelector('[data-retired]').click()")
                c.until("document.querySelector('#retiredStatus').textContent.includes('已取消')")
                self.assertIn("山间很安静。",c.js("window.preview"))
                self.assertIn("从 1 个音频块中移除 1 条分句录音",c.js("window.preview"))
                self.assertNotIn("0 条分句缓存",c.js("window.preview"))
                self.assertNotIn("WAV",c.js("window.preview"))
                self.assertTrue((self.folder/"c0000-001.wav").exists())
                c.js("document.querySelector('[data-retired-all]').click();document.querySelector('[data-retired-item]').click()")
                self.assertTrue(c.js("document.querySelector('[data-retired-all]').indeterminate"))
                c.js("document.querySelector('[data-retired-all]').click()")
                self.assertEqual(c.js("document.querySelectorAll('[data-retired-item]:checked').length"),2)
                c.js("window.confirm=q=>q.includes('2 章，共 2 句');document.querySelector('[data-retired-batch]').click()")
                c.until("document.querySelector('#retiredList').textContent.includes('没有准遗弃语料')")
                self.assertFalse((self.folder/"c0000-001.wav").exists())
                self.assertTrue(all(self.local(i)["found"] for i in range(3)))
                self.assertFalse(c.errors,c.errors)
        finally:
            proc.terminate()
            proc.wait(12)

    def test_multiple_chapters_and_superseded_selection(self):
        calls=self.start_tts()
        self.edit("山间很安静。","山间很幽静。")
        old=self.get(self.queue).json()
        self.edit("山间很幽静。","山间很寂静。")
        second=self.post(self.path+"/sentence",dict(chapter=1,position=0,revision=self.rev,voice="v",
                                                   old="月亮升起了。",text="太阳升起了。"))
        self.assertTrue(second.ok,second.text)
        self.rev=second.json()["revision"]
        self.assertEqual(len(self.get(self.queue).json()["items"]),2)
        self.post(self.queue,dict(service=old["services"][0]["id"],ids=[old["items"][0]["id"]]))
        for _ in range(50):
            job=self.get(self.queue).json()["job"]
            if job["status"]!="running":
                break
            time.sleep(.025)
        self.assertEqual(job["status"],"failed")
        self.assertEqual(calls,[])
        result=self.batch()
        self.assertEqual(result["job"]["status"],"completed",result)
        self.assertEqual(calls,[["山间很寂静。"],["太阳升起了。"]])
        self.assertTrue(self.local(1)["found"])
        self.assertTrue(self.local(0,1)["found"])

    def test_edit_pool_statistics_and_chapter_coverage(self):
        import os
        from pathlib import Path
        from unittest.mock import patch
        from reader_app import manage_catalog,stats_cache,historical_audio_cleanup,voices_catalog
        from reader_app.local_pool_migration import _owner
        try:
            import numpy as np
            from synthesis.src.novel_tts.services.asset_pool import AssetPool
        except ImportError:
            self.skipTest("pool dependencies absent")
        root=Path(self.tempdir.name)/"synthesis"
        self.enterContext(patch.dict(os.environ,{"NOVEL_TTS_DATA_DIR":str(root)}))
        pool=AssetPool(root/"readaloud"/"asset-pool")
        folder=self.folder/"voices"/"second"
        folder.mkdir(parents=True)
        index=json.loads((self.folder/"index.json").read_text())
        index.update(voice_id="second",variant_id="second-s0100")
        for ch in index["chapters"]:
            for ck in ch["chunks"]:
                mp=folder/ck["manifest"]
                manifest=json.loads((self.folder/mp.name).read_text())
                recipe=pool.prepare(np.full(1600,.1,np.float32),16000,[dict(start=0,count=1600,key=mp.stem)],fmt="wav")
                pool.publish(_owner(mp),"1",recipe)
                manifest.update(voice_id="second",variant_id="second-s0100",storage_kind="pool_manifest_v1",
                                pool=recipe,pool_generation="1",pool_owner=_owner(mp))
                mp.write_text(json.dumps(manifest))
        (folder/"index.json").write_text(json.dumps(index))

        def stats():
            row,_,_=manage_catalog.reader_row(self.shelf,self.key)
            return stats_cache.inspect(self.shelf,row,row["content"],payload_sizes=True)

        def matrix():
            for _ in range(100):
                result=voices_catalog.local_matrix(self.shelf,self.key)
                if result["detail_state"]=="ready":
                    return result
                time.sleep(.04)
            self.fail(str(result.get("error")))

        initial=stats()
        self.assertTrue(initial["coverage"]["full_cover"])
        self.assertGreater(initial["pool_unique_bytes"],0)
        calls=self.start_tts()
        self.edit("山间很安静。","山间很幽静。")
        pending=stats()
        self.assertTrue(pending["known"],pending["errors"])
        self.assertEqual(pending["historical_keys"],[])
        self.assertFalse(historical_audio_cleanup.listing(self.shelf,self.key)["scopes"])
        self.assertFalse(self.get(self.path+"/readaloud/history").json()["historical"])
        voices=self.get(self.path+"/readaloud/voices?with_indexes=1").json()["voices"]
        self.assertEqual(len(voices),2)
        self.assertEqual([x["index"] for x in voices[0]["index"]["chapters"]],[1])
        self.assertEqual(self.get(self.path+"/readaloud/c0000-001.wav?voice=legacy").status_code,404)
        self.assertEqual(self.get(self.local(0,1)["url"]).status_code,200)
        for key in ("legacy","voices/second"):
            rows=pending["coverage"]["voices"][key]["chapters"]
            self.assertTrue(rows[1]["complete"])
            self.assertEqual(rows[0]["covered"],2)
        self.assertFalse(pending["coverage"]["full_cover"])
        self.assertEqual(matrix()["chapters"][0]["local"][0]["covered_sentences"],2)
        self.assertEqual(self.batch()["job"]["status"],"completed")
        self.assertEqual(calls,[["山间很幽静。"]])
        finished=stats()
        self.assertTrue(finished["coverage"]["full_cover"])
        self.assertFalse(finished["coverage"]["voices"]["voices/second"]["complete"])
        self.assertEqual(finished["misses"],0)
        updated=matrix()
        self.assertEqual(updated["historical_scope_count"],0)
        self.assertTrue(any(c["complete"] for c in updated["chapters"][0]["local"]))
        for key in ("pool_unique_bytes","pool_logical_bytes","pool_pack_count"):
            self.assertEqual(initial[key],pending[key])
            self.assertEqual(initial[key],finished[key])

    retired="/api/library/retired-audio"

    def clean_replace(self,pattern,replacement):
        data=dict(book_ids=[self.key],mode="literal",pattern=pattern,replacement=replacement)
        revision=self.service.text_tools("search",data)["results"][0]["revision"]
        self.service.text_tools("replace",dict(data,confirm=True,revision=revision))
        self.rev=self.service.canonical_summary(self.key)["revision"]

    def test_cleaning_reuses_shifted_sentences(self):
        from reader_app import historical_audio_cleanup
        self.clean_replace("山间很安静。","林间起雾了。天色渐暗。")
        from reader_app import manage_catalog,stats_cache
        book,_,_=manage_catalog.reader_row(self.shelf,self.key)
        stats=stats_cache.inspect(self.shelf,book,book["content"],payload_sizes=True)
        self.assertEqual(stats["historical_keys"],[])
        chapters=stats["coverage"]["voices"]["legacy"]["chapters"]
        self.assertEqual(chapters[0]["covered"],2)
        self.assertTrue(chapters[1]["complete"])
        self.assertFalse(historical_audio_cleanup.listing(self.shelf,self.key)["scopes"])
        self.assertTrue(self.local(0)["found"])
        self.assertFalse(self.local(1)["found"])
        self.assertTrue(self.local(3)["found"])
        self.assertTrue(self.local(0,1)["found"])
        self.clean_replace("林间起雾了。","树木茂盛。")
        preview=self.orphan_preview()
        self.assertEqual(preview["text"],"山间很安静。")
        self.assertTrue(self.post(self.retired,preview).ok)
        self.assertTrue(self.local(3)["found"])

    def test_cleaning_preledger_and_external_reference(self):
        from unittest.mock import patch
        from reader_app import historical_audio_cleanup
        with patch.object(self.service,"reader_shelf",None):
            self.clean_replace("山间很安静。","林间起雾了。")
        self.assertFalse(historical_audio_cleanup.listing(self.shelf,self.key)["scopes"])
        self.assertTrue(self.local(2)["found"])
        preview=self.orphan_preview()
        self.service.canonical_import("第一章 别处\n    山间很安静。","第二本",source="reader")
        self.assertEqual(self.get(self.retired).json()["items"],[])
        self.assertEqual(self.post(self.retired,preview).status_code,409)

    def test_cleaning_moves_unique_repair(self):
        from copy import copy
        speaker=copy(self.speaker)
        speaker.voice="v"
        asset=speaker.key("秋雨已经停了。")
        replacement="a"*64
        speaker.publish(replacement,sample())
        with self.shelf.connection() as db:
            db.execute("INSERT INTO shelf_sentence_audio VALUES(?,?,?,?,?,?)",(self.key,self.rev,0,2,asset,replacement))
        self.clean_replace("山间很安静。","林间起雾了。天色渐暗。")
        self.assertEqual(self.local(3)["key"],replacement)

    def orphan_preview(self):
        response=self.get(self.retired)
        self.assertTrue(response.ok,response.text)
        items=response.json()["items"]
        self.assertEqual(len(items),1,items)
        response=self.post(self.retired,dict(items[0],action="preview"))
        self.assertTrue(response.ok,response.text)
        return dict(response.json(),action="delete",confirm=True)

    def test_retired_revert_protection_and_cleanup(self):
        old="山间很安静。"
        self.edit(old,"山间很幽静。")
        preview=self.orphan_preview()
        self.assertEqual(preview["text"],old)
        self.edit("山间很幽静。",old)
        self.assertTrue(self.local(1)["found"])
        self.assertEqual(self.get(self.retired).json()["items"],[])
        self.assertEqual(self.post(self.retired,preview).status_code,409)
        self.edit(old,"山间很幽静。")
        preview=self.orphan_preview()
        self.service.canonical_import("第一章 别处\n    山间很安静。","第二本",source="reader")
        self.assertEqual(self.post(self.retired,preview).status_code,409)
        self.assertTrue((self.folder/"c0000-001.wav").exists())

    def test_retired_sentence_cache_counts_only_matching_span(self):
        from reader_app.clips import stamp
        self.edit("山间很安静。","山间很幽静。")
        path=self.folder/"c0000-001.wav"
        mp=path.with_suffix(".json")
        manifest=json.loads(mp.read_text())
        seg=manifest["segments"][0]
        manifest["segments"]=[dict(seg,part_count=2,part_index=i,start_ms=i*50,duration_ms=50) for i in range(2)]
        manifest["segment_count"]=2
        mp.write_text(json.dumps(manifest))
        with self.shelf.connection() as db:
            fid=db.execute("INSERT INTO clip_files(book,corpus,filename,stamp) VALUES(?,?,?,?)",
                           (self.key,"legacy",path.name,stamp(path))).lastrowid
            db.executemany("INSERT INTO clips VALUES(?,?,?,?)",[(fid,"old",0,100),(fid,"other",100,200)])
        row,=self.get(self.retired).json()["items"]
        self.assertEqual((row["occurrences"],row["cached_clips"],row["wavs"]),(1,1,0))
        with self.shelf.connection() as db:
            db.execute("UPDATE clip_files SET stamp='obsolete' WHERE id=?",(fid,))
        row,=self.get(self.retired).json()["items"]
        self.assertEqual((row["occurrences"],row["cached_clips"]),(1,0))

    def test_retired_batch_cache_and_scope(self):
        from reader_app.clips import stamp
        from reader_app import local_occurrence, edit_audio
        import hashlib
        self.get(self.path+"/edition")
        old_rev=self.rev
        old=self.folder/"c0000-001.wav"
        keep=self.folder/"c0000-002.wav"
        cache=self.shelf.dir/".cache"/"readaloud-audio"
        cache.mkdir(parents=True,exist_ok=True)
        def converted(path):
            key=hashlib.sha1(("m4a|"+str(path.resolve())).encode()).hexdigest()[:16]
            return cache/(path.stem+"-"+key+".m4a")
        with self.shelf.connection() as db:
            for path in (old,keep):
                converted(path).write_bytes(b"cache")
                fid=db.execute("INSERT INTO clip_files(book,corpus,filename,stamp) VALUES(?,?,?,?)",
                               (self.key,"legacy",path.name,stamp(path))).lastrowid
                db.execute("INSERT INTO clips VALUES(?,?,?,?)",(fid,path.stem,0,100))
        self.edit("山间很安静。","山间很幽静。")
        self.edit("月亮升起了。","月亮落下了。",ci=1,pos=0)
        ids=[r["id"] for r in self.get(self.retired).json()["items"]]
        self.assertEqual(len(ids),2)
        def preview(selected):
            return self.post(self.retired,dict(action="preview",book=self.key,ids=selected))
        for bad in ([],ids+ids,ids+["a"*64]):
            self.assertEqual(preview(bad).status_code,409)
        token=preview(ids).json()["token"]
        self.assertEqual(self.post(self.retired,dict(action="delete",book=self.key,ids=ids[:1],confirm=True,token=token)).status_code,409)
        self.assertTrue(old.exists())
        for path in (old,keep):
            mp=path.with_suffix(".json")
            self.assertTrue(edit_audio._positions(mp,edit_audio._file_stamp(mp)))
        plan=preview(ids).json()
        self.assertEqual((plan["occurrences"],plan["cached_clips"],plan["wavs"]),(2,1,0))
        self.assertEqual((plan["clip_rows"],plan["cache_files"],plan["chapters"]),(1,1,2))
        result=self.post(self.retired,dict(plan,action="delete",confirm=True,ids=ids[::-1]))
        self.assertTrue(result.ok,result.text)
        self.assertNotIn((id(self.shelf),self.key,old_rev),local_occurrence._GEOMETRY)
        self.assertNotIn(old.with_suffix(".json"),edit_audio._position_cache)
        self.assertIn(keep.with_suffix(".json"),edit_audio._position_cache)
        self.assertFalse(old.exists() or converted(old).exists() or (self.folder/"c0001-000.wav").exists())
        self.assertTrue(keep.exists() and converted(keep).exists() and self.local(2)["found"])
        with self.shelf.connection() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT asset FROM clips")],[keep.stem])

    def test_retired_batch_isolated_by_book(self):
        self.edit("山间很安静。","山间很幽静。")
        self.edit("月亮升起了。","月亮落下了。",ci=1,pos=0)
        first=self.key
        self.prepare_book(self.service.canonical_import("第一章 河畔\n    小河向东流去。芦苇轻轻摇晃。","河畔",source="reader"))
        self.edit("芦苇轻轻摇晃。","芦苇随风摇晃。")
        items=self.get(self.retired).json()["items"]
        self.assertEqual(len(items),3)
        mixed=dict(action="preview",book=first,ids=[r["id"] for r in items])
        self.assertEqual(self.post(self.retired,mixed).status_code,409)
        selection=dict(mixed,ids=[r["id"] for r in items if r["book"]==first])
        plan=self.post(self.retired,selection).json()
        result=self.post(self.retired,dict(plan,action="delete",confirm=True))
        self.assertTrue(result.ok,result.text)
        self.assertEqual(self.get(self.retired).json()["items"],[r for r in items if r["book"]==self.key])
        self.assertEqual((self.folder/"c0000-001.wav").read_bytes(),sample())

    def test_retired_batch_recheck_all_books(self):
        self.edit("山间很安静。","山间很幽静。")
        self.edit("月亮升起了。","月亮落下了。",ci=1,pos=0)
        ids=[r["id"] for r in self.get(self.retired).json()["items"]]
        preview=self.post(self.retired,dict(action="preview",book=self.key,ids=ids)).json()
        self.service.canonical_import("第一章 别处\n    山间很安静。","第二本",source="reader")
        self.assertEqual(self.post(self.retired,dict(preview,action="delete",confirm=True)).status_code,409)
        self.assertTrue((self.folder/"c0000-001.wav").exists() and (self.folder/"c0001-000.wav").exists())

    def test_retired_single_wav_and_repairs(self):
        from copy import copy
        old="山间很安静。"
        speaker=copy(self.speaker)
        speaker.voice="v"
        asset=speaker.key(old)
        replacement="a"*64
        with self.shelf.connection() as db:
            for a in (asset,replacement):
                speaker.publish(a,sample())
                db.execute("INSERT INTO shelf_speech VALUES(?,?)",(self.key,a))
            db.execute("INSERT INTO shelf_sentence_audio VALUES(?,?,?,?,?,?)",(self.key,self.rev,0,1,asset,replacement))
        self.edit(old,"山间很幽静。")
        preview=self.orphan_preview()
        self.assertEqual(preview["wavs"],2)
        result=self.post(self.retired,preview)
        self.assertTrue(result.ok,result.text)
        self.assertFalse(speaker.path(asset).exists())
        self.assertFalse(speaker.path(replacement).exists())
        self.assertFalse((self.folder/"c0000-001.wav").exists())
        self.assertTrue(self.local(0)["found"] and self.local(2)["found"])
        self.assertEqual(self.get(self.retired).json()["items"],[])
        self.assertEqual(self.post(self.retired,preview).status_code,409)

    def test_retired_pool_trim_and_rollback(self):
        import os
        from pathlib import Path
        from unittest.mock import patch
        from reader_app.local_pool_migration import _owner
        from reader_app import retired_audio
        import numpy as np
        from synthesis.src.novel_tts.services.asset_pool import AssetPool
        root=Path(self.tempdir.name)/"synthesis"
        self.enterContext(patch.dict(os.environ,{"NOVEL_TTS_DATA_DIR":str(root)}))
        pool=AssetPool(root/"readaloud"/"asset-pool")
        folder=self.folder/"voices"/"second"
        folder.mkdir(parents=True)
        index=json.loads((self.folder/"index.json").read_text())
        index.update(voice_id="second",variant_id="second-s0100")
        ch=index["chapters"][0]
        index["chapters"]=[ch]
        segments=[]
        for i,ck in enumerate(ch["chunks"]):
            m=json.loads((self.folder/ck["manifest"]).read_text())
            segments.append(dict(m["segments"][0],start_ms=100*i))
        mp=folder/"c0000-000.json"
        recipe=pool.prepare(np.repeat(np.array([.1,.2,.3],np.float32),2400),24000,
                            [dict(start=i*2400,count=2400,key=str(i)) for i in range(3)],fmt="wav")
        pool.publish(_owner(mp),"1",recipe)
        ck=dict(ch["chunks"][0],count=3,duration_ms=300)
        ch["chunks"]=[ck]
        manifest=dict(ck,chapter=0,chunk=0,voice_id="second",variant_id="second-s0100",
                      sample_rate=24000,segment_count=3,segments=segments,storage_kind="pool_manifest_v1",
                      pool=recipe,pool_generation="1",pool_owner=_owner(mp))
        mp.write_text(json.dumps(manifest))
        (folder/"index.json").write_text(json.dumps(index))
        self.edit("山间很安静。","山间很幽静。")
        preview=self.orphan_preview()
        self.assertEqual(preview["removed_refs"],1)
        pool.publish("other-book","1",recipe)
        self.assertEqual(self.get(self.retired).json()["items"],[])
        self.assertEqual(self.post(self.retired,preview).status_code,409)
        pool.release("other-book","1")
        self.edit("春风吹来了。","春风又来了。",pos=0)
        def batch_preview():
            ids=[r["id"] for r in self.get(self.retired).json()["items"]]
            response=self.post(self.retired,dict(action="preview",book=self.key,ids=ids))
            self.assertTrue(response.ok,response.text)
            return dict(response.json(),action="delete",confirm=True)
        preview=batch_preview()
        self.assertEqual((preview["removed_refs"],preview["blocks"]),(2,3))
        original=retired_audio.atomic_write_bytes
        def fail(path,data):
            if path==mp:
                raise OSError("test failure")
            original(path,data)
        with patch.object(retired_audio,"atomic_write_bytes",fail):
            self.assertEqual(self.post(self.retired,preview).status_code,409)
        self.assertTrue(pool.validate_manifests([manifest])[0])
        self.assertEqual(json.loads(mp.read_text()),manifest)
        self.assertTrue((self.folder/"c0000-001.wav").is_file())
        result=self.post(self.retired,batch_preview())
        self.assertTrue(result.ok,result.text)
        changed=json.loads(mp.read_text(encoding="utf8"))
        self.assertEqual([s["index"] for s in changed["segments"]],[2])
        self.assertEqual(changed["segments"][0]["start_ms"],0)
        self.assertEqual(len(changed["pool"]["parts"]),1)
        self.assertTrue(pool.validate_manifests([changed])[0])
        self.assertEqual(len(pool.read(changed["pool"])),2400)
        self.assertEqual(self.get(self.retired).json()["items"],[])

    def test_retired_preledger_and_old_index_versions(self):
        import shutil
        from reader_app import edit_audio
        prior=self.folder/"voices"/"older"
        prior.mkdir(parents=True)
        index=json.loads((self.folder/"index.json").read_text())
        index.update(book_md5="f"*32,book_id="bk_"+"f"*32)
        (prior/"index.json").write_text(json.dumps(index))
        for ch in index["chapters"]:
            for ck in ch["chunks"]:
                for field in ("file","manifest"):
                    shutil.copyfile(self.folder/ck[field],prior/ck[field])
        self.edit("山间很安静。","山间很幽静。")
        with self.shelf.connection() as db:
            state=edit_audio.load(db,self.key,self.rev)
            state.pop("retired")
            edit_audio.save(db,self.key,self.rev,state)
        preview=self.orphan_preview()
        self.assertEqual(preview["versions"],2)
        self.assertEqual(preview["occurrences"],2)
        result=self.post(self.retired,preview)
        self.assertTrue(result.ok,result.text)
        for folder in (prior,self.folder):
            self.assertFalse((folder/"c0000-001.wav").exists())
            self.assertFalse((folder/"c0000-001.json").exists())
            self.assertEqual((folder/"c0000-002.wav").read_bytes(),sample())
        self.edit("山间很幽静。","山间很安静。")
        self.assertFalse(self.local(1)["found"])
        self.assertTrue(self.local(0)["found"] and self.local(2)["found"])
        self.assertEqual(self.get(self.queue).json()["items"][0]["sentences"],[{"position":1,"text":"山间很安静。"}])

    def test_retired_download_cache_after_revert(self):
        calls=self.start_tts()
        self.edit("山间很安静。","山间很幽静。")
        self.assertEqual(self.batch()["job"]["status"],"completed")
        wav=self.speaker.path(self.local(1)["key"])
        self.edit("山间很幽静。","山间很安静。")
        preview=self.orphan_preview()
        self.assertEqual((preview["text"],preview["wavs"],preview["blocks"]),("山间很幽静。",1,0))
        result=self.post(self.retired,preview)
        self.assertTrue(result.ok,result.text)
        self.assertFalse(wav.exists())
        self.assertTrue(self.local(1)["found"])
        self.assertEqual(calls,[["山间很幽静。"]])
