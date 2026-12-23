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
        spec = importlib.util.spec_from_file_location("metrics", path)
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
        with patch.dict(os.environ, CUDA_VISIBLE_DEVICES="0"), patch.object(m.subprocess, "run") as run:
            run.return_value.stdout = "GPU, 80, 512, 1024, [N/A], 66"
            self.assertEqual(m.gpu_sample()["util"], 80)
            self.assertIsNone(m.gpu_sample()["watts"])
            run.side_effect = FileNotFoundError
            self.assertIsNone(m._gpu_sample(-1))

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
        finished[0] = True
        self.assertFalse(queue.advance(tg, 8, finished, logits, hidden, history))
        self.assertEqual(queue.starts, [(0, 0), (1, 0), (1, 4), (0, 8)])
        packed = queue.collect([torch.tensor([i, i+100]) for i in range(12)], -1)
        self.assertEqual(packed[:, 0].tolist(), [0, 100, 104, 8])
        self.assertEqual(packed[-1, -1].item(), -1)
