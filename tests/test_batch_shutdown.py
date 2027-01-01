"""No actual shutdown: real reader API, mocked engine, fake monotonic timer/runner."""
from contextlib import ExitStack, closing, contextmanager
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
    def real_batch(self, *, hard_failure=False, hard_count=0, cap_failure=False, engine_failure=False,
                   writer_failure=False, drop_final_batch=False, drop_final_job=False, mutate_terminal=None,
                   engine_label="mock",correction=None,append_sentence=False,two_matches=False,sense_after=False,second_book=False,
                   limits=None, qc_hook=None, pronunciation_rows=0):
        import numpy as np
        from novel_tts.assets import store
        from novel_tts.assets.model import VoiceAsset
        from novel_tts.platform import audio
        book="shutdownbook"
        rows=["First original mock sentence.", "Second original mock sentence."]
        if correction is not None:
            rows[0]="实为沐猴冠。"
        if two_matches:
            rows[1]="又见沐猴冠。"
        if pronunciation_rows:
            rows=[f"第{i}句实为沐猴冠。" for i in range(pronunciation_rows)]
        if append_sentence:
            rows.append("New sentence for incremental generation.")
        if hard_count:
            rows=[text for i in range(hard_count) for text in
                  (f"Bad marker number {i}.",f"Good marker number {i}.")]
            rows.extend(f"Other completed sentence number {i}." for i in range(10))
        voice=VoiceAsset("shutdowntestvoice","Fixture","preset",engine_hint=engine_label)
        store.save(voice);self.lib.register(book,"Fixture",[dict(index=0,title="Sample",sentences=rows)],total=1)
        books=[dict(book_id=book,chapters=[0])]
        if second_book:
            self.lib.register("second-book","Second",[dict(index=0,title="Other",sentences=["再看沐猴冠。"])],total=1)
            books.append(dict(book_id="second-book",chapters=[0]))
        if hard_count:
            self.lib.register("shutdown-other","Other",[dict(index=0,title="Other chapter",sentences=["A different book stays complete."])],total=1)
            books.append(dict(book_id="shutdown-other",chapters=[0]))
        ready=threading.Event();allow_engine=threading.Event()
        writing=threading.Event();allow_writer=threading.Event()
        class OfficialGenerationIncompleteError(RuntimeError):
            def __init__(self,indices):
                self.indices=indices;self.limit=1024
                super().__init__(f"Official TTS ended without EOS at 1024 frames; input indices {indices}")
        def generate(jobs,**kw):
            if correction is not None:
                correction.extend(t for t,_ in jobs)
            ready.set()
            if not allow_engine.wait(8):raise RuntimeError("test engine gate timeout")
            if engine_failure:raise RuntimeError("injected unclassified engine failure")
            if cap_failure:raise OfficialGenerationIncompleteError(tuple(range(len(jobs))))
            return [np.linspace(-.1,.1,60000,dtype=np.float32) for _ in jobs]
        engine=SimpleNamespace(name=engine_label,version="shutdown-test",synthesize_batch=generate)
        save_chunk=self.lib._save_chunk;save_batch=self.lib._save_batch;save_job=self.lib._save_job
        def writer(*args,**kwargs):
            writing.set()
            if not allow_writer.wait(8):raise RuntimeError("test writer gate timeout")
            if writer_failure:raise OSError("injected writer failure")
            return save_chunk(*args,**kwargs)
        def persist_batch(data):
            if drop_final_batch and data.get("status") in {"done","completed_with_failures"}:return
            return save_batch(data)
        def persist_job(book_id,variant,job):
            if drop_final_job and job.get("status") in {"done","completed_with_failures"}:return
            return save_job(book_id,variant,job)
        def qc(pcm,rate,text):
            if qc_hook: return qc_hook(text)
            bad=hard_failure or (hard_count and text.lower().startswith("bad marker"))
            return self.synth.quality.QualityReport(ok=not bad,issues=["duration_too_long"] if bad else [])
        real_run=self.lib._run_batch
        def run(*args,**kwargs):
            real_run(*args,**kwargs)
            if mutate_terminal:mutate_terminal(*args[:3])
        profile=next(p for p in audio.reader_profiles() if p["format"]=="wav")
        from novel_tts.engines import qwen3tts
        with (patch.object(qwen3tts,"vram_info",return_value={}),
              patch.object(self.synth,"_engine_for",return_value=engine),
              patch.object(self.synth.quality,"check_audio",side_effect=qc),
              patch.object(self.lib,"_run_batch",side_effect=run),
              patch.object(self.synth,"_slow_rate",return_value=None),
              patch.object(self.synth,"settings",replace(self.synth.settings,batch_size=2)),
              patch.object(self.lib,"_save_chunk",side_effect=writer),
              patch.object(self.lib,"_save_batch",side_effect=persist_batch),
              patch.object(self.lib,"_save_job",side_effect=persist_job),
              patch.object(self.lib.estimate_service,"ensure_calibration",return_value=None),
              patch.object(self.lib.estimate_service,"record_manifest",return_value=None)):
            try:
                r=self.client.post(BASE+"/job",headers=ORIGIN,json=dict(books=books,
                    sense_after=sense_after, **(limits or {}),
                    pronounce_rules={"沐猴冠":"沐猴罐"} if correction is not None else None,
                    voice_id=voice.voice_id,engine=engine_label,profile=profile["id"]))
                self.assertEqual(r.status_code,200,r.text)
                self.assertTrue(ready.wait(5),self.lib.batch_state())
                ident=r.json()["id"]
                yield ident,book,allow_engine,writing,allow_writer
            finally:
                allow_engine.set();allow_writer.set()
                self.wait_for(lambda:not self.lib.generation_slot_reserved() and not self.lc.info()["active_scopes"])
                # The post-scope terminal observer may still be checking disk.
                self.wait_for(lambda:self.get()["state"]!="armed")

    def test_dubbing_pipeline_pcm_choice(self):
        import numpy as np
        from novel_tts.services.dubbing_pipeline import BatchChecks,Pipeline
        from novel_tts.services import quality
        for policy,expected in [("previous",1),("last",2)]:
            failures=[]
            config=Pipeline(name="声纹",checks=dict(speaker=dict(minimum=.8,retries=1,fallback=policy),
                                                   final=dict(retries=1)))
            runner=BatchChecks(config,None,failures)
            self.addCleanup(runner.close)
            def check(seed):
                return runner.evaluate(["id"],[dict(sentence=1)],"一句话",16000,
                                       np.full(100,seed,dtype=np.float32),"",seed)
            with (patch.object(runner,"speaker_score",return_value=.79),
                  patch.object(quality,"check_audio",return_value=quality.QualityReport(False,["duration_too_short"]))):
                self.assertEqual(check(1)[2],"speaker")
                self.assertEqual(check(2)[2],"final")
                sample,report,pending=check(3)
                self.assertTrue(report.ok)
                self.assertIsNone(pending)
                self.assertTrue(np.all(sample[0]==expected))
                self.assertEqual(sample[2],expected)
                self.assertEqual([f["fallback"] for f in failures],[policy,"previous"])
                self.assertEqual(failures[0]["metrics"],dict(score=.79,minimum=.8))
                self.assertFalse(runner.pending)

    def test_dubbing_pipeline_engine_exhausted(self):
        plan=dict(name="引擎",engine_retries=1,checks=dict(final=dict(retries=2)))
        with self.real_batch(cap_failure=True,limits={"pipeline":plan}) as (_,_,engine,_,writer):
            engine.set()
            writer.set()
        batch=self.lib.batch_state()
        self.assertEqual(batch["status"],"completed_with_failures",batch)
        self.assertEqual([(row["stage"],row["retries"],row["fallback"])
                          for row in batch["pipeline_failures"]],[("engine",1,"missing")]*2)

    def test_dubbing_pipeline_tail_and_fallback(self):
        from novel_tts.services import sense_check
        generated=[]
        plan=dict(name="配音",checks=dict(sense=dict(retries=1),final=dict(retries=2,fallback="last")))
        with (patch.object(sense_check,"recognize_many",side_effect=lambda clips:{i:"错" for i,_,_ in clips}),
              patch.object(sense_check,"matches",return_value=False),
              self.real_batch(correction=generated,hard_failure=True,limits={"pipeline":plan}) as (_,_,engine,_,writer)):
            engine.set()
            writer.set()
        batch=self.lib.batch_state()
        self.assertEqual(batch["status"],"done",batch)
        self.assertEqual(len(generated),8,generated)
        self.assertEqual(len(set(generated[:2])),2)
        failures=batch["pipeline_failures"]
        self.assertEqual(len(failures),4,failures)
        self.assertEqual({(r["stage"],r["fallback"],r["retries"]) for r in failures},
                         {("sense","previous",1),("final","last",2)})
        self.assertEqual(batch["retry_pending"],0)

    def test_pronunciation_pipeline_and_sense_windows(self):
        from novel_tts.services import quality_regen as regen,sense_check
        import numpy as np
        voice=SimpleNamespace(voice_id="v",design={"speaker":"fixture"})
        engine=SimpleNamespace(name="qwen3tts")
        group=[dict(engine=engine,voice=voice,speed=1.,rate=24000,seed=i,
                    t=dict(cp=dict(config_key="config"),row=dict(sense=True),plan=dict(text=str(i))))
               for i in range(8119)]
        width=replace(self.synth.settings,batch_size=32)
        with (patch.object(self.synth,"settings",width),
              patch.object(self.synth.performance,"enabled",return_value=True),
              patch.object(self.synth.refill_windows,"configured_packs",return_value=4)):
            windows=list(regen._queued_windows(group))
            self.assertEqual([len(jobs) for jobs,_ in windows],[128]*63+[55])
            self.assertTrue(all(len({j["seed"] for j in jobs})==1 for jobs,_ in windows))
            self.assertEqual([text for _,inputs in windows for text,_ in inputs],[str(i) for i in range(8119)])
            packets=[]
            def stream(inputs,*,batch_size,before_decode,on_results,**kwargs):
                for start in range(0,len(inputs),batch_size):
                    ids=list(reversed(range(start,min(start+batch_size,len(inputs)))))
                    packets.append(len(ids))
                    before_decode(ids)
                    on_results([(i,np.array([i]),None) for i in ids],1)
                return self.synth.refill_windows.StreamResult(len(inputs),len(inputs),False)
            engine.synthesize_batch_stream=stream
            with (patch.object(self.synth.quality_pipeline,"adaptive_tail_ram_ok",return_value=True),
                  patch.object(self.synth.refill_windows,"cross_window_enabled",return_value=True)):
                output,stopped=regen._generate_window(engine,windows[0][1],speed=1.,sample_rate=24000,
                    sampling=SimpleNamespace(seed=42),batch_size=32)
            self.assertFalse(stopped)
            self.assertEqual(packets,[32]*4)
            self.assertEqual([pcm.item() for _,pcm,_ in output],list(range(128)))
            with patch.object(self.synth.performance,"enabled",return_value=False):
                self.assertEqual([len(batch) for batch,_ in regen._queued_windows(group[:70])],[32,32,6])
        first_review=threading.Event()
        second_generation=threading.Event()
        def generate(i):
            if i==1:
                self.assertTrue(first_review.wait(3))
                second_generation.set()
            return (i,)
        def publish(i):
            if i==0:
                first_review.set()
                self.assertTrue(second_generation.wait(3))
            return [i]
        self.assertEqual(regen._pipeline(range(4),generate,publish),[0,1,2,3])
        sizes=[]
        def decode(streams):
            sizes.append(len(streams))
            for stream in streams:stream.result=SimpleNamespace(text="通过")
        recognizer=SimpleNamespace(create_stream=lambda:SimpleNamespace(accept_waveform=lambda *args:None),
                                   decode_streams=decode)
        with patch.object(sense_check,"_model",return_value=recognizer):
            heard=sense_check.recognize_many([(i,np.zeros(128),24000) for i in range(18)])
        self.assertEqual(sizes,[8,8,2])
        self.assertEqual(list(heard.values()),["通过"]*18)

    def test_pronunciation_sense_retries_keep_spoken_text(self):
        from novel_tts.services import sense_check,pool_corpus
        from types import SimpleNamespace
        import numpy as np
        api="/api/v1/reader/sense"
        initial=[]
        with (patch.object(sense_check,"enabled",return_value=False),
              patch.object(sense_check,"unavailable",return_value=""),
              patch.object(sense_check,"recognize",return_value="错误")):
            with self.real_batch(correction=initial) as (_,book,engine,_,writer):
                engine.set();writer.set()
            state=self.lib.batch_state()
            self.assertEqual(state["status"],"done",state)
            sense_check.after_batch(state["items"],threading.Event(),lambda progress:None)
            items=self.client.get(api).json()["items"]
            row=next(r for r in items if r["sentence_index"]==0)
            self.assertIn("沐猴罐",row["text"])
            self.assertIn(row["text"],initial)
            generated=[]
            def generate(jobs,**kwargs):
                generated.extend(text for text,_ in jobs)
                return [np.linspace(-.08,.08,48000,dtype=np.float32) for _ in jobs]
            mock=SimpleNamespace(name="mock",version="shutdown-test",synthesize_batch=generate)
            with (patch.object(self.synth,"_engine_for",return_value=mock),
                  patch.object(self.synth.quality,"check_audio",return_value=SimpleNamespace(ok=True)),
                  patch.object(self.synth,"_slow_rate",return_value=None),
                  patch.object(sense_check,"recognize",side_effect=["错误",row["text"]])):
                response=self.client.post(api,json=dict(action="regenerate",tokens=[row["token"]],max_attempts=2))
                self.assertEqual(response.status_code,200,response.text)
                self.wait_for(lambda:not self.lib.generation_slot_reserved())
            self.assertEqual(generated,[row["text"]]*2)
            result=self.client.get(api,params={"run_id":response.json()["run_id"]}).json()
            self.assertEqual(result["regen"]["passed"],1,result)
            self.assertEqual(self.client.get(api+"/progress",params={"run_id":response.json()["run_id"]}).json()["regen"]["window"],1)
            path=self.lib.chunk_manifest_path(book,state["variant_id"],0,0)
            segment=pool_corpus.read_manifest(path)["segments"][0]
            self.assertIn("沐猴冠",segment["raw_text"])
            self.assertEqual(segment["n_text"],row["text"])

    def test_pronunciation_asr_window(self):
        from concurrent.futures import ThreadPoolExecutor
        from novel_tts.services import pronunciation as pron
        with patch.object(pron.os,"cpu_count",return_value=20),patch.object(
                self.synth.quality_pipeline,"_available_ram",side_effect=[None,4<<30,8<<30,16<<30]):
            self.assertEqual([pron._recognition_workers() for _ in range(4)],[1,1,5,6])
        clips=[(n,[0]*(n+1),24000) for n in range(32)]
        def decode(local,clip):
            i=clip[0]
            return i,ValueError("retry") if i==7 else str(i)
        with (ThreadPoolExecutor(4) as executor,patch.object(pron,"_decode_clip",side_effect=decode),
              patch.object(pron.sc,"recognize_many",return_value={7:"7"}) as fallback):
            results=pron._recognize_window(clips,4,executor,threading.local(),lambda:True)
            self.assertEqual(results,{n:str(n) for n in range(32)})
            fallback.assert_called_once_with([clips[7]])

    def test_retry_does_not_wait_for_unrelated_publication(self):
        from novel_tts.services import quality_regen as regen
        retry_started=threading.Event()
        generated=[];written=[];failed=[]
        def generate(i):
            generated.append(i)
            if i==2:retry_started.set()
            return (i,)
        def check(i):
            if i==0:failed.append(2)
            return (i,)
        def next_round():
            result=failed[:];failed.clear()
            return result
        def publish(i):
            if i==1:self.assertTrue(retry_started.wait(3))
            written.append(i)
            return []
        with patch.object(self.synth.quality_pipeline,"adaptive_tail_ram_ok",return_value=True):
            regen._pipeline([0,1],generate,publish,check=check,reservation=lambda _:1024,next_round=next_round)
        self.assertEqual(generated,[0,1,2])
        self.assertEqual(written,[0,1,2])

    def test_pause_and_stop_pronunciation(self):
        from novel_tts.services import sense_check
        import numpy as np
        with self.real_batch(correction=[]) as (_,book,engine,_,writer):
            engine.set();writer.set()
        api="/api/v1/reader/pronunciation"
        query=dict(book=book,voice=self.lib.batch_state()["variant_id"],rules={"沐猴冠":"沐猴贯"})
        r=self.client.post(api,json=query).json()["rows"][0]
        entered=threading.Event();release=threading.Event()
        def generate(jobs,**kwargs):
            entered.set();release.wait(4)
            return [np.linspace(-.08,.08,48000,dtype=np.float32) for _ in jobs]
        mock=SimpleNamespace(name="mock",version="shutdown-test",synthesize_batch=generate)
        with patch.object(self.synth,"_engine_for",return_value=mock),patch.object(sense_check,"unavailable",return_value="no model"):
            payload=dict(query,items=[[*r["position"],r["target"]]],max_attempts=2)
            status=api+"/batch/"+self.client.post(api+"/batch",json=payload).json()["job"]
            try:
                self.assertTrue(entered.wait(4))
                self.assertTrue(self.client.post(status+"/pause").json()["paused"])
                self.assertEqual(self.client.get(api+"/batch").json()["job"],status.split("/")[-1])
                release.set()
                self.assertTrue(self.client.get(status).json()["paused"])
            finally:
                release.set()
                self.client.post(status+"/stop")
            self.wait_for(lambda:not self.client.get(status).json()["running"])
            result=self.client.get(status).json()
            self.assertTrue(result["stopped"])
            self.assertEqual(result["replaced"],0)
            self.assertEqual(self.client.post(api,json=query).json()["rows"][0]["position"],r["position"])

    def test_all_books_pronunciation_timing(self):
        from novel_tts.services import sense_check,quality_regen as regen
        import numpy as np
        with self.real_batch(pronunciation_rows=95,second_book=True) as (_,book,engine,_,writer):
            engine.set();writer.set()
        api="/api/v1/reader/pronunciation"
        queries=[]
        for b in (book,"second-book"):
            query=dict(book=b,voice=self.lib.batch_state()["variant_id"],rules={"沐猴冠":"沐猴贯"})
            rows=self.client.post(api,json=query).json()["rows"]
            queries.append(dict(query,items=[[*r["position"],r["target"]] for r in rows],max_attempts=2))
        sizes=[];starts=[];durations={}
        def generate(jobs,**kwargs):
            starts.append(time.perf_counter());sizes.append(len(jobs))
            time.sleep(.025)
            return [np.linspace(-.08,.08,12000+i+len(sizes)*100,dtype=np.float32) for i in range(len(jobs))]
        def timed(fn):
            def measure(*args,**kwargs):
                tick=time.perf_counter()
                try:return fn(*args,**kwargs)
                finally:durations[fn.__name__]=durations.get(fn.__name__,0)+time.perf_counter()-tick
            return measure
        mock=SimpleNamespace(name="mock",version="shutdown-test",synthesize_batch=generate)
        with (patch.object(self.synth,"_engine_for",return_value=mock),
              patch.object(self.synth,"settings",replace(self.synth.settings,batch_size=32)),
              patch.object(self.synth.quality,"check_audio",return_value=SimpleNamespace(ok=True)),
              patch.object(self.synth,"_slow_rate",return_value=None),
              patch.object(sense_check,"unavailable",return_value=""),
              patch.object(sense_check,"recognize_many",side_effect=lambda clips:{i:"通过" for i,_,_ in clips}),
              patch.object(sense_check,"matches",return_value=True),
              patch("novel_tts.services.pronunciation.verdict",return_value="目标读音匹配"),
              patch.object(regen,"_replace",timed(regen._replace)),
              patch.object(regen,"_check_window",timed(regen._check_window)),
              patch.object(regen,"_load_model",timed(regen._load_model))):
            tick=time.perf_counter()
            status=api+"/batch/"+self.client.post(api+"/batch",json=queries).json()["job"]
            self.wait_for(lambda:not self.client.get(status).json()["running"],seconds=60)
            result=self.client.get(status).json()
            print("ALL_BOOKS",sizes,"starts",[round(t-tick,3) for t in starts],"elapsed",round(time.perf_counter()-tick,3),durations)
            self.assertEqual(result["passed"],96,result)
            self.assertEqual(sizes,[32,32,32])

    def test_pronunciation_selected_batch(self):
        from novel_tts.services import sense_check
        from types import SimpleNamespace
        import numpy as np
        with self.real_batch(correction=[],two_matches=True,second_book=True) as (_,book,engine,_,writer):
            engine.set();writer.set()
        api="/api/v1/reader/pronunciation"
        query=dict(book=book,voice=self.lib.batch_state()["variant_id"],rules={"沐猴冠":"沐猴贯"})
        rows=self.client.post(api,json=query).json()["rows"]
        self.assertEqual(len(rows),2)
        payload=dict(query,items=[[*r["position"],r["target"]] for r in rows],max_attempts=2)
        other=dict(query,book="second-book")
        extra=self.client.post(api,json=other).json()["rows"][0]
        second=dict(other,items=[[*extra["position"],extra["target"]]],max_attempts=1)
        self.assertEqual(self.client.post(api+"/batch",json=[payload,payload]).status_code,409)
        self.assertEqual(self.client.post(api+"/batch",json=dict(payload,max_attempts=0)).status_code,422)
        batches=[]
        def generate(jobs,**kwargs):
            batches.append(len(jobs))
            return [np.linspace(-.08,.08,48000+len(batches)*1000,dtype=np.float32) for job in jobs]
        mock=SimpleNamespace(name="mock",version="shutdown-test",synthesize_batch=generate)
        with (patch.object(self.synth,"_engine_for",return_value=mock),
              patch.object(self.synth,"settings",replace(self.synth.settings,batch_size=2)),
              patch.object(self.synth.quality,"check_audio",return_value=SimpleNamespace(ok=True)),
              patch.object(self.synth,"_slow_rate",return_value=None),
              patch.object(sense_check,"unavailable",return_value=""),
              patch.object(sense_check,"recognize",side_effect=["实为沐猴贯","错误","错误","错误"])):
            submission=self.client.post(api+"/batch",json=[payload,second])
            self.assertEqual(submission.status_code,200,submission.text)
            status=api+"/batch/"+submission.json()["job"]
            self.wait_for(lambda:not self.client.get(status).json()["running"])
            result=self.client.get(status).json()
        self.assertEqual(batches,[2,1,1],result)
        self.assertEqual((result["done"],result["passed"],result["failed"]),(3,1,2),result)
        other_after=self.client.post(api,json=other).json()["rows"][0]
        self.assertEqual(other_after["position"][3],result["updates"]["2"]["asset"])
        self.assertIn("已尝试 1 次",other_after["review"])
        self.assertIn("已尝试 2 次",result["errors"]["1"])
        after=self.client.post(api,json=query).json()["rows"]
        self.assertTrue(after[0]["confirmed"])
        self.assertEqual(result["replaced"],3)
        self.assertNotEqual(after[1]["position"],rows[1]["position"])
        self.assertEqual(after[1]["position"][3],result["updates"]["1"]["asset"])
        self.assertIn("沐猴贯",after[1]["spoken"])
        self.assertIn("已替换，待复核",after[1]["review"])
        self.assertFalse(after[1]["confirmed"])
        import wave,io
        audio=self.client.post(api,json=dict(query,position=after[1]["position"],listen=True)).content
        with wave.open(io.BytesIO(audio)) as wav:
            # Both books finish their first pass before the first book retries.
            self.assertEqual(wav.getnframes(),51000)

    def test_pronunciation_before_batch(self):
        from novel_tts.services import sense_check
        url="/api/v1/reader/pronunciation"
        from novel_tts.services import pronunciation as pron
        lib=self.client.get(url+"/library").json()
        self.assertEqual((len(lib["DEFAULT_RULES"]),len(lib["EXPERIMENTAL_RULES"])),(196,5))
        rewrite=pron.compile_rules(pron.DEFAULTS).rewrite
        self.assertEqual(rewrite("一行代码"),"一航代码")
        self.assertEqual(rewrite("第2行"),"第2航")
        self.assertEqual(rewrite("单行道"),"单行道")
        rules=self.client.get(url).json()
        self.assertEqual(self.client.post(url+"/validate",json=dict(rules=rules)).status_code,200)
        self.assertEqual(self.client.post(url+"/validate",json=dict(rules={"沐猴冠":"沐猴马"})).status_code,400)
        calls=[]
        with self.real_batch(correction=calls) as (ident,book,engine,writing,writer):
            self.assertTrue(any("沐猴罐" in t for t in calls),calls)
            self.assertEqual(self.lib.batch_state()["pronounce_count"],1)
            engine.set();writer.set()
        state=self.lib.batch_state()
        self.assertEqual(state["status"],"done",state)
        body=dict(book=book,voice=state["variant_id"],rules=rules)
        data=self.client.post(url,json=body).json()
        row=data["rows"][0]
        self.assertIn("沐猴冠",row["raw"])
        self.assertIn("沐猴罐",row["spoken"])
        body["position"]=row["position"]
        for heard,want in [("实为幕侯官","读音不符"),("实为沐猴冠","多音字待试听"),("实为沐猴罐","目标读音匹配")]:
            with patch.object(sense_check,"recognize",return_value=heard):
                self.assertEqual(self.client.post(url,json=body).json()["result"],want)
        self.assertTrue(self.client.post(url,json=dict(body,listen=True)).content.startswith(b"RIFF"))
        from types import SimpleNamespace
        import numpy as np
        def generate(jobs,**kw):
            self.assertIn("沐猴贯",jobs[0][0])
            return [np.linspace(-.08,.08,48000,dtype=np.float32)]
        mock=SimpleNamespace(name="mock",version="shutdown-test",synthesize_batch=generate)
        body.update(redo=True,rules={"沐猴冠":"沐猴贯"})
        with patch.object(self.synth,"_engine_for",return_value=mock), \
             patch.object(self.synth.quality,"check_audio",return_value=SimpleNamespace(ok=True)), \
             patch.object(self.synth,"_slow_rate",return_value=None):
            new=self.client.post(url,json=body)
            self.assertEqual(new.status_code,200,new.text[:200])
            body["candidate"]=new.json()["candidate"]
            result=self.client.post(url,json=body)
            self.assertEqual(result.status_code,200,result.text[:200])
            self.assertEqual(self.client.post(url,json=body).status_code,409)
        updated=self.client.post(url,json=dict(book=book,voice=body["voice"],rules=body["rules"])).json()["rows"][0]
        self.assertIn("沐猴贯",updated["spoken"])
        self.assertTrue(updated["confirmed"])
        self.assertFalse(self.client.post(url,json=dict(book=book,voice=body["voice"],rules=rules)).json()["rows"][0]["confirmed"])
        self.assertEqual(row["raw"],updated["raw"])
        approved=url+"/approved?book="+book
        self.assertEqual(self.client.get(approved).json(),[])
        self.assertEqual(updated["hits"],["沐猴冠"])
        terms=set()
        pron.compile_rules(rules).rewrite("宰相沐猴冠，一行代码",terms)
        self.assertTrue({"宰相","沐猴冠"}<=terms)
        payload=dict(previous=[],items=sorted(terms))
        self.assertEqual(self.client.post(approved,json=payload).json(),sorted(terms))
        self.assertEqual(self.client.post(approved,json=payload).status_code,409)
        self.assertEqual(pron.compile_rules(rules,book).rewrite("宰相沐猴冠，一行代码"),"宰相沐猴冠，一行代码")
        self.lib.register("other-book","Other",[dict(index=0,title="Other",sentences=["沐猴冠。"])],total=1)
        self.assertEqual(self.client.get(url+"/approved?book=other-book").json(),[])
        contexts=[dict(book_id=b,chunk_sentences=1,tasks=[(0,0)],meta=self.lib._read_book(b)) for b in (book,"other-book")]
        contexts[0]["meta"]=contexts[1]["meta"]
        maps,count=pron.prepare(contexts,rules,threading.Event())
        self.assertEqual(count,1)
        self.assertFalse(maps[book])
        self.assertIn("沐猴罐",next(iter(maps["other-book"].values())))
        query=dict(book=book,voice=body["voice"],rules=body["rules"])
        self.assertEqual(self.client.post(url,json=query).json()["rows"],[])
        self.assertEqual(self.client.post(approved,json=dict(previous=sorted(terms),items=[])).json(),[])
        self.assertEqual(self.client.post(url,json=query).json()["rows"][0]["position"],updated["position"])
        self.lib._SUMMARY_CACHE.clear()
        self.lib._BOOK_CACHE.clear()
        with self.real_batch(correction=[],append_sentence=True) as (_,_,engine,_,writer):
            engine.set();writer.set()
        self.assertEqual(self.lib.batch_state()["status"],"done",self.lib.batch_state())
        restored=self.client.post(url,json=query).json()["rows"][0]
        self.assertTrue(restored["confirmed"],restored)
        self.assertEqual(restored["position"],updated["position"])
        self.assertTrue(self.client.post(url,json=dict(query,position=restored["position"],listen=True)).content.startswith(b"RIFF"))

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

    def test_shutdown_preselected_on_creation(self):
        self.assertTrue(self.get()["can_preselect"])
        self.assertEqual(self.remote.post(BASE+"/job",headers=ORIGIN,json=dict(books=[],shutdown_after=True)).status_code,403)
        with self.real_batch(limits=dict(shutdown_after=True)) as (ident,book,engine,_,writer):
            self.assertTrue(self.get()["armed"])
            self.assertEqual(self.get()["task_id"],ident)
            self.post(ident,False)
            engine.set();writer.set()
        self.assertFalse(self.timers)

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
        with patch.object(quality_regen,"start_requests") as start:
            with self.real_batch() as (ident,book,engine,writing,writer):
                self.post(ident,True);engine.set();self.assertTrue(writing.wait(5))
                self.assertEqual(self.get()["state"],"armed");self.assertFalse(self.timers)
                writer.set()
                self.wait_for(lambda:self.get()["state"]=="countdown")
            start.assert_not_called()
            self.post(ident,False)
        self.assertFalse(self.shutdowns)

    def test_sense_before_qc_and_countdown(self):
        from novel_tts.services import sense_check
        entered,finish=threading.Event(),threading.Event()
        def scan(clips):
            entered.set()
            if not finish.wait(6):raise ValueError("检测超时")
            return {i:"ok" for i,_,_ in clips}
        with patch.object(sense_check,"recognize_many",side_effect=scan), patch.object(sense_check,"matches",return_value=True):
            with self.real_batch(sense_after=True) as (ident,book,engine,writing,writer):
                self.post(ident,True)
                try:
                    engine.set()
                    self.assertTrue(entered.wait(5))
                    self.assertFalse(writing.is_set() or self.timers or self.synth.quality.check_audio.called)
                finally:
                    finish.set()
                    writer.set()
            self.assertEqual(self.get()["state"],"countdown")
            self.post(ident,False)

    def test_sense_error_stops_before_qc(self):
        from novel_tts.services import sense_check
        with patch.object(sense_check,"recognize_many",side_effect=lambda clips:{i:ValueError("模拟识别失败") for i,_,_ in clips}):
            with self.real_batch(sense_after=True) as (ident,book,engine,writing,writer):
                self.post(ident,True)
                engine.set();writer.set()
        state=self.lib.batch_state()
        self.assertEqual(state["status"],"error",state)
        self.assertIn("模拟识别失败",state["message"])
        self.assertFalse(self.timers or self.shutdowns or writing.is_set())

    def test_independent_gate_retries(self):
        from novel_tts.services import sense_check
        events=[];spoken=[]
        def match(text,heard):
            events.append(("sense",text))
            return events.count(("sense",text))>1
        def qc(text):
            events.append(("qc",text))
            ok=events.count(("qc",text))>1
            return self.synth.quality.QualityReport(ok=ok,issues=[] if ok else ["duration_too_long"])
        with patch.object(sense_check,"recognize_many",side_effect=lambda clips:{i:"heard" for i,_,_ in clips}), \
             patch.object(sense_check,"matches",side_effect=match):
            with self.real_batch(sense_after=True,correction=spoken,qc_hook=qc,limits=dict(qc_retries=1)) as (_,_,engine,_,writer):
                engine.set();writer.set()
        state=self.lib.batch_state()
        self.assertEqual(state["status"],"done",state)
        self.assertEqual((state["pronounce_count"],state["sense_failures"],state["qc_failures"]),(1,2,2))
        self.assertEqual(sum("沐猴罐" in t for t in spoken),3)
        for t in set(text for _,text in events):
            self.assertEqual([gate for gate,text in events if text==t],["sense","sense","qc","sense","qc"])

    def test_zero_qc_retries(self):
        with self.real_batch(hard_failure=True,limits=dict(qc_retries=0)) as (_,_,engine,_,writer):
            engine.set();writer.set()
        state=self.lib.batch_state()
        self.assertEqual(state["status"],"completed_with_failures",state)
        self.assertEqual(state["qc_failures"],2)

    def test_sense_exhaustion_skips_qc(self):
        from novel_tts.services import sense_check
        with patch.object(sense_check,"recognize_many",side_effect=lambda clips:{i:"bad" for i,_,_ in clips}), \
             patch.object(sense_check,"matches",return_value=False):
            with self.real_batch(sense_after=True) as (_,_,engine,writing,writer):
                engine.set();writer.set()
        state=self.lib.batch_state()
        self.assertEqual(state["status"],"completed_with_failures",state)
        self.assertEqual((state["sense_retries"],state["qc_retries"]),(1,3))
        self.assertEqual((state["sense_failures"],state["qc_failures"]),(4,0))
        self.assertFalse(writing.is_set())


    def _tail_record(self,state):
        from novel_tts.services import quality_regen,pool_corpus
        pool=pool_corpus.get_pool();stamp=quality_regen._now()
        with pool._tx() as db:
            db.execute("""INSERT INTO quality_regenerations
                (token,nonce,state,expected_asset,requested_at,updated_at)
                VALUES ('synthetic-token','synthetic-nonce',?,'old-asset',?,?)""",(state,stamp,stamp))

    def test_real_failed_tail_record_cancels_even_normal_batch_done(self):
        with self.real_batch() as (ident,book,engine,writing,writer):
            self.post(ident,True);engine.set();self.assertTrue(writing.wait(5))
            self._tail_record("failed")
            writer.set()
        self.assertEqual(self.lib.batch_state()["status"],"done")
        self.assertIn("再生失败",self.get()["reason"]);self.assertFalse(self.timers or self.shutdowns)

    def test_real_unpublished_tail_record_cancels_even_normal_batch_done(self):
        from novel_tts.services import quality_regen
        with patch.object(quality_regen,"run_pending") as drain:
            with self.real_batch() as (ident,book,engine,writing,writer):
                self.post(ident,True);engine.set();self.assertTrue(writing.wait(5))
                self._tail_record("prepared")
                writer.set()
            drain.assert_not_called()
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

    def test_exhaustion_proof_final_rescue_and_same_seed_budget(self):
        from novel_tts.services import shutdown_completion
        # One official same-seed capacity recovery, 2 ordinary new seed
        # retries, then 1 isolated final B1 rescue with a unique new seed.
        seeds=[45,45,46,47,48]
        row=dict(reason="generation_cap_no_eos",attempts=5,retry_count=4)
        proof=dict(budget=2,full_budget_recovery_pending=False,full_budget_recovery_attempts=1,
                   failure_source="true_no_eos",engine_name="qwen3tts",rescue_required=True,
                   rescue=dict(mode="isolated_b1",batch_size=1,status="failed",full_budget=True,prior_seeds=seeds[:-1],
                               seed=48,attempt=5))
        detail=dict(seeds=seeds,terminal_retry_proof=proof,engine_error="no EOS",
                    metrics=dict(generation_limit=1024))
        self.assertTrue(shutdown_completion._valid_exhaustion(row,detail))
        for bad in ({**proof,"rescue":None},{**proof,"rescue":{**proof["rescue"],"status":"hard_pass_pending_commit"}},
                    {**proof,"rescue":{**proof["rescue"],"seed":47}},
                    {**proof,"rescue":{**proof["rescue"],"prior_seeds":[45,46,47]}},
                    {**proof,"rescue":{**proof["rescue"],"batch_size":32}},
                    {**proof,"failure_source":"unverified_engine"}):
            self.assertFalse(shutdown_completion._valid_exhaustion(row,{**detail,"terminal_retry_proof":bad}))
        self.assertFalse(shutdown_completion._valid_exhaustion(row,{**detail,"metrics":{"generation_limit":256,"graph_capacity_recovery":True}}))

    def test_real_hard_qc_terminal_failure_natural_countdown(self):
        with self.real_batch(hard_failure=True) as (ident,book,engine,writing,writer):
            self.post(ident,True);engine.set();writer.set()
        self.assertEqual(self.lib.batch_state()["status"],"completed_with_failures")
        self.assertEqual(self.get()["state"],"countdown")
        self.assertIn("跳过 2 个片段",self.get()["reason"])
        self.assertFalse(self.shutdowns)
        self.post(ident,False)

    def test_real_ten_terminal_skips_mixed_books_and_fresh_restart_retry(self):
        with self.real_batch(hard_count=10) as (ident,book,engine,writing,writer):
            self.post(ident,True);engine.set();writer.set()
            self.wait_for(lambda:self.get()["state"]!="armed",seconds=20)
            self.assertEqual(self.lib.batch_state()["status"],"completed_with_failures")
            self.assertEqual(self.get()["state"],"countdown")
            self.assertIn("跳过 10 个片段",self.get()["reason"])
            old=self.timers[-1]
            self.now+=60;old.fire()
            self.assertEqual(self.shutdowns,[160.])
            # Fresh process-local controller/job memory; same on-disk corpus.
            fresh=self.module.ShutdownPlan(runner=lambda:self.fail("old task must never shut down"))
            from novel_tts import engines
            with (patch.object(self.module,"plan",fresh),
                  patch.object(self.lib,"_BATCH",None),
                  patch.object(self.lib,"_BATCH_LOADED",False),
                  patch.object(self.lib,"_JOBS",{}),
                  patch.object(self.synth.quality,"check_audio",return_value=self.synth.quality.QualityReport(ok=True)),
                  patch.object(engines,"get_engine",return_value=self.synth._engine_for())):
                self.assertFalse(self.get()["armed"]);self.post(ident,True,409)
                res=self.client.get(BASE+"/quality-issues",params={"kind":"terminal","status":"unresolved","task_id":ident})
                self.assertEqual(res.status_code,200,res.text)
                rows=res.json()["items"]
                self.assertEqual(len(rows),10,res.json())
                self.assertTrue(all(x["status"]=="unresolved" for x in rows))
                # User can still retry an actual failed sentence after restart.
                res=self.client.post(BASE+"/failures/retry",json={"ids":[rows[0]["id"]]})
                self.assertEqual(res.status_code,200,res.text)
                self.wait_for(lambda:not self.lib.generation_slot_reserved() and not self.lc.info()["active_scopes"],seconds=15)
                self.assertFalse(self.get()["armed"])
                fixed=self.lib.failure_store.fetch(self.lib._failure_file(),[rows[0]["id"]])
                self.assertEqual(fixed[0]["status"],"resolved",self.lib.batch_state())
                self.assertEqual(self.lib.list_failures(status="unresolved")["total"],9)

    def test_qwen_capped_terminal_proof_allows_countdown(self):
        with self.real_batch(hard_failure=True,engine_label="qwen3tts") as (ident,book,engine,writing,writer):
            self.post(ident,True);engine.set();writer.set()
        self.assertEqual(self.lib.batch_state()["status"],"completed_with_failures")
        self.assertEqual(self.get()["state"],"countdown")
        failures=self.lib.list_failures(task_id=ident)["items"]
        self.assertEqual(len(failures),2)
        for failure in failures:
            proof=failure["detail"]["terminal_retry_proof"]
            self.assertFalse(proof["rescue_required"])
            self.assertEqual(proof["engine_name"],"qwen3tts")
            self.assertEqual(failure["attempts"],4)
        self.post(ident,False)

    def test_real_true_no_eos_exhausted_counts_as_terminal_skip(self):
        with self.real_batch(cap_failure=True) as (ident,book,engine,writing,writer):
            self.post(ident,True);engine.set();writer.set()
        self.assertEqual(self.lib.batch_state()["status"],"completed_with_failures")
        self.assertEqual(self.get()["state"],"countdown")
        self.assertIn("跳过 2 个片段",self.get()["reason"])
        self.post(ident,False)

    def test_real_unclassified_engine_error_does_not_shutdown(self):
        with self.real_batch(engine_failure=True) as (ident,book,engine,writing,writer):
            self.post(ident,True);engine.set();writer.set()
        self.assertEqual(self.lib.batch_state()["status"],"error")
        self.assertEqual(self.get()["state"],"cancelled");self.assertFalse(self.timers or self.shutdowns)

    def test_other_unpublished_block_cannot_hide_behind_terminal_failures(self):
        def mutate(batch,stop,contexts):
            # Counters can lie; remove an actual successful receipt while
            # retaining the terminal record, final status and saved counters.
            ctx=next(c for c in contexts if c.get("published_chunks"))
            ctx["published_chunks"].pop()
        with self.real_batch(hard_count=2,mutate_terminal=mutate) as (ident,book,engine,writing,writer):
            self.post(ident,True);engine.set();writer.set()
        self.assertEqual(self.lib.batch_state()["status"],"completed_with_failures")
        self.assertEqual(self.get()["state"],"cancelled");self.assertFalse(self.timers or self.shutdowns)

    def test_missing_committed_part_in_failed_chunk_cancels(self):
        def mutate(batch,stop,contexts):
            from novel_tts.services import pool_corpus
            # Actual isolated database only: missing successful part from a
            # chunk with a true failure must not masquerade as a QC-only skip.
            with pool_corpus.get_pool()._tx() as db:
                rec=db.execute("SELECT owner,generation,sentence,part FROM pending_parts LIMIT 1").fetchone()
                self.assertIsNotNone(rec)
                db.execute("DELETE FROM pending_parts WHERE owner=? AND generation=? AND sentence=? AND part=?",tuple(rec))
        with self.real_batch(hard_count=2,mutate_terminal=mutate) as (ident,book,engine,writing,writer):
            self.post(ident,True);engine.set();writer.set()
        self.assertEqual(self.get()["state"],"cancelled");self.assertFalse(self.timers or self.shutdowns)

    def test_missing_or_unproved_terminal_record_cancels(self):
        def mutate(batch,stop,contexts):
            with closing(sqlite3.connect(self.lib._failure_file())) as db, db:
                db.execute("UPDATE failures SET detail='{}' WHERE batch_id=?",(batch["id"],))
        with self.real_batch(hard_failure=True,mutate_terminal=mutate) as (ident,book,engine,writing,writer):
            self.post(ident,True);engine.set();writer.set()
        self.assertEqual(self.get()["state"],"cancelled");self.assertFalse(self.timers or self.shutdowns)

    def test_persisted_hard_retry_pending_cancels_even_if_ram_counter_zero(self):
        def mutate(batch,stop,contexts):
            import json
            with closing(sqlite3.connect(self.lib._failure_file())) as db, db:
                row=db.execute("SELECT detail FROM failures WHERE batch_id=? LIMIT 1",(batch["id"],)).fetchone()
                ident=json.loads(row[0])["approval_identity"]
                db.execute("INSERT INTO retry_failures VALUES (?,?)",(ident,"{}"))
        with self.real_batch(hard_failure=True,mutate_terminal=mutate) as (ident,book,engine,writing,writer):
            self.post(ident,True);engine.set();writer.set()
        self.assertEqual(self.get()["state"],"cancelled")
        self.assertIn("待硬质检",self.get()["reason"]);self.assertFalse(self.timers or self.shutdowns)

    def test_persisted_soft_retry_pending_cancels_even_if_ram_counter_zero(self):
        def mutate(batch,stop,contexts):
            from novel_tts.services import pool_corpus
            with pool_corpus.get_pool()._tx() as db:
                rec=db.execute("SELECT owner,generation,sentence,part FROM pending_parts LIMIT 1").fetchone()
                self.assertIsNotNone(rec)
                db.execute("""INSERT INTO pending_slow(owner,generation,sentence,part,base_seed,budget,attempts,best_rate,state)
                    VALUES (?,?,?,?,42,2,1,.4,'pending')""",tuple(rec))
        with self.real_batch(hard_count=2,mutate_terminal=mutate) as (ident,book,engine,writing,writer):
            self.post(ident,True);engine.set();writer.set()
        self.assertEqual(self.get()["state"],"cancelled")
        self.assertIn("待尾部择优",self.get()["reason"]);self.assertFalse(self.timers or self.shutdowns)

    def test_qc_terminal_write_failed_is_not_natural_completion(self):
        with patch.object(self.lib.failure_store,"record",side_effect=OSError("terminal SQL commit failed")):
            with self.real_batch(hard_failure=True) as (ident,book,engine,writing,writer):
                self.post(ident,True);engine.set();writer.set()
        self.assertEqual(self.lib.batch_state()["status"],"error")
        self.assertEqual(self.get()["state"],"cancelled")
        self.assertFalse(self.timers or self.shutdowns)

    def test_real_qc_final_batch_save_missing_no_shutdown(self):
        with self.real_batch(hard_failure=True,drop_final_batch=True) as (ident,book,engine,writing,writer):
            self.post(ident,True);engine.set();writer.set()
        self.assertEqual(self.lib.batch_state()["status"],"completed_with_failures")
        self.assertIn("持久",self.get()["reason"]);self.assertFalse(self.timers or self.shutdowns)

    def test_real_qc_final_child_save_missing_no_shutdown(self):
        with self.real_batch(hard_failure=True,drop_final_job=True) as (ident,book,engine,writing,writer):
            self.post(ident,True);engine.set();writer.set()
        self.assertEqual(self.lib.batch_state()["status"],"completed_with_failures")
        self.assertIn("子任务",self.get()["reason"]);self.assertFalse(self.timers or self.shutdowns)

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
