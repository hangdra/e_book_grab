"""CPU-only host observation regression; uses fake monotonic time and mock vendor objects."""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


class EngineObservationTest(unittest.TestCase):
    def setUp(self):
        src=str(Path(__file__).resolve().parents[1]/"synthesis"/"src")
        self.enterContext(patch.object(sys,"path",[src,*sys.path]))
        from novel_tts.engines import performance as perf
        from novel_tts.engines import engine_observation as obs
        self.perf,self.obs=perf,obs
        self.clock=[100.0]
        self.enterContext(patch.object(obs,"perf_counter",lambda:self.clock[0]))
        self.enterContext(patch.dict(os.environ,{"NOVEL_TTS_GRAPH_METRICS":"1"}))
        self.enterContext(patch.object(perf,"_overrides",{}))
        perf.reset_pipeline()
        self.addCleanup(perf.finish_pipeline)

    def add(self,value):self.clock[0]+=value

    def test_exclusive_phase_timeline_codec_and_gap(self):
        o=self.obs
        @o.profile
        def call(owner,jobs):
            self.add(.05)
            with o.stage("vendor_call"):
                self.add(.01)
                with o.stage("tokenize_h2d"):
                    self.add(.20)
                    cur=self.perf.snapshot()["pipeline"]["engine_detail"]["current"]
                    self.assertEqual((cur["rows"],cur["phase"]),(len(jobs),"tokenize_h2d"))
                    self.assertAlmostEqual(cur["phase_ms"],200)
                with o.stage("vendor_prepare"):
                    self.add(.15)
                    with o.stage("graph_setup",resume="vendor_extract"):
                        self.add(.05);o.mark("prefill_initial");self.add(.08)
                        o.mark("autoregression");self.add(.5)
                        with o.stage("prefill_ready"):
                            self.add(.02)
                        self.add(.2);o.mark("graph_result");self.add(.03)
                    self.add(.04)
                with o.stage("codec_decode"):
                    self.add(.25)
                    o.codec({1:2,3:1},groups=3,items=5,max_batch=3,frame_budget=320,
                            valid_frames=400,padded_frames=460,model_host_ms=220,cuda_ms=200,
                            d2h_copies=5,d2h_bytes=4096,cuda_samples=3,cuda_expected=3)
                    o.codec({2:1},groups=1,items=2,max_batch=2,frame_budget=320,
                            valid_frames=50,padded_frames=60,model_host_ms=15,cuda_ms=14,
                            d2h_copies=2,d2h_bytes=1024,cuda_samples=1,cuda_expected=1)
            with o.stage("cache_release_after"):o.counter("actual_cuda_cache_releases");self.add(.01)
            return jobs
        self.assertEqual(call(None,[1,2]),[1,2])
        d=o.snapshot();last=d["last"]
        self.assertIsNone(d["current"])
        self.assertEqual(last["status"],"ok")
        self.assertAlmostEqual(sum(x["elapsed_ms"] for x in last["stages"].values()),last["elapsed_ms"])
        self.assertAlmostEqual(last["stages"]["autoregression"]["elapsed_ms"],700.)
        self.assertAlmostEqual(last["stages"]["vendor_extract"]["elapsed_ms"],40.)
        self.assertEqual(last["codec"]["group_sizes"],{"1":2,"3":1,"2":1})
        self.assertEqual(last["codec"]["max_batch"],3)
        self.assertEqual(last["codec"]["frame_budget"],320)
        self.assertEqual(last["codec"]["d2h_copies"],7)
        self.assertEqual(last["counters"]["actual_cuda_cache_releases"],1)
        self.add(0.02);call(None,[1])
        self.assertAlmostEqual(o.snapshot()["last"]["gap_ms"],20.)
        self.assertEqual(o.snapshot()["completed"],2)

    def test_suspended_disabled_error_reset_and_history_bound(self):
        o,p=self.obs,self.perf
        @o.profile
        def call(owner,jobs,fail=False):
            with o.stage("dispatch"):
                self.add(.05)
                if fail:raise ValueError("unchanged error")
            return jobs
        with p.suspend_pipeline():call(None,[1])
        self.assertFalse(o.snapshot()["available"])
        with patch.dict(os.environ,{"NOVEL_TTS_GRAPH_METRICS":"0"}):
            call(None,[1])
        self.assertFalse(o.snapshot()["available"])
        with self.assertRaisesRegex(ValueError,"unchanged error"):call(None,[2],True)
        self.assertEqual(o.snapshot()["last"]["status"],"error")
        for i in range(11):call(None,[i])
        d=o.snapshot();self.assertEqual(d["completed"],12);self.assertEqual(len(d["recent"]),8)
        self.assertIsNone(d["current"])
        p.reset_pipeline()
        self.assertFalse(o.snapshot()["available"])
        p.finish_pipeline()
        call(None,[1]);self.assertFalse(o.snapshot()["available"])

    def test_live_intervals_codec_events_exact_once_and_snapshot_isolation(self):
        o=self.obs
        @o.profile
        def long(owner,jobs):
            self.add(.01);o.mark("autoregression")
            for i in range(10):
                self.add(.02)
                with o.stage("codec_decode"):
                    self.add(.005)
                    o.codec({2:1},groups=1,items=2,max_batch=2,frame_budget=320,
                        valid_frames=60,padded_frames=64,d2h_bytes=512,d2h_copies=2,
                        model_host_ms=4,tokenizer_wall_ms=5,cuda_ms=3,cuda_samples=1,cuda_expected=1)
                d=o.snapshot()
                self.assertEqual(d["completed"],0);self.assertIsNone(d["last"]);self.assertEqual(d["recent"],[])
                self.assertEqual(d["current"]["state"],"running")
                self.assertEqual(d["current"]["stages"]["autoregression"]["calls"],i+1)
                self.assertAlmostEqual(d["totals"]["autoregression"]["elapsed_ms"],20*(i+1))
                self.assertEqual(d["codec_completed"],i+1)
                self.assertEqual(d["codec_last"]["call_id"],d["current"]["id"])
                self.assertEqual(d["codec_last"]["id"],i+1)
                self.assertEqual(d["codec_last"]["codec"]["items"],2)
                self.assertEqual(d["codec_totals"]["items"],2*(i+1))
                self.assertEqual(d["codec_totals"]["max_batch"],2)
                self.assertEqual(d["codec_totals"]["frame_budget"],320)
                self.assertEqual(d["codec_recent"][0]["id"],max(1,i+1-7))
                self.assertLessEqual(len(d["codec_recent"]),8)
                # Consumer cannot mutate live or cumulative state.
                d["current"]["stages"]["autoregression"]["calls"]=999
                d["codec_last"]["codec"]["group_sizes"]["2"]=999
                d["totals"]["autoregression"]["calls"]=1000
                self.assertEqual(o.snapshot()["current"]["stages"]["autoregression"]["calls"],i+1)
                self.assertEqual(o.snapshot()["codec_last"]["codec"]["group_sizes"]["2"],1)
            self.add(.030)
            current=o.snapshot()
            self.assertEqual(current["totals"]["autoregression"]["calls"],10)
            self.assertAlmostEqual(current["current"]["phase_ms"],30)
            return jobs
        self.assertEqual(long(None,[0]*100),[0]*100)
        last=o.snapshot()
        self.assertEqual(last["completed"],1);self.assertIsNone(last["current"])
        self.assertEqual(last["codec_completed"],10);self.assertEqual(last["codec_totals"],last["last"]["codec"])
        self.assertEqual(last["totals"],last["last"]["stages"])
        self.assertAlmostEqual(last["totals"]["autoregression"]["elapsed_ms"],230)
        # Another engine call contributes its completed intervals while open,
        # then exactly once after returning. New event IDs keep increasing.
        @o.profile
        def second(owner,jobs):
            o.mark("autoregression");self.add(.05);o.mark("codec_decode")
            o.codec({1:1},groups=1,items=1,max_batch=1,frame_budget=200)
            d=o.snapshot()
            self.assertEqual(d["completed"],1)
            self.assertEqual(d["codec_completed"],11)
            self.assertEqual(d["totals"]["autoregression"]["calls"],12)
            self.assertAlmostEqual(d["totals"]["autoregression"]["elapsed_ms"],280)
            self.assertEqual(d["codec_totals"]["max_batch"],2)
            self.assertEqual(d["codec_totals"]["frame_budget"],320)
        second(None,[0])
        self.assertEqual(o.snapshot()["completed"],2)
        self.assertAlmostEqual(o.snapshot()["totals"]["autoregression"]["elapsed_ms"],280)

    def test_freeze_unreturned_never_manufactures_return_or_growing_phase(self):
        o=self.obs
        @o.profile
        def call(owner,jobs):
            self.add(.01);o.mark("autoregression");self.add(.02)
            with o.stage("codec_decode"):
                self.add(.03);o.codec({1:1},groups=1,items=1)
            self.add(.1);o.finish()
            d=o.snapshot()
            self.assertIsNone(d["current"]);self.assertEqual(d["completed"],0);self.assertEqual(d["recent"],[])
            self.assertEqual(d["unreturned"]["state"],"observation_frozen")
            self.assertAlmostEqual(d["unreturned"]["phase_ms"],100)
            self.assertAlmostEqual(d["totals"]["autoregression"]["elapsed_ms"],20)
            self.assertEqual(d["codec_completed"],1)
            self.add(.5);o.mark("late");o.codec({10:1},groups=1,items=10)
            self.assertEqual(o.snapshot(),d)
        call(None,[1])
        self.assertEqual(o.snapshot()["completed"],0);self.assertEqual(o.snapshot()["codec_completed"],1)
        self.perf.reset_pipeline()
        d=o.snapshot()
        self.assertFalse(d["available"]);self.assertIsNone(d["unreturned"]);self.assertEqual(d["codec_completed"],0)

    def test_vendor_wrapper_preserves_inputs_and_restores_descriptors(self):
        from novel_tts.engines.qwen3tts import _observe_vendor_calls
        o=self.obs
        class Inner:
            def generate(self,*,input_ids):return list(input_ids)
        class Vendor:
            def __init__(self):self.model=Inner()
            def _tokenize_texts(self,text):return tuple(text)
        v=Vendor()
        @o.profile
        def call(owner,jobs,fail=False):
            with _observe_vendor_calls(v):
                ids=v._tokenize_texts(jobs)
                self.add(.01)
                result=v.model.generate(input_ids=ids)
                if fail:raise ValueError("preserved exception")
                return result
        self.assertEqual(call(None,["x","y"]),["x","y"])
        self.assertNotIn("_tokenize_texts",vars(v))
        self.assertNotIn("generate",vars(v.model))
        old=lambda *,input_ids:list(input_ids)+["local"]
        v.model.generate=old
        self.assertEqual(call(None,["a"]),["a","local"])
        with self.assertRaisesRegex(ValueError,"preserved exception"):
            call(None,["x"],True)
        self.assertIs(v.model.generate,old)
        self.assertNotIn("_tokenize_texts",vars(v))


if __name__=="__main__":unittest.main()
