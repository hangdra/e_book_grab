"""No actual shutdown: real reader API, mocked engine, fake monotonic timer/runner."""
from contextlib import ExitStack, contextmanager
from dataclasses import replace
import asyncio
import ctypes
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

BASE="/api/v1/reader/batch"
URL=BASE+"/shutdown"
ORIGIN={"Origin":"http://127.0.0.1:8111","Sec-Fetch-Site":"same-origin"}


class FakeTimer:
    def __init__(self,delay,callback):
        self.delay=delay;self.callback=callback;self.cancelled=False;self.started=False
    def start(self):self.started=True
    def cancel(self):self.cancelled=True
    def fire(self):
        # Deliberately permit delivery of stale/cancelled callbacks to verify
        # epoch protection, not just threading.Timer.cancel's usual behavior.
        self.callback()


class ShutdownTests(unittest.TestCase):
    def setUp(self):
        self.temp=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ,NOVEL_TTS_DATA_DIR=str(self.temp/"tts"),
            EBOOK_DATA_DIR=str(self.temp/"ebook"),NOVEL_TTS_CACHE_DIR=str(self.temp/"cache"),
            NOVEL_TTS_TMP=str(self.temp/"tmp"),NOVEL_TTS_SHARED_POOL="1",
            NOVEL_TTS_AUTO_UNLOAD="0",NOVEL_TTS_SENTENCE_VARIANTS="1",EBOOK_TEST_MOCK_TTS="1"))
        from novel_tts.services import library,synth,batch_shutdown
        from novel_tts.engines import lifecycle
        from novel_tts.api.reader import router
        self.lib,self.synth,self.module,self.lc=library,synth,batch_shutdown,lifecycle
        self.assertEqual(lifecycle.info()["active_scopes"],0)
        for name,value in {"_GEN_LOCK":threading.Lock(),"_JOBS":{},"_BATCH":None,
            "_BATCH_LOADED":True,"_BATCH_STOP":None,"_LAST_BATCH_ID_MS":0,"_INDEX":None,"_BOOK_CACHE":{},
            "_VOICES_CACHE":{},"_STATS_CACHE":{},"_SUMMARY_CACHE":{}}.items():
            self.enterContext(patch.object(library,name,value))
        self.enterContext(patch.object(batch_shutdown,"supported",return_value=True))
        self.now=100.;self.timers=[];self.shutdowns=[]
        def timer(delay,cb):
            t=FakeTimer(delay,cb);self.timers.append(t);return t
        self.plan=batch_shutdown.ShutdownPlan(clock=lambda:self.now,timer_factory=timer,
            runner=lambda:self.shutdowns.append(self.now))
        self.enterContext(patch.object(batch_shutdown,"plan",self.plan))
        app=FastAPI();app.include_router(router)
        self.client=self.enterContext(TestClient(app,base_url="http://127.0.0.1:8111",client=("127.0.0.1",50000)))
        self.remote=self.enterContext(TestClient(app,base_url="http://127.0.0.1:8111",client=("192.0.2.1",50000)))

    def get(self,**kw):
        r=self.client.get(URL,**kw);self.assertEqual(r.status_code,200,r.text);return r.json()

    def post(self,b,armed,code=200,headers=ORIGIN,client=None):
        r=(client or self.client).post(URL,headers=headers,json={"task_id":b,"armed":armed})
        self.assertEqual(r.status_code,code,r.text);return r.json()

    def fake_admit(self,ident="batch-fixture-first"):
        batch=dict(id=ident,status="running",items=[dict(book_id="fixture-book",status="running")])
        self.assertTrue(self.lib.try_acquire_generation_slot())
        self.lib._BATCH=batch;self.lib._BATCH_STOP=threading.Event()
        self.plan.begin_batch(batch)
        return batch

    def fake_countdown(self):
        batch=self.fake_admit()
        self.post(batch["id"],True)
        batch["status"]="done";self.lib._BATCH_STOP=None
        self.lib.release_generation_slot()
        with self.lc.configuration_guard():
            self.plan.start_countdown(batch)
        self.assertEqual(self.get()["state"],"countdown")
        return batch

    def wait_for(self,predicate,seconds=8):
        deadline=time.monotonic()+seconds
        while time.monotonic()<deadline:
            if predicate():return
            time.sleep(.02)
        self.fail(f"wait timed out; state={self.get()}, batch={self.lib.batch_state()}")

    @contextmanager
    def real_batch(self, *, hard_failure=False, writer_failure=False, drop_final_batch=False, drop_final_job=False):
        import numpy as np
        from novel_tts.assets import store
        from novel_tts.assets.model import VoiceAsset
        from novel_tts.platform import audio
        book="shutdownbook"
        rows=["First original mock sentence.", "Second original mock sentence."]
        voice=VoiceAsset("shutdowntestvoice","Fixture","preset",engine_hint="mock")
        store.save(voice);self.lib.register(book,"Fixture",[dict(index=0,title="Sample",sentences=rows)],total=1)
        ready=threading.Event();allow_engine=threading.Event()
        writing=threading.Event();allow_writer=threading.Event()
        def generate(jobs,**kw):
            ready.set()
            if not allow_engine.wait(8):raise RuntimeError("test engine gate timeout")
            return [np.linspace(-.1,.1,60000,dtype=np.float32) for _ in jobs]
        engine=SimpleNamespace(name="mock",version="shutdown-test",synthesize_batch=generate)
        save_chunk=self.lib._save_chunk;save_batch=self.lib._save_batch;save_job=self.lib._save_job
        def writer(*args,**kwargs):
            writing.set()
            if not allow_writer.wait(8):raise RuntimeError("test writer gate timeout")
            if writer_failure:raise OSError("injected writer failure")
            return save_chunk(*args,**kwargs)
        def persist_batch(data):
            if drop_final_batch and data.get("status")=="done":return
            return save_batch(data)
        def persist_job(book_id,variant,job):
            if drop_final_job and job.get("status")=="done":return
            return save_job(book_id,variant,job)
        report=self.synth.quality.QualityReport(ok=not hard_failure,issues=["duration_too_long"] if hard_failure else [])
        profile=next(p for p in audio.reader_profiles() if p["format"]=="wav")
        with (patch.object(self.synth,"_engine_for",return_value=engine),
              patch.object(self.synth.quality,"check_audio",return_value=report),
              patch.object(self.synth,"_slow_rate",return_value=None),
              patch.object(self.synth,"settings",replace(self.synth.settings,batch_size=2)),
              patch.object(self.lib,"_save_chunk",side_effect=writer),
              patch.object(self.lib,"_save_batch",side_effect=persist_batch),
              patch.object(self.lib,"_save_job",side_effect=persist_job),
              patch.object(self.lib.estimate_service,"ensure_calibration",return_value=None),
              patch.object(self.lib.estimate_service,"record_manifest",return_value=None)):
            try:
                r=self.client.post(BASE+"/job",json=dict(books=[dict(book_id=book,chapters=[0])],
                    voice_id=voice.voice_id,engine="mock",profile=profile["id"]))
                self.assertEqual(r.status_code,200,r.text)
                self.assertTrue(ready.wait(5),self.lib.batch_state())
                ident=r.json()["id"]
                yield ident,book,allow_engine,writing,allow_writer
            finally:
                allow_engine.set();allow_writer.set()
                self.wait_for(lambda:not self.lib.generation_slot_reserved() and not self.lc.info()["active_scopes"])
                # The post-scope terminal observer may still be checking disk.
                self.wait_for(lambda:self.get()["state"]!="armed")

    def test_batch_id_public_format_monotonic_with_clock_rollback(self):
        self.lib._BATCH={"id":"batch-10000"}
        with self.lib._BATCH_LOCK,patch.object(self.lib.time,"time",return_value=1):
            first=self.lib._new_batch_id();second=self.lib._new_batch_id()
        self.assertEqual(first,"batch-10001");self.assertEqual(second,"batch-10002")

    def test_permissions_ack_exact_task_and_default_false(self):
        self.assertFalse(self.get()["armed"]);self.assertFalse(self.get()["editable"])
        b=self.fake_admit()
        try:
            x=self.get();self.assertTrue(x["editable"]);self.assertFalse(x["armed"]);self.assertEqual(x["task_id"],b["id"])
            self.post("batch-old",True,409)
            for h in ({}, {"Origin":"http://127.0.0.1:8111"},
                      {"Origin":"http://localhost:9999","X-Forwarded-For":"127.0.0.1",
                       "X-Forwarded-Host":"localhost:9999","X-Forwarded-Proto":"http"},
                      {"Origin":"null"},{"Origin":"https://evil.invalid"},
                      {"Origin":"http://127.0.0.1:9999"},{"Origin":"http://localhost:8111"},
                      dict(ORIGIN,**{"Sec-Fetch-Site":"cross-site"}),
                      dict(ORIGIN,**{"X-Forwarded-For":"127.0.0.1, 192.0.2.1"}),
                      dict(ORIGIN,**{"Host":"evil.invalid"})):
                self.post(b["id"],True,403,h)
            self.post(b["id"],True,403,client=self.remote)
            self.assertFalse(self.remote.get(URL).json()["editable"])
            self.assertFalse(self.get()["armed"])
            self.assertEqual(self.client.post(URL,json={"task_id":b["id"],"armed":"true"},headers=ORIGIN).status_code,422)
            self.assertEqual(self.client.post(URL,json={"task_id":b["id"],"armed":True,"command":"anything"},headers=ORIGIN).status_code,422)
            proxy={"Origin":"http://localhost:8111","Sec-Fetch-Site":"same-origin",
                   "X-Forwarded-For":"127.0.0.1","X-Forwarded-Host":"localhost:8111","X-Forwarded-Proto":"http"}
            arm=self.post(b["id"],True,headers=proxy)
            self.assertTrue(arm["armed"]);self.assertEqual(arm["task_id"],b["id"]);self.assertIn("已启用",arm["reason"])
            self.assertEqual(self.post(b["id"],True),arm);self.assertFalse(self.timers)
            cancel=self.post(b["id"],False)
            self.assertFalse(cancel["armed"]);self.assertEqual(cancel["task_id"],b["id"])
            self.assertEqual(cancel["state"],"cancelled");self.assertIn("已取消",cancel["reason"])
            self.assertEqual(self.post(b["id"],False),cancel)
            self.assertTrue(self.post(b["id"],True)["armed"])
            self.post(b["id"],False)
        finally:self.lib.release_generation_slot()

    def test_real_batch_done_after_writer_and_scope_only(self):
        with self.real_batch() as (ident,book,engine,writing,writer):
            self.assertFalse(self.get()["armed"])
            self.post(ident,True)
            engine.set();self.assertTrue(writing.wait(5))
            self.assertEqual(self.get()["state"],"armed")
            self.assertFalse(self.timers)
            writer.set()
            self.wait_for(lambda:self.get()["state"]=="countdown")
            self.assertFalse(self.lib.generation_slot_reserved());self.assertEqual(self.lc.info()["active_scopes"],0)
            self.assertEqual(self.lib.batch_state()["status"],"done")
            d=self.get();self.assertTrue(d["editable"] and d["armed"]);self.assertEqual(d["remaining_seconds"],60)
        t=self.timers[0]
        self.now+=59;t.fire();self.assertFalse(self.shutdowns)
        self.assertEqual(self.timers[-1].delay,1)
        self.now+=1;self.timers[-1].fire();t.fire();self.timers[-1].fire()
        self.assertEqual(len(self.shutdowns),1)
        self.assertEqual(self.get()["state"],"requested");self.assertFalse(self.get()["armed"])
        self.post(ident,False,409)

    def test_real_stop_batch_during_engine_disarms(self):
        with self.real_batch() as (ident,book,engine,writing,writer):
            self.post(ident,True)
            r=self.client.post(BASE+"/job/stop");self.assertEqual(r.status_code,200,r.text)
            self.assertEqual(self.get()["state"],"cancelled")
            self.assertFalse(self.get()["editable"])
            self.post(ident,True,409)
        self.assertFalse(self.timers or self.shutdowns)

    def test_real_stop_during_writer_drain_disarms_immediately(self):
        with self.real_batch() as (ident,book,engine,writing,writer):
            self.post(ident,True);engine.set();self.assertTrue(writing.wait(5))
            self.assertTrue(self.lib.generation_slot_reserved())
            r=self.client.post(BASE+"/job/stop");self.assertEqual(r.status_code,200,r.text)
            self.assertEqual(self.get()["state"],"cancelled")
            self.assertFalse(self.timers)
            writer.set()
        self.assertFalse(self.timers or self.shutdowns)

    def test_real_tail_work_must_finish_before_countdown(self):
        from novel_tts.services import quality_regen
        tail=threading.Event();allow_tail=threading.Event()
        original=quality_regen.run_pending
        def gated(*a,**kw):
            tail.set()
            if not allow_tail.wait(8):raise RuntimeError("test tail gate")
            return original(*a,**kw)
        with patch.object(quality_regen,"run_pending",side_effect=gated):
            with self.real_batch() as (ident,book,engine,writing,writer):
                try:
                    self.post(ident,True);engine.set();self.assertTrue(writing.wait(5));writer.set()
                    self.assertTrue(tail.wait(5))
                    self.assertEqual(self.get()["state"],"armed");self.assertFalse(self.timers)
                finally:allow_tail.set()
                self.wait_for(lambda:self.get()["state"]=="countdown")
            self.post(ident,False)
        self.assertFalse(self.shutdowns)

    def _tail_record(self,state):
        from novel_tts.services import quality_regen,pool_corpus
        pool=pool_corpus.get_pool();stamp=quality_regen._now()
        with pool._tx() as db:
            db.execute("""INSERT INTO quality_regenerations
                (token,nonce,state,expected_asset,requested_at,updated_at)
                VALUES ('synthetic-token','synthetic-nonce',?,'old-asset',?,?)""",(state,stamp,stamp))

    def test_real_failed_tail_record_cancels_even_normal_batch_done(self):
        from novel_tts.services import quality_regen
        with patch.object(quality_regen,"run_pending",side_effect=lambda *a,**kw:self._tail_record("failed")):
            with self.real_batch() as (ident,book,engine,writing,writer):
                self.post(ident,True);engine.set();self.assertTrue(writing.wait(5));writer.set()
        self.assertEqual(self.lib.batch_state()["status"],"done")
        self.assertIn("再生失败",self.get()["reason"]);self.assertFalse(self.timers or self.shutdowns)

    def test_real_unpublished_tail_record_cancels_even_normal_batch_done(self):
        from novel_tts.services import quality_regen
        with (patch.object(quality_regen,"run_pending",side_effect=lambda *a,**kw:self._tail_record("prepared")),
              patch.object(quality_regen,"launch_if_queued",return_value=None)):
            with self.real_batch() as (ident,book,engine,writing,writer):
                self.post(ident,True);engine.set();self.assertTrue(writing.wait(5));writer.set()
        self.assertEqual(self.lib.batch_state()["status"],"done")
        self.assertIn("未发布",self.get()["reason"]);self.assertFalse(self.timers or self.shutdowns)

    def test_real_arm_and_single_book_stop_cannot_cross_between_check_and_commit(self):
        with self.real_batch() as (ident,book,engine,writing,writer):
            entering=threading.Event();release=threading.Event();began_stop=threading.Event()
            ended_stop=threading.Event();errors=[]
            configure=self.plan.configure
            def delayed(*a,**kw):
                entering.set()
                if not release.wait(4):raise RuntimeError("test arm gate timeout")
                return configure(*a,**kw)
            def arm():
                try:self.post(ident,True)
                except BaseException as e:errors.append(e)
            def stop():
                try:
                    began_stop.set()
                    r=self.client.post("/api/v1/reader/books/"+book+"/job/stop")
                    self.assertEqual(r.status_code,200,r.text)
                except BaseException as e:errors.append(e)
                finally:ended_stop.set()
            with patch.object(self.plan,"configure",side_effect=delayed):
                a=threading.Thread(target=arm);b=threading.Thread(target=stop);a.start()
                try:
                    self.assertTrue(entering.wait(2));b.start();self.assertTrue(began_stop.wait(2))
                    self.assertFalse(ended_stop.wait(.1),"book stop cannot interpose within arm transaction")
                finally:
                    release.set();a.join(4)
                    if b.ident is not None:b.join(4)
                self.assertFalse(a.is_alive() or b.is_alive())
            self.assertFalse(errors,errors)
            self.assertEqual(self.get()["state"],"cancelled")
            self.post(ident,True,409)
        self.assertFalse(self.timers or self.shutdowns)

    def test_real_stop_book_while_batch_armed_disarms(self):
        with self.real_batch() as (ident,book,engine,writing,writer):
            self.post(ident,True)
            r=self.client.post("/api/v1/reader/books/"+book+"/job/stop")
            self.assertEqual(r.status_code,200,r.text)
            self.assertEqual(self.get()["state"],"cancelled")
            self.post(ident,True,409)
        self.assertFalse(self.timers or self.shutdowns)

    def test_real_hard_qc_terminal_failure_no_shutdown(self):
        with self.real_batch(hard_failure=True) as (ident,book,engine,writing,writer):
            self.post(ident,True);engine.set();writer.set()
        self.assertEqual(self.lib.batch_state()["status"],"completed_with_failures")
        self.assertEqual(self.get()["state"],"cancelled");self.assertFalse(self.timers or self.shutdowns)

    def test_real_writer_error_no_shutdown(self):
        with self.real_batch(writer_failure=True) as (ident,book,engine,writing,writer):
            self.post(ident,True);engine.set();self.assertTrue(writing.wait(5));writer.set()
        self.assertEqual(self.lib.batch_state()["status"],"error")
        self.assertEqual(self.get()["state"],"cancelled");self.assertFalse(self.timers or self.shutdowns)

    def test_real_final_batch_save_missing_no_shutdown(self):
        with self.real_batch(drop_final_batch=True) as (ident,book,engine,writing,writer):
            self.post(ident,True);engine.set();self.assertTrue(writing.wait(5));writer.set()
        self.assertEqual(self.lib.batch_state()["status"],"done")
        self.assertIn("持久",self.get()["reason"]);self.assertFalse(self.timers or self.shutdowns)

    def test_real_final_child_save_missing_no_shutdown(self):
        with self.real_batch(drop_final_job=True) as (ident,book,engine,writing,writer):
            self.post(ident,True);engine.set();self.assertTrue(writing.wait(5));writer.set()
        self.assertEqual(self.lib.batch_state()["status"],"done")
        self.assertIn("子任务",self.get()["reason"]);self.assertFalse(self.timers or self.shutdowns)

    def test_countdown_cancel_and_stale_timer_after_new_task(self):
        b=self.fake_countdown();old=self.timers[-1]
        result=self.post(b["id"],False)
        self.assertEqual(result["task_id"],b["id"]);self.assertFalse(result["armed"])
        self.now+=70;old.fire();self.assertFalse(self.shutdowns)
        new=self.fake_admit("batch-fixture-second")
        try:
            self.post(b["id"],True,409);self.post(b["id"],False,409)
            self.assertEqual(self.get()["task_id"],new["id"])
            self.assertFalse(self.get()["armed"])
        finally:self.lib.release_generation_slot()

    def test_new_slot_or_live_work_cancels_countdown(self):
        b=self.fake_countdown();old=self.timers[-1]
        self.assertTrue(self.lib.try_acquire_generation_slot())
        self.lib.release_generation_slot()
        self.assertFalse(self.get()["armed"])
        self.now+=61;old.fire();self.assertFalse(self.shutdowns)
        b=self.fake_countdown();old=self.timers[-1]
        with self.lc.task():self.assertEqual(self.get()["state"],"cancelled")
        self.now+=61;old.fire();self.assertFalse(self.shutdowns)

    def test_service_lifespan_exit_and_new_process_default(self):
        b=self.fake_countdown();old=self.timers[-1]
        import importlib
        api_app=importlib.import_module("novel_tts.api.app")
        # Actual lifespan exit hook; no real model warmup, directories or server.
        async def run():
            with (patch.object(api_app.paths,"ensure_dirs"),patch.object(api_app.paths,"assert_no_c_paths"),
                  patch.object(api_app.voice_service,"ensure_seed"),patch.object(api_app.voice_service,"sync_presets"),
                  patch.object(api_app.markup_config,"ensure_file"),patch.dict(os.environ,NOVEL_TTS_PRELOAD="none")):
                async with api_app.lifespan(None):self.assertTrue(self.get()["armed"])
        asyncio.run(run());self.now+=61;old.fire()
        self.assertFalse(self.shutdowns);self.assertFalse(self.get()["armed"])
        fresh=self.module.ShutdownPlan(runner=lambda:self.fail("never execute"))
        with patch.object(self.module,"plan",fresh):
            self.assertFalse(self.get()["armed"])
            self.post(b["id"],True,409)

    def test_timer_command_failure_single_no_retry(self):
        b=self.fake_countdown();old=self.timers[-1];calls=[]
        def broken():
            calls.append(1);raise OSError("injected OS failure")
        self.plan._runner=broken
        self.now+=60;old.fire();old.fire()
        self.assertEqual(calls,[1]);self.assertEqual(self.get()["state"],"failed")
        self.assertFalse(self.get()["armed"])
        self.post(b["id"],False,409)

    def test_deadline_race_with_new_work_is_linearized(self):
        self.fake_countdown();old=self.timers[-1]
        entered=threading.Event();allow=threading.Event();new=threading.Event()
        def runner():
            entered.set()
            if not allow.wait(3):raise RuntimeError("test fake command gate")
            self.shutdowns.append(1)
        self.plan._runner=runner;self.now+=60
        def start():
            if self.lib.try_acquire_generation_slot():
                new.set();self.lib.release_generation_slot()
        a=threading.Thread(target=old.fire);b=threading.Thread(target=start)
        a.start()
        try:
            self.assertTrue(entered.wait(2));b.start()
            self.assertFalse(new.wait(.1),"cannot admit concurrently with final command")
        finally:
            allow.set();a.join(3)
            if b.ident is not None:b.join(3)
        self.assertFalse(a.is_alive() or b.is_alive())
        self.assertEqual(self.shutdowns,[1]);self.assertTrue(new.is_set())

    def test_fixed_windows_command_only_with_mocked_subprocess(self):
        # Never invoke any actual executable. Fake the Windows directory
        # discovery too so the command construction is deterministic on every OS.
        def directory(buf,size):buf.value=str(self.temp);return len(buf.value)
        windll=SimpleNamespace(kernel32=SimpleNamespace(GetSystemDirectoryW=directory))
        with (patch.object(self.module.subprocess,"run") as run,
              patch.object(ctypes,"windll",windll,create=True),
              patch.object(Path,"is_file",return_value=True)):
            with self.assertRaises(RuntimeError):self.module._request_windows_shutdown()
            run.assert_not_called()
            with patch.dict(os.environ,EBOOK_TEST_MOCK_TTS="0",NOVEL_TTS_ENGINE="qwen3tts"):
                self.module._request_windows_shutdown()
            args,kw=run.call_args
            self.assertEqual(args[0],[str(self.temp/"shutdown.exe"),"/s","/t","0"])
            self.assertFalse(kw["shell"]);self.assertTrue(kw["check"])


if __name__=="__main__":unittest.main()
