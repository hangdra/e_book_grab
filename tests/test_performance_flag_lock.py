"""Actual HTTP optimization configuration admission and writer-drain boundaries."""
from collections import deque
from dataclasses import replace
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

URL = "/api/v1/system/performance"
BATCH = "/api/v1/reader/batch/job"


class PerformanceFlagLockTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, NOVEL_TTS_DATA_DIR=str(self.temp/"tts"),
            NOVEL_TTS_CACHE_DIR=str(self.temp/"cache"), EBOOK_DATA_DIR=str(self.temp/"ebook"),
            NOVEL_TTS_TMP=str(self.temp/"tmp"), NOVEL_TTS_SHARED_POOL="1",
            NOVEL_TTS_AUTO_UNLOAD="0", NOVEL_TTS_SENTENCE_VARIANTS="1"))
        from novel_tts.engines import lifecycle, performance
        from novel_tts.services import library, synth
        from novel_tts.api import system, reader
        from novel_tts import batch_tuning
        self.lib, self.synth, self.lc, self.perf = library, synth, lifecycle, performance
        self.assertEqual(lifecycle.info()["active_scopes"], 0)
        for name, value in {"_GEN_LOCK":threading.Lock(), "_JOBS":{}, "_BATCH":None,
            "_BATCH_LOADED":True, "_BATCH_STOP":None, "_INDEX":None,
            "_STATS_CACHE":{}, "_SUMMARY_CACHE":{}, "_BOOK_CACHE":{}, "_VOICES_CACHE":{}}.items():
            self.enterContext(patch.object(library,name,value))
        self.enterContext(patch.object(performance,"_overrides",{}))
        self.enterContext(patch.object(performance,"_reset_at",0.0))
        self.enterContext(patch.object(performance,"_rows",deque(maxlen=32)))
        self.enterContext(patch.object(performance,"gpu_sample",return_value={}))
        self.enterContext(patch.object(system,"list_engines",return_value=[]))
        self.enterContext(patch.object(batch_tuning,"latest",return_value={}))
        app=FastAPI()
        app.include_router(system.router)
        app.include_router(reader.router)
        self.client=self.enterContext(TestClient(app,client=("127.0.0.1",50000)))
        self.remote=self.enterContext(TestClient(app,client=("192.0.2.1",50000)))

    def get(self, editable, client=None, **kwargs):
        r=(client or self.client).get(URL,**kwargs)
        self.assertEqual(r.status_code,200,r.text)
        d=r.json()
        self.assertIs(d["editable"],editable)
        if editable:self.assertIsNone(d["editable_reason"])
        else:self.assertTrue(d["editable_reason"])
        return d

    def post(self, key, value, code=200, client=None, **kwargs):
        r=(client or self.client).post(URL,json=dict(key=key,value=value),**kwargs)
        self.assertEqual(r.status_code,code,r.text)
        return r.json()

    def test_idle_authority_and_noop_preserves_metrics(self):
        before=self.get(True)["flags"]
        self.perf.record(2,3.,10.)
        self.assertEqual(self.post("continuous",before["continuous"]),before)
        self.assertEqual(self.get(True)["batches"],1)
        result=self.post("continuous",not before["continuous"])
        self.assertEqual(result,dict(before,continuous=not before["continuous"]))
        self.assertEqual(self.get(True)["batches"],0)
        self.assertEqual(self.perf._overrides,{"continuous":not before["continuous"]})
        for client,headers in ((self.remote,{}),(self.client,{"Origin":"https://other.invalid"}),
                               (self.client,{"X-Forwarded-For":"192.0.2.1"})):
            self.get(False,client,headers=headers)
            self.post("continuous",result["continuous"],403,client,headers=headers)
        self.post("wrong",True,400)
        self.post("continuous","false",400)

    def test_reserved_slot_before_worker_and_during_maintenance(self):
        self.assertTrue(self.lib.try_acquire_generation_slot())
        try:
            before=self.get(False)["flags"]
            self.perf.record(1,1.,1.)
            reset=self.perf._reset_at
            for key,value in before.items():
                self.post(key,not value,409)
                self.assertEqual(self.post(key,value),before)
            self.assertEqual(self.perf._reset_at,reset)
            self.assertEqual(self.get(False)["batches"],1)
        finally:self.lib.release_generation_slot()
        self.get(True)

    def test_live_nested_scope_blocks_even_without_reader_slot(self):
        before=self.get(True)["flags"]
        with self.lc.task():
            with self.lc.task():
                self.assertFalse(self.lib.generation_slot_reserved())
                self.get(False)
                self.post("short_kv",not before["short_kv"],409)
            self.get(False)
            self.post("short_kv",not before["short_kv"],409)
        self.get(True)
        self.post("short_kv",not before["short_kv"])

    def test_configuration_and_start_are_serial_even_at_exact_race(self):
        initial=self.get(True)["flags"]["continuous"]
        editing=threading.Event();allow=threading.Event();admitted=threading.Event()
        entered=threading.Event();exit_task=threading.Event();results=[];errors=[]
        configure=self.perf.configure
        def delayed(*args):
            editing.set()
            if not allow.wait(5):raise RuntimeError("test config gate timeout")
            return configure(*args)
        def write():
            try:results.append(self.post("continuous",not initial))
            except BaseException as e:errors.append(e)
        def start():
            try:
                entered.set()
                if not self.lib.try_acquire_generation_slot():raise AssertionError("slot refused")
                try:
                    with self.lc.task():
                        results.append(self.perf.enabled("continuous"))
                        admitted.set()
                        if not exit_task.wait(5):raise RuntimeError("test admission gate timeout")
                finally:self.lib.release_generation_slot()
            except BaseException as e:errors.append(e)
        with patch.object(self.perf,"configure",side_effect=delayed):
            a=threading.Thread(target=write);b=threading.Thread(target=start)
            a.start()
            try:
                self.assertTrue(editing.wait(3))
                b.start();self.assertTrue(entered.wait(2))
                self.assertFalse(admitted.wait(.1),"task must not start mid-mutation")
                allow.set()
                self.assertTrue(admitted.wait(3))
                self.get(False)
                self.post("continuous",initial,409)
            finally:
                allow.set();exit_task.set();a.join(5)
                if b.ident is not None:b.join(5)
            self.assertFalse(a.is_alive() or b.is_alive())
        self.assertFalse(errors,errors)
        self.assertIn(not initial,results)
        self.assertEqual(self.get(True)["flags"]["continuous"],not initial)

    def test_configuration_and_live_scope_admission_are_serial(self):
        initial=self.get(True)["flags"]["full_sub"]
        editing=threading.Event();allow=threading.Event();attempt=threading.Event()
        admitted=threading.Event();exit_task=threading.Event();result=[];errors=[]
        configure=self.perf.configure
        def delayed(*args):
            editing.set()
            if not allow.wait(5):raise RuntimeError("test config gate timeout")
            return configure(*args)
        def edit():
            try:self.post("full_sub",not initial)
            except BaseException as e:errors.append(e)
        def live():
            try:
                attempt.set()
                with self.lc.task():
                    result.append(self.perf.enabled("full_sub"));admitted.set()
                    if not exit_task.wait(5):raise RuntimeError("test live gate timeout")
            except BaseException as e:errors.append(e)
        # A live scope never reserves the reader lock, but shares actual entry.
        with patch.object(self.perf,"configure",side_effect=delayed):
            a=threading.Thread(target=edit);b=threading.Thread(target=live);a.start()
            try:
                self.assertTrue(editing.wait(3));b.start();self.assertTrue(attempt.wait(2))
                self.assertFalse(admitted.wait(.1))
                allow.set();self.assertTrue(admitted.wait(3))
                self.assertFalse(self.lib.generation_slot_reserved())
                self.get(False);self.post("full_sub",initial,409)
            finally:
                allow.set();exit_task.set();a.join(5)
                if b.ident is not None:b.join(5)
            self.assertFalse(a.is_alive() or b.is_alive())
        self.assertFalse(errors,errors);self.assertEqual(result,[not initial])
        self.get(True)

    def test_real_batch_start_and_stop_writer_drain_routes(self):
        import numpy as np
        from novel_tts.assets import store
        from novel_tts.assets.model import VoiceAsset
        from novel_tts.platform import audio
        book="flags-lock-test"
        rows=["First mock sentence.", "Second mock sentence."]
        voice=VoiceAsset("flagtestvoice","Flag Test","preset",engine_hint="mock")
        store.save(voice);self.lib.register(book,"Flag Test",
            [dict(index=0,title="Test",sentences=rows)],total=1)
        ready=threading.Event();allow_generate=threading.Event()
        writing=threading.Event();allow_write=threading.Event()
        def engine_generate(jobs,**kw):
            ready.set()
            if not allow_generate.wait(8):raise RuntimeError("test engine wait timed out")
            return [np.linspace(-.1,.1,60000,dtype=np.float32) for _ in jobs]
        engine=SimpleNamespace(name="mock",version="flag-test",synthesize_batch=engine_generate)
        original_save=self.lib._save_chunk
        def writer(*args,**kwargs):
            writing.set()
            if not allow_write.wait(8):raise RuntimeError("test writer wait timed out")
            return original_save(*args,**kwargs)
        profile=next(p for p in audio.reader_profiles() if p["format"]=="wav")
        initial=self.get(True)["flags"]["continuous"]
        with (patch.object(self.synth,"_engine_for",return_value=engine),
              patch.object(self.synth.quality,"check_audio",return_value=self.synth.quality.QualityReport()),
              patch.object(self.synth,"_slow_rate",return_value=None),
              patch.object(self.synth,"settings",replace(self.synth.settings,batch_size=2)),
              patch.object(self.lib,"_save_chunk",side_effect=writer),
              patch.object(self.lib.estimate_service,"ensure_calibration",return_value=None),
              patch.object(self.lib.estimate_service,"record_manifest",return_value=None)):
            try:
                response=self.client.post(BATCH,json=dict(books=[dict(book_id=book,chapters=[0])],
                    voice_id=voice.voice_id,engine="mock",profile=profile["id"]))
                self.assertEqual(response.status_code,200,response.text)
                self.assertTrue(ready.wait(5),self.lib.batch_state())
                self.get(False);self.post("continuous",not initial,409)
                allow_generate.set()
                self.assertTrue(writing.wait(5),self.lib.batch_state())
                stop=self.client.post(BATCH+"/stop")
                self.assertEqual(stop.status_code,200,stop.text)
                self.assertTrue(self.lib._BATCH_STOP.is_set(),stop.text)
                deadline=time.monotonic()+3
                while (self.perf.snapshot()["pipeline"]["phases"].get("producer",{}).get("phase")!="drain"
                       and time.monotonic()<deadline):time.sleep(.02)
                self.assertEqual(self.perf.snapshot()["pipeline"]["phases"]["producer"]["phase"],"drain")
                self.assertTrue(self.lib.generation_slot_reserved())
                self.get(False);self.post("continuous",not initial,409)
            finally:
                allow_generate.set();allow_write.set()
                end=time.monotonic()+10
                while ((self.lib.generation_slot_reserved() or self.lc.info()["active_scopes"])
                       and time.monotonic()<end):time.sleep(.02)
            self.assertFalse(self.lib.generation_slot_reserved(),self.lib.batch_state())
            self.assertEqual(self.lc.info()["active_scopes"],0)
            self.assertIn(self.lib.batch_state()["status"],("stopped","done"))
        self.get(True)
        self.post("continuous",not initial)


if __name__=="__main__":
    unittest.main()
