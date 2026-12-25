"""Bounded FIFO CPU quality owner: no GPU, isolated TEMP only."""
import os
import hashlib
import tempfile
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from dataclasses import replace
from unittest.mock import patch

import numpy as np


class AsyncQualityPipelineTests(unittest.TestCase):
    def setUp(self):
        src=str(Path(__file__).resolve().parents[1]/"synthesis/src")
        self.enterContext(patch.object(sys,"path",[src,*sys.path]))
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ,NOVEL_TTS_DATA_DIR=str(self.root/"data"),
            NOVEL_TTS_CACHE_DIR=str(self.root/"cache"),NOVEL_TTS_TMP=str(self.root),
            NOVEL_TTS_ASYNC_QC="1",NOVEL_TTS_SHARED_POOL="1",NOVEL_TTS_SENTENCE_VARIANTS="1"))
        from novel_tts.services import quality_pipeline, synth
        from novel_tts.engines import performance
        self.qp=quality_pipeline;self.synth=synth;self.perf=performance
        self.enterContext(patch.object(quality_pipeline,"_available_ram",return_value=12*1024**3))
        self.perf.reset_pipeline()
        self.addCleanup(self.perf.finish_pipeline)

    def test_fifo_snapshot_overlap_and_true_capacity_wait(self):
        entered=threading.Event(); release=threading.Event();results=[]
        original=np.arange(240,dtype=np.float32)
        def first(rows):
            entered.set()
            self.assertTrue(release.wait(2))
            self.assertFalse(rows[0][1].flags.writeable)
            results.append(float(rows[0][1][12]))
            return 0,0,0
        def second(rows):
            results.append(float(rows[0][1][12]));return 0,0,0
        with self.qp.OrderedQualityQueue() as q:
            q.preflight(1024)
            q.submit([(0,original,None)],first);q.released_returned()
            self.assertTrue(entered.wait(1))
            original[:]=99
            # Next engine can run while first window's QC is deliberately blocked.
            q.preflight(1024)
            self.perf.set_pipeline_phase("producer","engine_infer")
            time.sleep(.02)
            snap=self.perf.snapshot()["pipeline"]
            self.assertEqual(snap["phases"]["producer"]["phase"],"engine_infer")
            self.assertEqual(snap["phases"]["qc"]["phase"],"quality_delivery")
            self.assertGreater(snap["qc"]["gpu_qc_overlap_ms"],0)
            self.perf.set_pipeline_phase("producer","qc_dispatch")
            q.submit([(0,original,None)],second);q.released_returned()
            self.assertEqual(self.perf.snapshot()["pipeline"]["qc"]["pending_windows"],2)
            timer=threading.Timer(.04,release.set);timer.start()
            try:q.preflight(1024)
            finally:timer.join()
        self.assertEqual(results,[12.,99.])
        m=self.perf.snapshot()["pipeline"]["qc"]
        self.assertEqual(m["admitted_parts"],2);self.assertEqual(m["completed_parts"],2)
        self.assertEqual(m["generated_rows"],2);self.assertEqual(m["undelivered_rows"],0)
        self.assertEqual(m["peak_windows"],2);self.assertEqual(m["pending_windows"],0)
        self.assertEqual(m["pending_pcm_bytes"],0);self.assertEqual(m["returned_pcm_bytes"],0)
        self.assertEqual(m["generation_reserved_bytes"],0)
        self.assertGreater(m["capacity_wait_ms"],0)
        self.assertGreater(m["gpu_qc_overlap_ms"],0)

    def test_memory_emergency_fallback_and_no_new_inference_below_reserve(self):
        with patch.object(self.qp,"_available_ram",return_value=1536*1024**2):
            with self.qp.OrderedQualityQueue() as q:
                pcm=np.zeros(5*1024**2,np.float32)
                q.preflight(pcm.nbytes)
                caller=threading.get_ident()
                def work(rows):
                    self.assertIs(rows[0][1],pcm)
                    self.assertEqual(threading.get_ident(),caller)
                    return 0,0,0
                q.submit([(0,pcm,None)],work);q.released_returned()
        m=self.perf.snapshot()["pipeline"]["qc"]
        self.assertEqual(m["sync_fallback_windows"],1);self.assertEqual(m["completed_parts"],1)
        self.assertEqual(m["pending_pcm_bytes"],0)
        self.assertEqual(m["peak_pcm_bytes"],pcm.nbytes)
        with patch.object(self.qp,"_available_ram",return_value=300*1024**2):
            with self.qp.OrderedQualityQueue() as q:
                with self.assertRaises(MemoryError):q.preflight(1024)

    def test_official_max_cap_reserves_every_row_and_admission_guard(self):
        # Graph can enforce each row's cap, official fallback may use one
        # maximum across the entire batch; one long row must reserve all rows.
        from novel_tts.engines.qwen3tts import _max_new_tokens
        jobs=[("短",None)]*127+[("长"*79,None)]
        maximum=max(_max_new_tokens(t) for t,_ in jobs)
        expected=int(len(jobs)*(maximum*.08+.16)*24000*4)
        reserved=self.qp.raw_window_reservation(jobs,24000,1.,"qwen3tts")
        self.assertEqual(reserved,expected)
        self.assertGreater(reserved,800*1024**2)
        self.assertEqual(self.qp.raw_window_reservation(jobs,24000,.5,"qwen3tts"),2*reserved)
        with patch.object(self.qp,"_available_ram",return_value=1536*1024**2):
            with self.qp.OrderedQualityQueue() as q:
                with self.assertRaises(MemoryError):q.preflight(reserved)
                self.assertEqual(self.perf.snapshot()["pipeline"]["qc"]["generation_reserved_bytes"],0)
        with self.qp.OrderedQualityQueue() as q:
            q.preflight(reserved)
            m=self.perf.snapshot()["pipeline"]["qc"]
            self.assertEqual(m["generation_reserved_bytes"],reserved)
            self.assertEqual(m["capacity_wait_ms"],0)
            self.assertEqual(m["pending_pcm_bytes"],0)

    def test_worker_fault_during_inflight_generation_marks_unprocessed_rows(self):
        entered=threading.Event();release=threading.Event();pcm=np.zeros(240,np.float32)
        def fail(rows):
            entered.set();self.assertTrue(release.wait(2));raise OSError("persist fault")
        def never(rows):
            self.fail("a newer window cannot publish after a prior worker failure")
        with self.qp.OrderedQualityQueue() as q:
            q.preflight(1000);q.submit([(0,pcm,None)],fail);q.released_returned()
            self.assertTrue(entered.wait(1))
            q.preflight(1000)
            release.set()
            # Reap an actual prior failure, not a supposed unattempted row.
            deadline=time.monotonic()+2
            while q.failed is None and time.monotonic()<deadline:time.sleep(.001)
            with self.assertRaises(OSError):q.submit([(0,pcm,None)],never)
            q.released_returned()
        m=self.perf.snapshot()["pipeline"]["qc"]
        self.assertEqual(m["generated_rows"],2);self.assertEqual(m["undelivered_rows"],1)
        self.assertEqual(m["failed_window_rows"],1);self.assertEqual(m["completed_parts"],0)
        self.assertEqual(m["pending_pcm_bytes"],0)

    def test_formal_gpu_next_window_starts_before_qc_then_stop_drains_all(self):
        from novel_tts.services import pool_corpus,failure_store
        from novel_tts.platform import audio
        if not audio.ffmpeg_available():self.skipTest("FFmpeg unavailable")
        s=self.synth;entered=threading.Event();next_started=threading.Event();stop=threading.Event()
        engine_calls=[];checked=[];published=[]
        def generate(jobs,**kw):
            self.assertEqual(threading.get_ident(),caller)
            engine_calls.append((kw["sampling"].seed,[t for t,_ in jobs]))
            if len(engine_calls)==2:
                self.assertTrue(entered.wait(2))
                next_started.set()
                stop.set()
            return [np.random.default_rng(int.from_bytes(hashlib.sha256(t.encode()).digest()[:8],"little")).uniform(-.1,.1,2400).astype(np.float32)
                    for t,_ in jobs]
        def check(piece,sr,text):
            self.assertNotEqual(threading.get_ident(),caller)
            self.assertFalse(piece.flags.writeable)
            if not checked:
                entered.set()
                self.assertTrue(next_started.wait(2),"next GPU window waited for first QC")
            checked.append(text)
            return s.quality.QualityReport(ok=True)
        caller=threading.get_ident()
        engine=SimpleNamespace(name="mock",synthesize_batch=generate)
        groups=[[f"第{i}个独立测试句子。" for i in range(5)], [f"第{i}个独立测试句子。" for i in range(5,10)]]
        retries=failure_store.RetryFailures(self.root/"retry.sqlite3")
        def factory(scope,ch,chunk,group_hash,config,rate):
            return pool_corpus.pending_chunk(scope,ch,chunk,group_hash,config,rate,"opus",24000)
        with patch.object(s,"_engine_for",return_value=engine),patch.object(s,"settings",replace(s.settings,batch_size=4)),patch.object(s.quality,"check_audio",side_effect=check),patch.object(s,"_slow_rate",return_value=None):
            result=s.synthesize_groups_streaming(groups,s.VoiceAsset("test","test","preset"),
                auto_markup=False,partial_dirs=[self.root/"book-a",self.root/"book-b"],
                group_keys=[(0,0),(0,0)],checkpoint_factory=factory,retry_failures=retries,
                sampling={"seed":42},on_group=lambda i,r:published.append(i),should_stop=stop.is_set)
        self.assertTrue(result["stopped"]);self.assertEqual(len(engine_calls),2)
        self.assertEqual(len(checked),8);self.assertEqual(engine_calls[0][0],42)
        self.assertEqual(engine_calls[1][0],42)
        m=self.perf.snapshot()["pipeline"]
        self.assertEqual(m["qc"]["generated_rows"],8)
        self.assertEqual(m["qc"]["completed_parts"],8)
        self.assertGreater(m["qc"]["gpu_qc_overlap_ms"],0)
        self.assertEqual(m["checkpoint"]["produced_parts"],8)
        self.assertEqual(m["checkpoint"]["committed_parts"],8)
        self.assertEqual(m["checkpoint"]["consumed_parts"],8)
        self.assertEqual(m["qc"]["pending_windows"],0)
        self.assertFalse(list(self.root.rglob("*.part")))
        # Resume the same two books/voice/seed. The eight already persisted
        # rows must not re-enter engine or QC; only the two missing rows run.
        stop.clear();engine_calls.clear();checked.clear()
        def resumed(jobs,**kw):
            engine_calls.append((kw["sampling"].seed,[t for t,_ in jobs]))
            return [np.random.default_rng(int.from_bytes(hashlib.sha256(t.encode()).digest()[:8],"little")).uniform(-.1,.1,2400).astype(np.float32) for t,_ in jobs]
        engine.synthesize_batch=resumed
        with patch.object(s,"_engine_for",return_value=engine),patch.object(s,"settings",replace(s.settings,batch_size=4)),patch.object(s.quality,"check_audio",return_value=s.quality.QualityReport(ok=True)),patch.object(s,"_slow_rate",return_value=None):
            result=s.synthesize_groups_streaming(groups,s.VoiceAsset("test","test","preset"),
                auto_markup=False,partial_dirs=[self.root/"book-a",self.root/"book-b"],
                group_keys=[(0,0),(0,0)],checkpoint_factory=factory,retry_failures=retries,
                sampling={"seed":42},on_group=lambda i,r:None,should_stop=stop.is_set)
        self.assertFalse(result["stopped"]);self.assertEqual(sum(len(texts) for _,texts in engine_calls),2)
