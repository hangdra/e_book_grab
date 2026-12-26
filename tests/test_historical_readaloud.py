"""Actual UI + old physical and migrated virtual playback in two canonical volumes."""
import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode
import numpy as np

from tests.test_service import ApiTestBase
from tests import test_local_reader_migration as fixtures
from ebook_crawler.canonical import reader_snapshot
from reader_app import bookid,local_pool_migration as migration,historical_audio
from synthesis.src.novel_tts.services.book_import import chapter_sentences
from synthesis.src.novel_tts.platform import audio


class HistoricalReadaloudTest(ApiTestBase):
    def setUp(self):
        super().setUp()
        if not audio.ffmpeg_available():self.skipTest("requires ffmpeg")
        self.root=Path(self.tempdir.name);self.svc=self.service;self.admin=self.admin_server
        self.enterContext(patch.dict(os.environ,NOVEL_TTS_DATA_DIR=str(self.root/"pool-data")))
        self.snap=self.svc.canonical_import("第一卷 春\n第一章 测试\n    春风吹来了。山间很安静。\n    秋雨已经停了。\n第二卷 夏\n第二章 测试\n    阳光照下来。鸟儿在歌唱。\n    夜晚很安静。\n","历史朗读联调",source="migration")
        self.work=self.snap["work_id"]
        self.admin.library.ensure_canonical_views()
        self.book=self.admin.library.get_book_raw(self.work)
        self.root_audio=self.admin.library.resolve_audio(self.book);self.root_audio.mkdir(parents=True)
        self.current=reader_snapshot(self.svc,self.work)
        self.assertEqual(len(self.current["volumes"]),2)
        self.ss=chapter_sentences(self.current["chapters"][0])
        self.url=self.base_url+"/api/library/books/"+self.work+"/audio-migration"
        self.entry=self.base_url+"/api/library/books/"+self.work+"/readaloud"
        self.admin.library.set_progress(dict(book_id=self.work,chapter=1,frac=0))
        self.admin.library.merge_bookmarks(dict(book_id=self.work,bookmarks=[dict(id="old-marker",chapter=0,sentence=1,text=self.ss[1],createdAt="2026-12-01T00:00:00Z")]))
        self.before=self.svc.canonical_snapshot(self.work)
        self.old,self.physical=self.make_audio_fixture()

    def make_audio_fixture(self):
        rows=[];physical=[];old_texts=[]
        for ci,ch in enumerate(self.current["chapters"]):
            ss=chapter_sentences(ch);self.assertEqual(len(ss),3)
            old=["".join(ss[:2]),ss[2]];old_texts.append("\n".join(old))
            durs=[800,480];pcm=(np.sin(np.arange(1280*24,dtype=np.float32)*.04)*.07).astype(np.float32)
            af=self.root_audio/f"c{ci:04d}-000.m4a";audio.save_encoded(af,pcm,24000,"m4a",24000)
            segs=[];start=0
            for i,(text,duration) in enumerate(zip(old,durs)):
                segs.append(dict(index=i,part_index=0,part_count=1,text=text,n_text=text,raw_text=text,sentence_text=text,
                   md5=bookid.sentence_md5(text),start_ms=start,duration_ms=duration,pause_after_ms=0,kind="narration"))
                start+=duration
            manifest=dict(chapter=ci,chunk=0,first=0,count=2,segment_version=2,segment_count=2,
                duration_ms=1280,sample_rate=24000,format="m4a",ext="m4a",bitrate=24000,
                bytes=af.stat().st_size,variant_id="v_test-s0100",voice_id="v_test",voice_name="旧音色",segments=segs,pause_in_audio=True)
            mp=af.with_suffix(".json");migration._write(mp,manifest);physical.append((af,mp))
            rows.append(dict(index=ci,title=ch["title"],md5=bookid.chapter_md5(old),chunks=[dict(index=0,first=0,count=2,duration_ms=1280,
                        bytes=af.stat().st_size,file=af.name,manifest=mp.name)]))
        md5=bookid.book_md5_from_chapter_texts(old_texts)
        idx=dict(version=1,book_id="bk_"+md5,book_md5=md5,name="旧版本",variant_id="v_test-s0100",voice_id="v_test",voice_name="旧音色",chapters=rows)
        migration._write(self.root_audio/"index.json",idx)
        return idx,physical

    def get(self,path):
        r=self.session.get(path,timeout=10);self.assertEqual(r.status_code,200,r.text[:500]);return r.json()

    def proof(self):
        rows=self.get(self.entry+"/history")["historical"];self.assertEqual(len(rows),1)
        token=rows[0]["token"];base=self.entry+"/history/"+token
        edition=self.get(base+"/edition")
        self.assertEqual(edition["book_md5"],self.old["book_md5"])
        self.assertEqual(edition["volumes"],self.current["volumes"])
        self.assertEqual([(c["title"],c["vol"],c["text"]) for c in edition["chapters"]],
                         [(c["title"],c["vol"],c["text"]) for c in self.current["chapters"]])
        self.assertEqual(edition["chapters"][0]["sentence_lines"],[[self.ss[0]+self.ss[1]],[self.ss[2]]])
        self.assertFalse(edition["historical_text_diff"])
        query=urlencode(dict(chapter=1,position=1,revision=edition["current_revision"]))
        row=self.get(base+"/sentence?"+query)
        self.assertEqual((row["start_ms"],row["end_ms"]),(800,1280))
        return token,base,row,edition["current_revision"]

    def test_http_verified_historical_physical_and_virtual_after_update(self):
        token,base,row,rev=self.proof()
        af,mp=self.physical[1]
        self.assertEqual(self.session.get(self.base_url+row["url"],timeout=8).content,af.read_bytes())
        self.assertEqual(self.session.get(base+"/audio/other.m4a?revision="+rev,timeout=8).status_code,404)
        self.assertEqual(self.session.get(self.entry+"/index.json?voice=legacy",timeout=8).status_code,409)
        saved=mp.read_bytes();manifest=json.loads(saved);manifest["segments"][0]["sentence_text"]="不同版本。";mp.write_text(json.dumps(manifest),encoding="utf8")
        self.assertEqual(self.session.get(base+"/sentence?chapter=1&position=0&revision="+rev,timeout=8).status_code,409)
        mp.write_bytes(saved)
        state=fixtures.LocalReaderMigrationTest.launch(self);self.assertEqual(state["job"]["status"],"completed",state)
        self.assertFalse(af.exists());token2,base2,row2,_=self.proof();self.assertEqual(token2,token);self.assertEqual(row2,row)
        r=self.session.get(self.base_url+row2["url"],headers={"Range":"bytes=0-63"},timeout=8)
        self.assertEqual(r.status_code,206);self.assertTrue(r.content.startswith(b"RIFF"))
        self.assertEqual(self.svc.canonical_snapshot(self.work)["book_id"],self.before["book_id"])
        self.assertEqual(self.admin.library.list_progress()["items"]["lib:"+self.work]["chapter"],1)
        self.assertEqual(self.admin.library.list_bookmarks("lib:"+self.work)["bookmarks"][0]["text"],self.ss[1])
        updated=self.svc.canonical_commit(self.work,self.before["revision"],self.before["text"].replace("秋雨","冬雪"))
        self.assertEqual(self.session.get(base+"/sentence?chapter=0&position=0&revision="+rev,timeout=8).status_code,409)
        self.assertEqual(self.session.get(base+"/edition",timeout=8).status_code,409)

    def test_mismatch_and_punctuation_only_layout(self):
        proof=historical_audio._prove(self.root_audio,self.old,historical_audio._file_stamp(self.root_audio/"index.json"))
        current=self.admin.library.edition(self.work)
        proof["chapters"][0]["sentences"][0]=proof["chapters"][0]["sentences"][0].replace("。","",1)
        chapters,changed=historical_audio._canonical_layout(current,proof)
        self.assertEqual(changed,[0]);self.assertEqual(chapters[0]["text"],current["chapters"][0]["text"])
        proof["chapters"][0]["sentences"][0]="错误的正文"
        with self.assertRaisesRegex(ValueError,"正文"):historical_audio._canonical_layout(current,proof)
        proof["chapters"][0]["title"]="错误的标题"
        with self.assertRaisesRegex(ValueError,"标题"):historical_audio._canonical_layout(current,proof)

    def test_chromium_select_existing_voice_preserve_toc_before_after_update(self):
        from tests.manage_cdp import chromium,connect
        from tests.test_batch_progress_layout import CDP
        browser=chromium()
        if not browser:self.skipTest("Chromium absent")
        profile=self.root/"history-chrome";op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        proc=subprocess.Popen([browser,"--headless=new","--disable-gpu","--disable-background-networking","--no-first-run",
              "--no-default-browser-check","--disable-extensions","--no-proxy-server","--mute-audio","--autoplay-policy=no-user-gesture-required",
              "--user-data-dir="+str(profile),"--remote-debugging-port=0","about:blank"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            end=time.monotonic()+12
            while not (profile/"DevToolsActivePort").exists() and time.monotonic()<end:time.sleep(.05)
            port=(profile/"DevToolsActivePort").read_text().splitlines()[0]
            tab=next(x for x in json.load(op.open("http://127.0.0.1:"+port+"/json/list",timeout=5)) if x["type"]=="page")
            with connect(tab["webSocketDebuggerUrl"],proxy=None) as ws:
                c=CDP(ws);c.call("Runtime.enable");c.call("Page.enable")
                c.call("Page.addScriptToEvaluateOnNewDocument",source="""window.__historicalAudio=[];const NativeAudio=window.Audio;
                window.Audio=function(...args){const a=new NativeAudio(...args);window.__historicalAudio.push(a);return a;};
                window.Audio.prototype=NativeAudio.prototype;
                window.__historicalRequests=[];const originalFetch=window.fetch;
                window.fetch=function(input,options){window.__historicalRequests.push([String(input),String(options?.method||'GET')]);return originalFetch.apply(this,arguments)};""")
                c.call("Page.navigate",url=self.base_url+"/ds2V2.html?book="+self.work)
                toc="Array.from(document.querySelectorAll('.toc-vol,.toc-item')).map(x=>[x.classList.contains('toc-vol'),x.textContent,x.dataset.v||'',x.dataset.i||''])"
                c.until("document.querySelector('#ttsVoice optgroup[label^=\"本地朗读数据\"] option[value^=\"history:\"]')!==null")
                c.until("document.querySelector('.sent[data-s=\"0\"]')?.textContent==='阳光照下来。'")
                structure=c.js(toc);self.assertGreaterEqual(len(structure),2)
                for migrated in (False,True):
                    c.until("document.querySelector('#ttsVoice option[value^=\"history:\"]')!==null")
                    self.assertFalse(c.js("!!document.querySelector('#historicalReadaloud')"))
                    c.js("(()=>{const e=document.querySelector('#ttsVoice');e.value=e.querySelector('option[value^=\"history:\"]').value;e.dispatchEvent(new Event('change'));})()")
                    c.until("document.querySelector('#bookIdentity').textContent.includes('历史分句')&&document.querySelector('.sent[data-s=\"0\"]')?.textContent==='阳光照下来。鸟儿在歌唱。'")
                    self.assertEqual(c.js(toc),structure)
                    self.assertTrue(c.js("document.querySelector('#btnGen').disabled&&document.querySelector('#btnBookmark').disabled&&document.querySelector('#editMode').hidden"))
                    c.js("window.__historicalRequests=[];document.querySelector('.sent[data-s=\"1\"]').click()")
                    c.until("window.__historicalAudio.some(a=>a.src.includes('/readaloud/history/')&&a.readyState>=2)")
                    c.until("window.__historicalAudio.some(a=>a.src.includes('/readaloud/history/')&&a.currentTime>0.8)")
                    self.assertTrue(c.js("window.__historicalRequests.some(r=>r[0].includes('/readaloud/history/')&&r[0].includes('/sentence?'))"))
                    self.assertFalse(c.js("window.__historicalRequests.some(r=>r[1]!=='GET'&&/progress|bookmarks|sentence-audio|tts|job/.test(r[0]))"))
                    c.js("(()=>{const e=document.querySelector('#ttsVoice');e.value='current:';e.dispatchEvent(new Event('change'));})()")
                    c.until("!document.querySelector('#bookIdentity').textContent.includes('历史分句')&&document.querySelector('.sent[data-s=\"0\"]')?.textContent==='阳光照下来。'")
                    self.assertTrue(c.js("!document.querySelector('#btnGen').disabled&&!document.querySelector('#btnBookmark').disabled"))
                    self.assertEqual(c.js(toc),structure)
                    if not migrated:
                        state=fixtures.LocalReaderMigrationTest.launch(self);self.assertEqual(state["job"]["status"],"completed",state)
                self.assertFalse(c.errors,c.errors)
                self.assertEqual(self.svc.canonical_snapshot(self.work)["book_id"],self.before["book_id"])
                self.assertEqual(self.admin.library.list_bookmarks("lib:"+self.work)["bookmarks"][0]["text"],self.ss[1])
        finally:
            proc.terminate();proc.wait(12)
