"""Managed sentence playback uses verified local occurrence, then explicit/auto historical geometry."""
import json
import subprocess
import time
import urllib.request
from urllib.parse import urlencode
from unittest.mock import patch
from tests import test_historical_readaloud as history
from tests import test_local_reader_migration as fixtures


class ReaderLocalFirstTests(history.HistoricalReadaloudTest):
    # Reuse fixture, not the independent historical regression tests.
    test_http_verified_historical_physical_and_virtual_after_update=None
    test_mismatch_and_punctuation_only_layout=None
    test_chromium_select_existing_voice_preserve_toc_before_after_update=None

    def local(self,chapter,pos,**extra):
        r=self.session.post(self.base_url+"/api/library/books/"+self.work+"/local-sentence-audio",
            json=dict(chapter=chapter,position=pos,revision=self.before["revision"],voice="remote-explicit",speed=1,**extra),timeout=10)
        self.assertEqual(r.status_code,200,r.text[:500]);return r.json()

    def test_local_lookup_ignores_wrong_historical_then_exact_current_after_update(self):
        # The old index has a different geometry. Current-local may not use it.
        self.assertFalse(self.local(1,0)["found"])
        state=fixtures.LocalReaderMigrationTest.launch(self);self.assertEqual(state["job"]["status"],"completed",state)
        with patch.object(self.admin.library.clips,"refresh",side_effect=AssertionError("whole library scan forbidden")):
            gap=self.local(1,0,until=3)
            self.assertEqual(gap["first_local"],2, gap)
            self.assertFalse(self.local(1,1)["found"])
            hit=self.local(1,2);self.assertTrue(hit["found"],hit)
            self.assertEqual(hit["voice_id"],"v_test")
            self.assertEqual((hit["start_ms"],hit["end_ms"]),(0,480))
            response=self.session.get(self.base_url+hit["url"],headers={"Range":"bytes=0-63"},timeout=8)
            self.assertEqual(response.status_code,206);self.assertEqual(response.content[:4],b"RIFF")
            self.assertEqual(self.local(1,2,until=3)["first_local"],2)
        self.assertEqual(self.svc.canonical_snapshot(self.work)["book_id"],self.before["book_id"])

    def test_actual_chromium_click_auto_current_then_history_and_resume(self):
        from tests.manage_cdp import chromium,connect
        from tests.test_batch_progress_layout import CDP
        browser=chromium()
        if not browser:self.skipTest("Chromium absent")
        # Update yields exact last sentence under current geometry and the
        # first two canonical sentences under one historical audio sentence.
        state=fixtures.LocalReaderMigrationTest.launch(self);self.assertEqual(state["job"]["status"],"completed",state)
        profile=self.root/"local-first-chrome";op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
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
                c.call("Page.addScriptToEvaluateOnNewDocument",source="""window.__localAudio=[];const NativeAudio=window.Audio;
                window.Audio=function(...args){const a=new NativeAudio(...args);window.__localAudio.push(a);return a;};window.Audio.prototype=NativeAudio.prototype;
                window.__localRequests=[];const originalFetch=window.fetch;
                window.fetch=function(input,options){window.__localRequests.push([String(input),String(options?.method||'GET'),String(options?.body||'')]);return originalFetch.apply(this,arguments)};""")
                c.call("Page.navigate",url=self.base_url+"/ds2V2.html?book="+self.work)
                c.until("document.querySelector('.sent[data-s=\"2\"]')?.textContent==='夜晚很安静。'")
                c.until("document.querySelector('#ttsVoice option[value^=\"history:\"]')!==null")
                self.assertFalse(c.js("!!document.querySelector('#btnOpen2')"))
                self.assertTrue(c.js("!!document.querySelector('#btnOpen')"))
                c.js("window.__localRequests=[];document.querySelector('.sent[data-s=\"2\"]').click()")
                c.until("window.__localAudio.some(a=>a.src.includes('local_revision=')&&a.currentTime>0)")
                self.assertFalse(c.js("document.querySelector('#bookIdentity').textContent.includes('历史分句')"))
                # Clicking middle current sentence (missing from current scope)
                # maps to old combined sentence in the same current chapter.
                c.js("document.querySelector('.sent[data-s=\"1\"]').click()")
                c.until("document.querySelector('#bookIdentity').textContent.includes('历史分句')&&document.querySelector('.sent[data-s=\"0\"]')?.textContent==='阳光照下来。鸟儿在歌唱。'")
                c.until("window.__localAudio.some(a=>a.src.includes('/readaloud/history/')&&a.currentTime>0)")
                self.assertTrue(c.js("document.querySelector('#ttsVoice').value.startsWith('history:')"))
                # Pause/resume uses the same local audio; no remote TTS request.
                c.js("document.querySelector('#ttsPlay').click()")
                c.until("document.querySelector('#ttsPlay').title==='继续朗读'")
                self.assertTrue(c.js("window.__localAudio.some(a=>a.src.includes('/readaloud/history/')&&a.paused)"))
                c.js("document.querySelector('#ttsPlay').click()")
                c.until("document.querySelector('#ttsPlay').title==='暂停朗读'")
                self.assertFalse(c.js("window.__localRequests.some(r=>r[1]==='POST'&&/\\/api\\/v1\\/tts|\\/sentence-audio$/.test(r[0]))"))
                self.assertFalse(c.errors,c.errors)
        finally:
            proc.terminate();proc.wait(12)
