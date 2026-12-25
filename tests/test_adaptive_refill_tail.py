"""Adaptive final refill: CPU scheduling and mocked inference, isolated TEMP only."""
import hashlib
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import patch
import numpy as np


class AdaptiveTailTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys,"path",[str(Path(__file__).resolve().parents[1]/"synthesis/src"),*sys.path]))
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, NOVEL_TTS_DATA_DIR=str(self.root/"data"),
            NOVEL_TTS_CACHE_DIR=str(self.root/"cache"), NOVEL_TTS_TMP=str(self.root),
            NOVEL_TTS_REFILL_QUEUE_BATCHES="4", NOVEL_TTS_REFILL_TAIL_MERGE="1",
            NOVEL_TTS_INCREMENTAL_PENALTY="1",NOVEL_TTS_CONTINUOUS="1",
            NOVEL_TTS_ASYNC_QC="1",NOVEL_TTS_SHARED_POOL="1",NOVEL_TTS_SENTENCE_VARIANTS="1",
            NOVEL_TTS_READER_USE_CACHE="0",NOVEL_TTS_GRAPH_METRICS="0"))
        from novel_tts.engines import refill_windows, performance
        from novel_tts.services import quality_pipeline
        self.w,self.p,self.qp=refill_windows,performance,quality_pipeline
        self.enterContext(patch.object(performance,"_overrides",{}))
        self.enterContext(patch.object(quality_pipeline,"_available_ram",return_value=12*1024**3))
        self.p.reset_pipeline()
        self.addCleanup(self.p.finish_pipeline)

    def test_exact_small_final_tail_and_scope_reset(self):
        w=self.w
        for n in (0,31,32,127,128,160,161,256,257,264,576):
            self.assertIsNone(w.candidate(n,32,4),n)
        for n in range(129,160):
            self.assertEqual(w.candidate(n,32,4),w.TailPlan(n,32,128))
        self.assertIsNone(w.candidate(161,32,5)) # never >160
        voice=N(voice_id="a",content_hash="h",design={"speaker":"Vivian"})
        self.assertTrue(w.compatible_voices([voice,voice]))
        self.assertFalse(w.compatible_voices([voice,N(voice_id="a",content_hash="h",design={"speaker":"Vivian","instruct":"sad"})]))
        with patch.dict(os.environ,NOVEL_TTS_REFILL_TAIL_MERGE="0"):
            self.assertIsNone(w.candidate(136,32,4))
        plan=w.candidate(136,32,4)
        self.assertIsNone(w.current())
        try:
            with w.approve(plan):
                self.assertTrue(w.matches(136,32,128))
                self.assertFalse(w.matches(128,32,128))
                raise RuntimeError("test")
        except RuntimeError: pass
        self.assertIsNone(w.current())
        with patch.object(self.qp,"_available_ram",return_value=None):
            self.assertFalse(self.qp.adaptive_tail_ram_ok(1024))
        with patch.object(self.qp,"_available_ram",return_value=2000*1024**2):
            self.assertFalse(self.qp.adaptive_tail_ram_ok(1050*1024**2))

    def test_engine_only_once_when_approved_and_admission_refusal(self):
        from novel_tts.engines import qwen3tts as q, qwen3tts_graph as g
        w=self.w;runner=N(_disabled=False,backend="manual",refill_width=None)
        model=N(model=N(talker=N(_novel_tts_graph=runner,_novel_tts_fast_generate=True)))
        rows=[]
        def call(ids):
            rows.append((runner.refill_width,list(ids)))
            return [[i] for i in ids],24000
        with patch.object(q,"_graph_batch_target",return_value=32),patch.object(q,"_ensure_vram_headroom"):
            # External/direct oversized call keeps the old hard configured limit.
            out,_=q._run_chunked_batches(model,136,lambda i:512,call,refill=True)
            self.assertEqual([len(x[1]) for x in rows],[128,32])
            self.assertEqual(out,[[i] for i in range(136)])
            rows.clear()
            with w.approve(w.candidate(136,32,4)):
                out,_=q._run_chunked_batches(model,136,lambda i:512,call,refill=True)
            self.assertEqual(rows,[(32,list(reversed(range(136))))])
            self.assertEqual(out,[[i] for i in range(136)])
            self.assertIsNone(runner.refill_width)
            def reject(ids):
                rows.append((runner.refill_width,list(ids)))
                raise g.GraphAdmissionExceeded("pre-generation budget")
            rows.clear()
            with self.assertRaises(w.AdaptiveTailBudgetExceeded):
                with w.approve(w.candidate(136,32,4)):
                    q._run_chunked_batches(model,136,lambda i:512,reject,refill=True)
            self.assertEqual(len(rows),1) # no hidden ordinary retry or publication
            self.assertIsNone(w.current());self.assertIsNone(runner.refill_width)

    def _formal(self,reject=False,stop_after_reject=False,ram_ok=True):
        from novel_tts.services import synth as s,pool_corpus,failure_store
        w=self.w
        texts=[f"第{chr(0x4E00+i)}个不同测试句子。" for i in range(136)]
        generated=[];attempted=[];published=[];stopped=[False]
        def generate(jobs,**kw):
            ts=[t for t,_ in jobs];attempted.append((len(ts),kw["sampling"].seed,w.current()))
            if reject and len(ts)==136:
                self.assertTrue(w.matches(136,32,128))
                stopped[0]=stop_after_reject
                raise w.AdaptiveTailBudgetExceeded("test pre-generation refusal")
            generated.extend(ts)
            return [np.random.default_rng(int.from_bytes(hashlib.sha256(t.encode()).digest()[:8],"little")).uniform(-.1,.1,480).astype(np.float32) for t in ts]
        engine=N(name="qwen3tts",synthesize_batch=generate)
        retries=failure_store.RetryFailures(self.root/"retry.sqlite3")
        def factory(scope,ch,chunk,group_hash,config,rate):
            return pool_corpus.pending_chunk(scope,ch,chunk,group_hash,config,rate,"wav",0)
        voice=s.VoiceAsset("test","test","preset",design={"speaker":"Vivian"},content_hash="v1")
        with patch.object(s,"_engine_for",return_value=engine),patch.object(s,"settings",replace(s.settings,batch_size=32)),patch.object(s.quality,"check_audio",return_value=s.quality.QualityReport(ok=True)),patch.object(s,"_slow_rate",return_value=None),patch.object(self.qp,"adaptive_tail_ram_ok",return_value=ram_ok):
            result=s.synthesize_groups_streaming([texts],voice,auto_markup=False,
                partial_dirs=[self.root/"book"],group_keys=[(0,0)],checkpoint_factory=factory,
                retry_failures=retries,sampling={"seed":42},on_group=lambda i,r:published.append(i),
                should_stop=lambda:stopped[0])
        self.assertIsNone(w.current())
        self.assertFalse(list(self.root.rglob("*.part")))
        if stop_after_reject:
            self.assertTrue(result["stopped"]);self.assertEqual(generated,[]);self.assertEqual(published,[])
            self.assertEqual([x[0] for x in attempted],[136])
        else:
            self.assertFalse(result["stopped"])
            self.assertEqual(sorted(generated),sorted(texts))
            self.assertEqual(published,[0])
            self.assertEqual({x[1] for x in attempted},{42})
            self.assertEqual(self.p.snapshot()["pipeline"]["checkpoint"]["committed_parts"],136)
            expected=[136,128,8] if reject else [136] if ram_ok else [128,8]
            self.assertEqual([x[0] for x in attempted],expected,attempted)
            self.assertTrue(all(x[2] is None for x in attempted if x[0]!=136))
        return result

    def test_formal_actual_136_one_window(self):self._formal()
    def test_formal_decline_restores_exact_original_128_plus_8(self):self._formal(reject=True)
    def test_formal_decline_respects_stop_before_old_window(self):self._formal(reject=True,stop_after_reject=True)
    def test_formal_ram_guard_leaves_old_windows(self):self._formal(ram_ok=False)


if __name__=="__main__":unittest.main()
