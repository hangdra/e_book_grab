import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        src = str(Path(__file__).resolve().parents[1] / "synthesis/src")
        self.enterContext(patch.object(sys, "path", [src, *sys.path]))
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, NOVEL_TTS_DATA_DIR=tmp))

    def metrics(self):
        path = Path(__file__).resolve().parents[1] / "synthesis/src/novel_tts/engines/performance.py"
        spec = importlib.util.spec_from_file_location("novel_tts.engines._metrics_isolated", path)
        metrics = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(metrics)
        return metrics

    def test_switches(self):
        m = self.metrics()
        flags = m.snapshot()["flags"]
        m.count(parts=30, retried=2, abnormal=1)
        for key in flags:
            m.record(1, 1, 2)
            flags[key] = not flags[key]
            m.configure(key, flags[key])
            m.record(1, 1, 2, started=0)
            self.assertEqual(m.snapshot()["flags"], flags)
            self.assertEqual(m.snapshot()["batches"], 0)
            self.assertEqual(m.snapshot()["counts"]["retried"], 2)
        with self.assertRaises(ValueError):
            m.configure("unknown", True)
        with self.assertRaises(ValueError):
            m.configure("graph_metrics", "false")

    def test_stages_and_gpu(self):
        m = self.metrics()
        m.record(2, 10, 20, dict(frames=8, batch=2, useful=12, replayed=True, full_sub=True,
                                  sample=1, sub=4, assembly=1, talk=2, loop_sec=8, decode_sec=1))
        data = m.snapshot()
        self.assertEqual(data["graph_hits"], 1)
        self.assertEqual(data["full_sub_batches"], 1)
        self.assertAlmostEqual(sum(data["stages"].values()), 1)
        self.assertEqual(data["stages"]["decode"], 0.1)
        self.assertEqual(data["stages"]["other"], 0.1)
        m.record(4, 1, 2, dict(frames=4, batch=2, useful=8, replayed=True,
                              sample=1, sub=2, assembly=1, talk=2,
                              eos_checks=2, refill_checks=2, eos_sync_ms=2.5,
                              eos_interval_checks={2: 2}, refill_eos_interval=2,
                              refill_wait_frames=2, refill_wait_max_frames=1, refilled=2))
        data = m.snapshot()
        self.assertEqual(data["eos_checks"], 2)
        self.assertEqual(data["refill_checks"], 2)
        self.assertEqual(data["eos_interval_checks"], {"2": 2})
        self.assertEqual(data["refill_wait_frames"], 2)
        self.assertEqual(data["eos_sync_ms"], 2.5)
        class InlineThread:
            def __init__(self, target, args=(), daemon=True): self.target, self.args = target, args
            def start(self): self.target(*self.args)
        with patch.object(m, "Thread", InlineThread), patch.dict(os.environ, CUDA_VISIBLE_DEVICES="0"), patch.object(m.subprocess, "run") as run:
            run.return_value.stdout = "GPU, 80, 512, 1024, [N/A], 66"
            self.assertEqual(m.gpu_sample()["util"], 80)
            self.assertIsNone(m.gpu_sample()["watts"])
            run.side_effect = FileNotFoundError
            self.assertIsNone(m._gpu_sample(-1))

    def test_sampled_absolute_decode_and_pipeline_aggregation(self):
        m = self.metrics()
        m.reset_pipeline()
        m.record_pipeline("producer_blocked", 15, items=2, queue_depth=3, queue_capacity=4)
        m.record_pipeline("writer_busy", 25, bytes=100, queue_depth=4, queue_capacity=4)
        for _ in range(140):
            m.record_pipeline("scan", 1, items=1)
        common = dict(frames=10,batch=2,useful=15,sample=10,sub=20,assembly=0,talk=30)
        m.record(2, 2, 10, dict(common,event_samples=2,kv_tier_frames={256:10},
            kv_tier_talker_ms={256:6},kv_tier_talker_samples={256:2},kv_context_tokens=300,
            kv_capacity_tokens=1000,decode_sec=1,codec_audio_sec=5,codec_real_audio_sec=4,
            codec_cuda_ms=500,codec_cuda_event_expected=2,codec_cuda_event_samples=2,
            initial_prefill_gpu_ms=3,codec_d2h_bytes=100,codec_d2h_copies=2))
        m.record(2, 3, 10, dict(common,decode_sec=2,codec_valid_frames=25))
        m.record(1, 1, 0)  # RTF sample excluded
        data = m.snapshot()
        self.assertAlmostEqual(data["rtf_p50"],.25)
        self.assertAlmostEqual(data["rtf_p95"],.295)
        self.assertEqual(data["rtf_samples"],2)
        self.assertEqual(data["absolute_stage_ms"]["talk"],15)
        self.assertEqual(data["absolute_stage_coverage"]["ratio"],.1)
        self.assertEqual(data["kv_tier_talker_ms_per_frame"]["256"],
                         dict(ms_per_frame=3,samples=2,coverage=.2))
        self.assertEqual(data["kv_capacity_efficiency"]["ratio"],.3)
        self.assertAlmostEqual(data["decode_rtf"],3/7)
        self.assertEqual(data["decode_rtf_source"],"mixed_exact_and_estimated_12.5hz")
        self.assertIsNone(data["decoder_gpu_rtf"])
        self.assertEqual(data["codec_d2h_bytes"],100)
        pipe = data["pipeline"]
        self.assertEqual(pipe["window_events"],128)
        self.assertEqual(pipe["queue_peak"],4)
        self.assertEqual(pipe["stages"]["scan"]["calls"],140)
        self.assertEqual(pipe["window_stages"]["scan"]["calls"],128)
        self.assertEqual(pipe["writer_busy_ms"],25)
        self.assertEqual(pipe["producer_blocked_ms"],15)
        m.finish_pipeline()
        frozen = m.snapshot()["pipeline"]
        self.assertFalse(frozen["active"])
        m.record_pipeline("scan",1000)
        self.assertEqual(m.snapshot()["pipeline"], frozen)
        m.reset_pipeline()
        self.assertTrue(m.snapshot()["pipeline"]["active"])
        self.assertEqual(m.snapshot()["pipeline"]["stages"],{})

    def test_active_pipeline_phases(self):
        m = self.metrics()
        with patch.object(m.time, "perf_counter", side_effect=[10,11,12,13,13,14,14,15,15]):
            m.reset_pipeline()
            m.set_pipeline_phase("producer","history_lookup",queue_depth=1)
            m.set_pipeline_phase("writer","save_chunk",queue_depth=2)
            m.set_pipeline_phase("producer","history_lookup",queue_depth=3)
            active = m.snapshot()["pipeline"]
            self.assertTrue(active["active"])
            self.assertEqual(active["phases"]["producer"]["phase"],"history_lookup")
            self.assertGreater(active["phases"]["producer"]["elapsed_ms"], active["phases"]["writer"]["elapsed_ms"])
            self.assertEqual(active["current_queue_depth"],3)
            m.finish_pipeline()
            frozen = m.snapshot()["pipeline"]
            m.set_pipeline_phase("producer","drain",queue_depth=0)
            self.assertEqual(m.snapshot()["pipeline"],frozen)
            self.assertFalse(frozen["active"])

    def test_refill_mixed_queue_counters_and_missing_coverage(self):
        m = self.metrics()
        base = dict(frames=2,batch=4,useful=7,sample=1,sub=1,assembly=1,talk=1)
        m.record(4,1,2,base)
        data = m.snapshot()
        for field in ("refill_logical_count","refill_tail_slot_frames",
                      "refill_prompt_min_tokens","refill_prompt_max_tokens"):
            self.assertIsNone(data[field])
        m.count(refill_requested=22,refill_admitted=18,refill_fallbacks=1,
                generation_cap_hits=2,official_generation_cap_hits=1)
        m.record(10,1,2,dict(base,refill_logical_count=10,refill_tail_slot_frames=5,
                             refill_prompt_min_tokens=12,refill_prompt_max_tokens=150))
        m.record(8,1,2,dict(base,refill_logical_count=8,refill_tail_slot_frames=0,
                            refill_prompt_min_tokens=22,refill_prompt_max_tokens=240))
        data = m.snapshot()
        self.assertEqual(data["refill_logical_count"],18)
        self.assertEqual(data["refill_tail_slot_frames"],5)
        self.assertEqual(data["refill_prompt_min_tokens"],12)
        self.assertEqual(data["refill_prompt_max_tokens"],240)
        self.assertEqual(data["counts"]["refill_requested"],22)
        self.assertEqual(data["counts"]["refill_admitted"],18)
        self.assertEqual(data["counts"]["refill_fallbacks"],1)
        self.assertEqual(data["counts"]["generation_cap_hits"],2)
        self.assertEqual(data["counts"]["official_generation_cap_hits"],1)

    def test_window(self):
        metrics = self.metrics()
        self.assertEqual(metrics.snapshot()["batches"], 0)
        for _ in range(32):
            metrics.record(1, 1, 2)
        metrics.record(2, 2, 8, dict(frames=10, batch=4, useful=15,
                                      sample=1, sub=6, assembly=1, talk=2))
        data = metrics.snapshot()
        self.assertEqual(data["batches"], 32)
        self.assertEqual(data["mean_rtf"], 33 / 70)
        self.assertEqual(data["efficiency"], 15 / 40)
        self.assertEqual(data["effective_batch"], 1.5)
        self.assertEqual(data["stages"]["sub"], 0.6)

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "optional synthesis environment")
    def test_sort(self):
        from novel_tts.services.synth import _batch_order
        texts = ["今天好", "“好”", "world", "明天好"]
        with patch.dict(os.environ, NOVEL_TTS_DURATION_SORT="1"):
            self.assertEqual(_batch_order(texts), [1, 2, 0, 3])
        with patch.dict(os.environ, NOVEL_TTS_DURATION_SORT="0"):
            self.assertEqual(_batch_order(texts), [0, 1, 3, 2])

    @unittest.skipUnless(importlib.util.find_spec("qwen_tts"),
                         "optional Qwen environment")
    def test_penalty(self):
        import torch
        from novel_tts.engines.qwen3tts_graph import _apply_repetition_penalty as penalty
        device = "cuda" if torch.cuda.is_available() else "cpu"
        logits = torch.randn(4, 2048, device=device)
        history = torch.randint(0, 32, (4, 100), device=device)
        seen = torch.zeros_like(logits, dtype=torch.bool)
        for n in range(100):
            seen.scatter_(1, history[:, n:n+1], True)
            self.assertTrue(torch.equal(penalty(logits, seen, 1.05),
                                        penalty(logits, history[:, :n+1], 1.05)))

    def test_graph_tiers_host_selection_and_refill(self):
        from novel_tts.engines.graph_tiers import LanePositions, planned_prefixes, select_capacity
        tiers = (256,512,768,1024)
        self.assertEqual([select_capacity(p,tiers,1024) for p in (0,255,256,511,512,767,768,1023)],
                         [256,256,512,512,768,768,1024,1024])
        self.assertEqual(select_capacity(300,(256,768),1024),768)
        self.assertEqual(select_capacity(900,(256,768),1024),1024)
        with self.assertRaises(ValueError):
            select_capacity(1024,tiers,1024)
        self.assertEqual(planned_prefixes(1024,64,900),(256,512,768))
        self.assertEqual(planned_prefixes(2048,64,100),(256,))
        self.assertEqual(planned_prefixes(2048,300,800),(512,768,1024))
        lanes=LanePositions(2,64,1024)
        # Lane 1 is already refilled; lane 0 reaches local position 480.
        lanes.checkpoint([False,True],[1],400)
        self.assertEqual(lanes.max_position(416),480)
        self.assertEqual(select_capacity(lanes.max_position(416),tiers,1024),512)
        # Lane 0 finishes and is refilled. Both physical write positions <256
        # even though the global frame counter is already above 256.
        lanes.checkpoint([True,False],[0],416)
        self.assertEqual(lanes.max_position(416),80)
        self.assertEqual(select_capacity(lanes.max_position(416),tiers,1024),256)
        lanes.checkpoint([True,True],[],440)
        self.assertEqual(lanes.max_position(440),0)

    def test_actual_graph_tier_metrics(self):
        m=self.metrics()
        m.record(2,1,2,dict(frames=8,batch=2,useful=12,replayed=True,
                           prefix_frames=6,kv_tier_frames={256:4,512:2,1024:2},
                           kv_tier_switches=3,kv_tier_downgrades=1,
                           sample=1,sub=1,assembly=1,talk=1))
        data=m.snapshot()
        self.assertEqual(data["kv_tier_frames"],{"256":4,"512":2,"1024":2})
        self.assertEqual(data["prefix_share"],0.75)
        self.assertEqual(data["kv_tier_downgrades"],1)

    @unittest.skipUnless(importlib.util.find_spec("qwen_tts"), "optional Qwen environment")
    def test_lane_replay_drops_to_shorter_graph(self):
        import torch
        from unittest.mock import Mock
        from novel_tts.engines.qwen3tts_graph import _TalkerGraph, _TalkerCache, StaticCache
        graph=_TalkerGraph.__new__(_TalkerGraph)
        graph.max_len=1024
        graph.lane_graphs={size:Mock() for size in (256,512,768,1024)}
        graph.emb=torch.zeros(2,1,8)
        graph.out_hidden=graph.out_logits=graph.emb.clone()
        graph.positions=torch.zeros(2,dtype=torch.long)
        graph.pos=torch.zeros(3,2,1,dtype=torch.long)
        graph.rope_deltas=torch.zeros(2,1,dtype=torch.long)
        graph.mask=torch.zeros(2,1,1,1024,dtype=torch.bool)
        active=torch.tensor([True,True])
        graph.lane_step(graph.emb,480,torch.tensor([0,400]),True,active=active,max_position=480)
        self.assertEqual(graph.last_replay_capacity,512)
        graph.lane_graphs[512].replay.assert_called_once()
        # Refill clears only the replaced row; old tail remains in physical KV
        # but no longer in that row's mask.
        graph.mask[0].zero_()
        graph.mask[:,0,0,:64]=True
        graph.lane_step(graph.emb,480,torch.tensor([416,400]),True,active=active,max_position=80)
        self.assertEqual(graph.positions.tolist(),[64,80])
        self.assertEqual(graph.last_replay_capacity,256)
        graph.lane_graphs[256].replay.assert_called_once()
        # Expired lanes cannot write beyond the chosen tier even if global t grows.
        graph.lane_step(graph.emb,1200,torch.tensor([0,1140]),True,
                        active=torch.tensor([False,True]),max_position=60)
        self.assertEqual(graph.positions.tolist(),[0,60])
        self.assertEqual(graph.last_replay_capacity,256)
        cache=_TalkerCache.__new__(_TalkerCache)
        kv=torch.zeros(2,1,1024,4)
        with patch.object(StaticCache,"update",return_value=(kv,kv)):
            for size in (256,512,768,1024):
                cache.prefix=size
                key,value=cache.update()
                self.assertEqual(key.shape[-2],size)
                self.assertEqual(key.data_ptr(),kv.data_ptr())
                self.assertEqual(value.data_ptr(),kv.data_ptr())

    @unittest.skipUnless(importlib.util.find_spec("qwen_tts"), "optional Qwen environment")
    def test_short_cache_boundary(self):
        import torch
        from unittest.mock import Mock
        from novel_tts.engines.qwen3tts_graph import _TalkerGraph, _TalkerCache, _PREFIX, StaticCache

        cache = _TalkerCache.__new__(_TalkerCache)
        kv = torch.randn(2, 4, _PREFIX * 2, 8)
        with patch.object(StaticCache, "update", return_value=(kv, kv)):
            cache.prefix = _PREFIX
            key, value = cache.update()
            self.assertEqual(key.shape[-2], _PREFIX)
            self.assertEqual(value.data_ptr(), kv.data_ptr())
            cache.prefix = None
            self.assertIs(cache.update()[0], kv)

        graph = _TalkerGraph.__new__(_TalkerGraph)
        graph.short_graph, graph.graph = Mock(), Mock()
        graph.emb = graph.out_hidden = graph.out_logits = torch.zeros(2, 1, 8)
        graph.rope_deltas = None
        graph.cpos = torch.zeros(1, dtype=torch.long)
        graph.mask = torch.zeros(2, 1, 1, _PREFIX * 2, dtype=torch.bool)
        graph.step(graph.emb, _PREFIX - 1, True)
        graph.step(graph.emb, _PREFIX, True)
        graph.step(graph.emb, 8, False)
        graph.short_graph.replay.assert_called_once()
        self.assertEqual(graph.graph.replay.call_count, 2)
        self.assertTrue(graph.mask[..., _PREFIX-1:_PREFIX+1].all())

    @unittest.skipUnless(importlib.util.find_spec("qwen_tts"), "optional Qwen environment")
    def test_sub_frame_rng_and_history(self):
        import torch
        if not torch.cuda.is_available():
            self.skipTest("CUDA required")
        from types import SimpleNamespace
        from novel_tts.engines.qwen3tts_graph import _SubtalkerGraph

        sub = _SubtalkerGraph.__new__(_SubtalkerGraph)
        sub.device = torch.device("cuda", torch.cuda.current_device())
        sub.batch = 4
        template = torch.zeros(4, 1, 32, device=sub.device)
        sub.emb = template.clone()
        sub.cpos = torch.zeros(1, device=sub.device, dtype=torch.long)
        sub.mask = torch.zeros(4, 1, 1, 32, device=sub.device, dtype=torch.bool)
        sub.prefill = lambda x: x
        sub.out_hidden = template.clone()
        sub._run = lambda: sub.out_hidden.copy_(sub.emb)
        sub.predictor = SimpleNamespace(
            get_input_embeddings=lambda: [lambda t: template] * 15,
            lm_head=[lambda h: h] * 15,
        )
        with torch.no_grad(), torch.random.fork_rng(devices=[sub.device]):
            key = (16, True, 0, 1., 1.)
            before = torch.cuda.get_rng_state()
            sub.capture_frame(template, key)
            self.assertTrue(torch.equal(before, torch.cuda.get_rng_state()))
            code = torch.zeros(4, 1, device=sub.device, dtype=torch.long)
            first, _ = sub.replay_frame(template, template, code)
            saved = first.clone()
            second, _ = sub.replay_frame(template, template, code + 1)
            self.assertTrue(torch.equal(first, saved))
            self.assertFalse(torch.equal(first[:, 1:], second[:, 1:]))
            torch.cuda.set_rng_state(before)
            repeated, _ = sub.replay_frame(template, template, code)
            self.assertTrue(torch.equal(first, repeated))

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "optional synthesis environment")
    def test_codec_plan_and_order(self):
        from types import SimpleNamespace as N
        from novel_tts.engines import qwen3tts as q
        items = [dict(audio_codes=N(shape=(n, 16)), index=i)
                 for i, n in enumerate([8, 2, 8, 2, 8, 2, 8, 2])]
        self.assertEqual(q._codec_keep(items, 3, 16), 4)
        self.assertEqual(q._codec_keep(items, 4, 16), 4)
        self.assertEqual(q._codec_keep(items, 8, 16), 8)
        self.assertEqual(q._codec_plan(items, 16, False), [[0, 1], [2, 3], [4, 5], [6, 7]])
        self.assertEqual(q._codec_plan(items, 16, True), [[0, 2], [4, 6], [1, 3, 5, 7]])
        tokenizer = N(model=N(get_model_type=lambda: "qwen3_tts_tokenizer_12hz"),
                      decode=lambda rows: ([r["index"] for r in rows], 24000))
        with patch.dict(os.environ, NOVEL_TTS_CODEC_MAX_FRAMES="16", NOVEL_TTS_CODEC_SORT="1"):
            q._install_codec_limit(N(model=N(speech_tokenizer=tokenizer)))
            self.assertEqual(tokenizer.decode(items), (list(range(8)), 24000))

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "optional synthesis environment")
    def test_trim_independent_of_monitor(self):
        from types import SimpleNamespace as N
        from novel_tts.engines import qwen3tts as q
        runner = N(_disabled=False)
        talker = N(_novel_tts_graph=runner, _novel_tts_fast_generate=True)
        seen = []

        def decode(items):
            seen.append((runner.real_count, len(items)))
            return [[i] for i in range(len(items))], 24000

        tok = N(decode=decode, _novel_tts_codec_limit=True, _novel_tts_codec_budget=16)
        model = N(model=N(talker=talker, speech_tokenizer=tok))
        with patch.object(q, "_graph_batch_target", return_value=8), \
                patch.object(q, "_ensure_vram_headroom"), \
                patch.dict(os.environ, NOVEL_TTS_GRAPH_METRICS="0"):
            for trim, eos in [("0", "0"), ("1", "0"), ("1", "1")]:
                with patch.dict(os.environ, NOVEL_TTS_CODEC_TRIM=trim, NOVEL_TTS_REAL_EOS=eos):
                    wavs, _ = q._run_chunked_batches(
                        model, 3, lambda i: 50,
                        lambda ids: tok.decode([dict(audio_codes=N(shape=(8, 16))) for i in ids]))
                    self.assertEqual(wavs, [[0], [1], [2]])
                    self.assertIsNone(runner.real_count)
                    self.assertIs(tok.decode, decode)
        self.assertEqual(seen, [(None, 8), (None, 4), (3, 4)])

    def test_batch_selection_and_rejections(self):
        from novel_tts.batch_tuning import recommend
        rows = [dict(size=size, ok=True, seconds=elapsed, headroom_mib=2048)
                for size, elapsed in [(16, 11), (32, 10.2), (48, 10)]]
        self.assertEqual(recommend(rows), 32)
        rows[1]["ok"] = False
        self.assertEqual(recommend(rows), 48)
        rows[2]["headroom_mib"] = 512
        self.assertEqual(recommend(rows), 16)
        self.assertIsNone(recommend(rows[1:]))

    def test_batch_profile_and_manual_override(self):
        import json
        import time
        from novel_tts import config, batch_tuning
        root = Path(os.environ["NOVEL_TTS_DATA_DIR"])
        folder = root / "qwen-batch-test"
        folder.mkdir()
        report = dict(measured_at=time.time(), rows=[
            dict(size=48, gpu="Test GPU", total_mib=16384, peak_mib=8000,
                 headroom_mib=4096, seconds=20, ok=True, bad=0, clips=192,
                 rtf=0.03, rounds=[dict(efficiency=.7), dict(efficiency=.6)])])
        (folder / "report.json").write_text(json.dumps(report), "utf8")
        batch_tuning.latest.cache_clear()
        self.addCleanup(batch_tuning.latest.cache_clear)
        with patch.dict(os.environ, NOVEL_TTS_BATCH_SIZE="auto", NOVEL_TTS_TUNING_DIR=str(root),
                        NOVEL_TTS_GRAPH_MAX_FRAMES="40000"), patch.object(config.subprocess, "run") as query:
            query.return_value.stdout = "Test GPU, 16384"
            self.assertEqual(config._default_batch_size(), 48)
            query.return_value.stdout = "Different GPU, 16384"
            self.assertEqual(config._default_batch_size(), 32)
            os.environ["NOVEL_TTS_BATCH_SIZE"] = "40"
            self.assertEqual(config._default_batch_size(), 40)
            report["measured_at"] = 0
            self.assertIsNone(batch_tuning.validate(report, "Test GPU", 16384))

    @unittest.skipUnless(importlib.util.find_spec("qwen_tts"), "optional Qwen environment")
    def test_refill_multiple_packs_and_first_local_frame(self):
        import torch
        from types import SimpleNamespace as N
        from novel_tts.engines.qwen3tts_graph import _Refill
        layer = N(keys=torch.zeros(2,1,10,1), values=torch.zeros(2,1,10,1))
        ready_calls = []
        def ready(e,m,scratch):
            ready_calls.append((e.clone(),scratch))
            scratch = scratch or N(layers=[N(keys=torch.zeros(2,1,2,1),values=torch.zeros(2,1,2,1))])
            scratch.layers[0].keys[:,0,:,0].copy_(e[:,:,0])
            scratch.layers[0].values.copy_(scratch.layers[0].keys)
            return scratch,e[:,-1:],torch.zeros(2,1,dtype=torch.long)
        tg=N(batch=2,cache=N(layers=[layer]),mask=torch.ones(2,1,1,10,dtype=torch.bool),
             rope_deltas=torch.zeros(2,1,dtype=torch.long),prefill_ready=ready,
             talker=N(codec_head=lambda h:h+1))
        embeds=torch.arange(1,9,dtype=torch.float32).reshape(4,2,1)
        trailing=torch.arange(10,14,dtype=torch.float32).reshape(4,1,1)
        refill=_Refill(tg,embeds,torch.ones(4,2,dtype=torch.bool),8,trailing=trailing,scratch_ready=True)
        self.assertEqual(len(ready_calls),1)
        current=torch.zeros(2,1,1); logits=current.clone();hidden=current.clone()
        finished=torch.tensor([True,False]);refill.note_eos(finished,2)
        refill.advance(tg,4,finished,logits,hidden,None,current)
        self.assertEqual(current[0].item(),10)
        self.assertEqual(refill.trailing_for_frame(4,current,torch.tensor([[[99.]]]))[0].item(),10)
        self.assertEqual(refill.trailing_for_frame(5,current,torch.tensor([[[99.]]]))[0].item(),99)
        self.assertEqual(refill.ends[0],2)
        finished[:]=True;refill.note_eos(finished,6)
        refill.advance(tg,8,finished,logits,hidden,None,current)
        self.assertEqual(len(ready_calls),2)
        self.assertIsNotNone(ready_calls[1][1])
        self.assertEqual(refill.next,3)
        finished[:]=True;refill.note_eos(finished,10)
        refill.advance(tg,12,finished,logits,hidden,None,current)
        self.assertEqual(refill.next,4)
        finished[:]=True;refill.note_eos(finished,14)
        self.assertTrue(refill.advance(tg,16,finished,logits,hidden,None,current))
        refill.finalize(16)
        self.assertEqual(refill.wait_frames, 8)
        self.assertEqual(refill.wait_max_frames, 2)
        self.assertEqual(refill.eos_finalize_checks, 0)
        self.assertGreaterEqual(refill.eos_sync_ms, 0.0)
        self.assertEqual(len(refill.starts),6)
        self.assertEqual(refill.ends[0],2)
        packed=refill.collect([torch.tensor([i,100+i]) for i in range(16)],-1)
        self.assertEqual(packed[0,:2].tolist(),[0,1])
        self.assertTrue(packed[0,2:].eq(-1).all())

    @unittest.skipUnless(importlib.util.find_spec("qwen_tts"), "optional Qwen environment")
    def test_refill_eos_interval(self):
        from novel_tts.engines.qwen3tts_graph import _refill_eos_interval
        for raw, expected in (("2", 2), ("4", 4), ("8", 8), ("1", 4), ("bad", 4)):
            with patch.dict(os.environ, NOVEL_TTS_REFILL_EOS_INTERVAL=raw):
                self.assertEqual(_refill_eos_interval(), expected)

    @unittest.skipUnless(importlib.util.find_spec("qwen_tts"), "optional Qwen environment")
    def test_refill_state_and_order(self):
        import torch
        from types import SimpleNamespace as N
        from novel_tts.engines.qwen3tts_graph import _Refill

        keys = torch.arange(24).reshape(2, 1, 12, 1)
        layer = N(keys=keys, values=keys.clone())
        tg = N(cache=N(layers=[layer]), mask=torch.ones(2, 1, 1, 12, dtype=torch.bool),
               rope_deltas=torch.tensor([[3], [4]]), prefill=lambda e, m: e,
               talker=N(codec_head=lambda h: h + 1))
        queue = _Refill(tg, torch.tensor([[[1], [2]], [[3], [4]]]),
                        torch.tensor([[False, True], [True, True]]), 8)
        keys.fill_(100)
        hidden = torch.zeros(2, 1, 1, dtype=torch.long)
        logits = hidden.clone()
        history = torch.ones(2, 5, dtype=torch.bool)
        finished = torch.tensor([False, True])
        self.assertFalse(queue.advance(tg, 4, finished, logits, hidden, history))
        self.assertEqual(keys[1, 0, :2, 0].tolist(), [0, 1])
        self.assertTrue(keys[0].eq(100).all())
        self.assertEqual(tg.mask[1].sum().item(), 1)
        self.assertTrue(tg.mask[1, 0, 0, 1])
        self.assertEqual(tg.rope_deltas.tolist(), [[3], [3]])
        self.assertFalse(history[1].any())
        self.assertTrue(history[0].all())
        self.assertEqual(logits.flatten().tolist(), [0, 3])
        self.assertFalse(finished.any())
        self.assertEqual(queue.lane_positions.starts, [0,4])
        self.assertEqual(queue.lane_positions.max_position(4),6)
        finished[0] = True
        self.assertFalse(queue.advance(tg, 8, finished, logits, hidden, history))
        self.assertEqual(queue.starts, [(0, 0), (1, 0), (1, 4), (0, 8)])
        self.assertEqual(queue.lane_positions.starts, [8,4])
        self.assertEqual(queue.lane_positions.max_position(8),6)
        packed = queue.collect([torch.tensor([i, i+100]) for i in range(12)], -1)
        self.assertEqual(packed[:, 0].tolist(), [0, 100, 104, 8])
        self.assertEqual(packed[-1, -1].item(), -1)


class CheckpointPhaseTest(unittest.TestCase):
    def test_checkpoint_wait_phase_restored(self):
        from novel_tts.engines import performance as p
        p.reset_pipeline()
        try:
            p.set_pipeline_phase("producer","engine_qc")
            with p.pipeline_phase("producer","checkpoint_wait"):
                self.assertEqual(p.snapshot()["pipeline"]["phases"]["producer"]["phase"],"checkpoint_wait")
            self.assertEqual(p.snapshot()["pipeline"]["phases"]["producer"]["phase"],"engine_qc")
        finally:
            p.finish_pipeline()
