"""Isolated bounded live prefetch regression, no real book/GPU/cache mutations."""
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"synthesis"/"src"))


class PrefetchTests(unittest.TestCase):
    def setUp(self):
        from novel_tts.services.live_prefetch import LivePrefetch
        self.busy=threading.Event()
        self.entered=threading.Event()
        self.release=threading.Event()
        self.calls=[]
        self.hits={}
        self.hold_text=None
        def lookup(task): return self.hits.get(task.text)
        def generate(tasks,emit,fail,stop):
            self.calls.append([t.text for t in tasks])
            if self.hold_text in self.calls[-1]:
                self.entered.set()
                if not self.release.wait(3):
                    raise TimeoutError()
            for i,t in enumerate(tasks):
                if stop():
                    break
                if t.text=="bad":
                    fail(i,{"reason":"duration_too_long"})
                else:
                    emit(i,SimpleNamespace(cached=False, text=t.text))
        self.d=LivePrefetch(lookup,generate,self.busy.is_set,ttl=15)
        self.sid="0123456789abcdef12345678"
        self.sid2="9876543210fedcba87654321"
        self.addCleanup(self.d.close)
        self.addCleanup(self.release.set)

    def wait(self,pred):
        end=time.monotonic()+4
        while time.monotonic()<end:
            if pred():
                return
            time.sleep(.01)
        self.fail("prefetch condition timed out")

    def create(self,rows,sid=None,before="",after=""):
        return self.d.create(sid or self.sid,[(str(i),v) for i,v in enumerate(rows)],
                             {}, "config",before,after)["window_id"]

    def status(self,w,sid=None):
        return self.d.status(w,sid or self.sid)

    def test_cold_window_single_batch_and_scope(self):
        self.hold_text="tail"
        w=self.create(["first","tail","bad","last"])
        self.wait(self.entered.is_set)
        self.assertEqual(self.calls,[["first","tail","bad","last"]])
        self.assertFalse(self.status(w)["complete"])
        with self.assertRaises(KeyError):
            self.d.get_result(w,self.sid2,"0")
        with self.assertRaises(LookupError):
            self.d.get_result(w,self.sid,"0")
        self.release.set()
        self.wait(lambda:self.status(w)["status"]=="done")
        snapshot=self.status(w)
        self.assertTrue(snapshot["complete"])
        self.assertEqual([i["status"] for i in snapshot["items"]],
                         ["ready","ready","failed","ready"])
        self.assertFalse(snapshot["items"][0]["available_immediately"])
        self.assertEqual(self.d.get_result(w,self.sid,"0").text,"first")
        w2=self.create(["first","tail","bad","last"])
        self.assertTrue(self.status(w2)["items"][0]["available_immediately"])
        # A preceding window's ready occurrence is immediately available,
        # not mislabeled as a persistent disk cache hit.
        self.assertFalse(self.status(w2)["items"][0]["cached"])

    def test_same_session_refresh_and_cancel_while_formal(self):
        self.busy.set()
        self.hits["first"]=SimpleNamespace(cached=True,text="first")
        w=self.create(["first","next","never"])
        self.wait(lambda:self.status(w)["items"][0]["status"]=="ready")
        self.assertEqual(self.status(w)["status"],"waiting")
        self.assertEqual(self.calls,[])
        w2=self.create(["next","new"],before="first")
        self.assertEqual(self.status(w)["status"],"cancelled")
        self.assertEqual(self.d.get_result(w,self.sid,"0").text,"first")
        self.d.cancel(w2,self.sid)
        self.busy.clear()
        time.sleep(.1)
        self.assertEqual(self.calls,[])

    def test_cross_session_coalesce_and_new_foreground_preempts_tail(self):
        self.hold_text="hold"
        w=self.create(["first","hold","abandon"])
        self.wait(self.entered.is_set)
        w2=self.create(["first","hold","abandon"],sid=self.sid2)
        w3=self.create(["urgent"],sid=self.sid)
        self.release.set()
        self.wait(lambda:self.status(w3)["status"]=="done")
        self.wait(lambda:self.status(w2,self.sid2)["status"]=="done")
        self.assertEqual(self.calls[0],["first","hold","abandon"])
        self.assertEqual(self.calls[1],["urgent"])
        self.assertEqual(self.calls[2],["first","hold","abandon"])
        self.assertEqual(self.calls.count(["urgent"]),1)
        self.assertEqual(self.d.get_result(w2,self.sid2,"0").text,"first")

    def test_capacity_and_expiration(self):
        from novel_tts.services.live_prefetch import LivePrefetch, CapacityError
        d=LivePrefetch(lambda task:None,lambda *a:None,lambda:True,ttl=.03,max_windows=1,max_tasks=2)
        try:
            w=d.create(self.sid,[("a","first")],{},"config")["window_id"]
            with self.assertRaises(CapacityError):
                d.create(self.sid2,[("a","second")],{},"config")
            time.sleep(.05)
            with self.assertRaises(KeyError):
                d.status(w,self.sid)
            w2=d.create(self.sid2,[("a","second")],{},"config")["window_id"]
            self.assertEqual(d.status(w2,self.sid2)["status"],"waiting")
        finally:
            d.close()

    def test_api_session_isolation_ready_audio(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from novel_tts.api import speech
        from novel_tts.assets.model import VoiceAsset
        app=FastAPI()
        app.include_router(speech.router)
        # No real paths or model loaded; router exercises only public contracts.
        with tempfile.TemporaryDirectory(prefix="prefetch-test-") as tmp, \
             patch.dict(os.environ,{"NOVEL_TTS_DATA_DIR":tmp,"EBOOK_DATA_DIR":tmp}), \
             patch.object(speech,"_live_windows",self.d), \
             patch.object(speech.voice_service,"resolve",return_value=VoiceAsset("test","test","preset")), \
             patch.object(speech.library,"reader_profile",return_value={"format":"wav","bitrate":0}), \
             patch.object(speech,"_audio_response",return_value=speech.Response(content=b"test-wav",media_type="audio/wav")):
            client=TestClient(app)
            url="/api/v1/tts/prefetch"
            r=client.post(url,json={"session_id":self.sid,"items":[{"id":"a","text":"sentence"}]})
            self.assertEqual(r.status_code,200,r.text)
            w=r.json()["window_id"]
            self.wait(lambda:self.status(w)["status"]=="done")
            u=url+"/"+w
            self.assertEqual(client.get(u,params={"session_id":self.sid2}).status_code,404)
            self.assertEqual(client.get(u+"/audio",params={"session_id":self.sid2,"item_id":"a"}).status_code,404)
            result=self.d.get_result(w,self.sid,"a")
            result.audio=object()
            result.elapsed_ms=1
            r=client.get(u+"/audio",params={"session_id":self.sid,"item_id":"a"})
            self.assertEqual(r.status_code,200,r.text)
            self.assertEqual(r.content,b"test-wav")
            self.assertEqual(client.delete(u,params={"session_id":self.sid}).json()["status"],"cancelled")

    def test_actual_http_mixed_empty_window_and_next_window(self):
        import io
        import wave
        import numpy as np
        from dataclasses import replace
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from novel_tts.api import speech
        from novel_tts.services import synth,pool_corpus
        from novel_tts.services.live_prefetch import LivePrefetch
        app=FastAPI()
        app.include_router(speech.router)
        voice=synth.VoiceAsset("test","test","preset")
        calls=[]
        def generate(jobs,**kw):
            texts=[text for text,_ in jobs]
            calls.append(texts)
            return [np.full(960+ord(t[-2])%100,.1,dtype=np.float32) for t in texts]
        engine=SimpleNamespace(name="mock",synthesize_batch=generate)
        punctuation={0:"……",5:"！！！",11:"？！",19:"——",30:"。"}
        with tempfile.TemporaryDirectory(prefix="prefetch-empty-window-") as tmp, \
             patch.dict(os.environ,{"NOVEL_TTS_DATA_DIR":tmp,"NOVEL_TTS_CACHE_DIR":tmp+"/cache",
                    "EBOOK_DATA_DIR":tmp,"NOVEL_TTS_SHARED_POOL":"1","NOVEL_TTS_SENTENCE_VARIANTS":"1"}), \
             patch.object(speech.voice_service,"resolve",return_value=voice), \
             patch.object(speech.library,"reader_profile",return_value={"format":"wav","bitrate":0}), \
             patch.object(synth,"settings",replace(synth.settings,batch_size=32)), \
             patch.object(synth,"_engine_for",return_value=engine), \
             patch.object(synth.quality,"check_audio",return_value=synth.quality.QualityReport()), \
             patch.object(synth.quality,"seed_retries",return_value=0), \
             patch.object(synth,"_slow_rate",return_value=None):
            dispatcher=LivePrefetch(speech._live_lookup,speech._live_generate,
                self.busy.is_set,lookup_many=speech._live_lookup_many)
            try:
                with patch.object(speech,"_live_windows",dispatcher),TestClient(app) as client:
                    url="/api/v1/tts/prefetch"
                    def submit(texts):
                        r=client.post(url,json={"session_id":self.sid,"voice_id":"test",
                            "auto_markup":False,"items":[{"id":str(i),"text":t} for i,t in enumerate(texts)]})
                        self.assertEqual(r.status_code,200)
                        wid=r.json()["window_id"]
                        self.wait(lambda:dispatcher.status(wid,self.sid)["status"]=="done")
                        return url+"/"+wid,dispatcher.status(wid,self.sid)
                    mixed=[punctuation.get(i,"第一窗测试"+chr(0x4e00+i)+"。") for i in range(32)]
                    u,snap=submit(mixed)
                    self.assertTrue(snap["complete"])
                    for i,item in enumerate(snap["items"]):
                        if i in punctuation:
                            self.assertEqual((item["status"],item["error"]),("failed","empty_spoken_text"))
                            self.assertEqual(client.get(u+"/audio",params={"session_id":self.sid,"item_id":str(i)}).status_code,409)
                        else:
                            self.assertEqual(item["status"],"ready")
                    r=client.get(u+"/audio",params={"session_id":self.sid,"item_id":"1"})
                    self.assertEqual(r.status_code,200)
                    with wave.open(io.BytesIO(r.content)) as wav:self.assertGreater(wav.getnframes(),0)
                    self.assertEqual(len(calls),1)
                    self.assertEqual(set(calls[0]),{t for i,t in enumerate(mixed) if i not in punctuation})
                    nxt=["第二窗测试"+chr(0x4e00+i)+"。" for i in range(32)]
                    _,next_snap=submit(nxt)
                    self.assertTrue(all(i["status"]=="ready" for i in next_snap["items"]))
                    self.assertEqual([len(c) for c in calls],[27,32])
                    self.assertEqual(set(calls[1]),set(nxt))
                    self.assertEqual(pool_corpus.get_pool().stats()["pending_refs"],0)
            finally:dispatcher.close()

    def test_actual_shared_pool_http_core(self):
        import io
        import wave
        import numpy as np
        from dataclasses import replace
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from novel_tts.api import speech
        from novel_tts.services import synth,pool_corpus
        from novel_tts.services.live_prefetch import LivePrefetch
        app=FastAPI()
        app.include_router(speech.router)
        voice=synth.VoiceAsset("test","test","preset")
        calls=[]
        def generate(jobs,**kw):
            texts=[text for text,_ in jobs]
            calls.append(texts)
            return [np.full(960+len(t)*10,.1,dtype=np.float32) for t in texts]
        engine=SimpleNamespace(name="mock",synthesize_batch=generate)
        with tempfile.TemporaryDirectory(prefix="prefetch-real-test-") as tmp, \
             patch.dict(os.environ,{"NOVEL_TTS_DATA_DIR":tmp,"NOVEL_TTS_CACHE_DIR":tmp+"/cache",
                 "EBOOK_DATA_DIR":tmp,"NOVEL_TTS_SHARED_POOL":"1","NOVEL_TTS_SENTENCE_VARIANTS":"1"}), \
             patch.object(speech.voice_service,"resolve",return_value=voice), \
             patch.object(speech.library,"reader_profile",return_value={"format":"wav","bitrate":0}), \
             patch.object(synth,"settings",replace(synth.settings,batch_size=32)), \
             patch.object(synth,"_engine_for",return_value=engine), \
             patch.object(synth.quality,"check_audio",return_value=synth.quality.QualityReport()), \
             patch.object(synth.quality,"seed_retries",return_value=0), \
             patch.object(synth,"_slow_rate",return_value=None):
            dispatcher=LivePrefetch(speech._live_lookup,speech._live_generate,
                self.busy.is_set,lookup_many=speech._live_lookup_many)
            try:
                with patch.object(speech,"_live_windows",dispatcher):
                    client=TestClient(app)
                    url="/api/v1/tts/prefetch"
                    texts=["Sentence "+chr(0x4e00+i)+ "." for i in range(32)]
                    request={"session_id":self.sid,"voice_id":"test","auto_markup":False,
                       "sampling_params":{"seed":42},"items":[{"id":str(i),"text":t} for i,t in
                       enumerate(texts)]}
                    r=client.post(url,json=request)
                    self.assertEqual(r.status_code,200,r.text)
                    wid=r.json()["window_id"]
                    self.wait(lambda:dispatcher.status(wid,self.sid)["status"]=="done")
                    self.assertEqual(len(calls),1)
                    self.assertEqual(len(calls[0]),32)
                    self.assertEqual(set(calls[0]),set(texts))
                    self.assertTrue(dispatcher.status(wid,self.sid)["complete"])
                    self.assertFalse(dispatcher.status(wid,self.sid)["items"][0]["available_immediately"])
                    result=dispatcher.get_result(wid,self.sid,"0")
                    self.assertIsNone(result.audio)
                    r=client.get(url+"/"+wid+"/audio",params={"session_id":self.sid,"item_id":"0"})
                    self.assertEqual(r.status_code,200,r.text[:100] if r.status_code!=200 else "")
                    with wave.open(io.BytesIO(r.content)) as f:
                        self.assertEqual(f.getnframes(),result.sample_count)
                    self.assertEqual(r.headers["x-tts-voice"],"test")
                    self.assertEqual(pool_corpus.get_pool().stats()["pending_refs"],0)
                    self.assertEqual(list(Path(tmp).rglob("*.part")),[])
                    # New dispatcher / same persisted assets, formal task active:
                    # first cache hit is available without any inference.
                    dispatcher.close()
                    dispatcher=LivePrefetch(speech._live_lookup,speech._live_generate,
                         self.busy.is_set,lookup_many=speech._live_lookup_many)
                    self.busy.set()
                    with patch.object(speech,"_live_windows",dispatcher):
                        request["session_id"]=self.sid2
                        r=client.post(url,json=request)
                        wid2=r.json()["window_id"]
                        self.wait(lambda:dispatcher.status(wid2,self.sid2)["items"][0]["status"]=="ready")
                        self.assertTrue(dispatcher.status(wid2,self.sid2)["items"][0]["cached"])
                        self.assertTrue(dispatcher.status(wid2,self.sid2)["items"][0]["available_immediately"])
                        self.assertEqual(len(calls),1)
                        self.assertEqual(len(calls[0]),32)
                        self.assertEqual(set(calls[0]),set(texts))
            finally:
                dispatcher.close()

if __name__=="__main__":
    unittest.main()
