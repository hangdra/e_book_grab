"""CPU-only graph dispatch and hard EOS fallback tests."""
import sys
import unittest
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import patch


@unittest.skipUnless(find_spec("qwen_tts"), "requires optional Qwen environment")
class LongRefillDispatchTests(unittest.TestCase):
    def setUp(self):
        src = str(Path(__file__).resolve().parents[1] / "synthesis" / "src")
        self.enterContext(patch.object(sys, "path", [src, *sys.path]))
        from novel_tts.engines import qwen3tts as q, qwen3tts_graph as g
        self.q, self.g = q, g
        self.runner = N(_disabled=False, backend="manual", refill_width=None)
        self.model = N(model=N(talker=N(_novel_tts_graph=self.runner,
                                       _novel_tts_fast_generate=True)))
        self.enterContext(patch.object(q, "_graph_batch_target", return_value=4))
        self.enterContext(patch.object(q, "_ensure_vram_headroom"))
        self.enterContext(patch.object(q, "_official_batch_limit", side_effect=lambda m,t,c:c))
        self.enterContext(patch.object(q.performance, "count"))
        self.enterContext(patch.object(q.performance, "record"))
        self.enterContext(patch.dict("os.environ", NOVEL_TTS_INCREMENTAL_PENALTY="1",
                                     NOVEL_TTS_GRAPH_METRICS="0"))

    def test_explicit_same_seed_full_budget_recovery_forces_only_official(self):
        from novel_tts.engines import refill_windows as w
        calls=[]
        def call(ids):
            calls.append((self.runner._disabled,self.runner.refill_width,ids))
            return [[i] for i in ids],24000
        self.assertFalse(w.full_budget_forced())
        with w.force_full_budget():
            self.assertTrue(w.full_budget_forced())
            self.assertEqual(self.q._run_chunked_batches(self.model,1,lambda i:1024,call,refill=True)[0],[[0]])
            self.assertFalse(self.runner._disabled)
            with self.assertRaisesRegex(RuntimeError,"forced error"):
                self.q._run_chunked_batches(self.model,2,lambda i:1024,lambda ids:(_ for _ in ()).throw(RuntimeError("forced error")))
            self.assertFalse(self.runner._disabled)
        self.assertFalse(w.full_budget_forced())
        self.q._run_chunked_batches(self.model,4,lambda i:96,call,refill=True)
        self.assertEqual(calls,[(True,None,[0]),(False,None,[0,1,2,3])])
        with self.assertRaises(ValueError):
            with w.force_full_budget():raise ValueError("reset context")
        self.assertFalse(w.full_budget_forced())

    def test_long_ragged_queue_reversed_then_restored(self):
        rows = []
        def call(ids):
            rows.append((self.runner.refill_width, list(ids)))
            return [[i] for i in ids], 24000
        waves, rate = self.q._run_chunked_batches(self.model, 9, lambda i: 1024,
                                                 call, refill=True)
        self.assertEqual(rows, [(4, list(reversed(range(9))))])
        self.assertEqual(waves, [[i] for i in range(9)])
        self.assertEqual(rate, 24000)
        self.assertIsNone(self.runner.refill_width)

    def test_arbitrary_queue_is_split_into_bounded_windows(self):
        rows = []
        def call(ids):
            rows.append(list(ids))
            return [[i] for i in ids], 24000
        with patch.dict("os.environ", NOVEL_TTS_REFILL_QUEUE_BATCHES="2"):
            waves, _ = self.q._run_chunked_batches(self.model, 15, lambda i: 1024,
                                                  call, refill=True)
        self.assertEqual(rows, [list(reversed(range(8))), list(reversed(range(8,15)))])
        self.assertEqual(waves, [[i] for i in range(15)])

    def test_cap_retries_full_batch_without_publishing_truncated_result(self):
        rows = []
        def call(ids):
            rows.append((self.runner.refill_width, self.runner._disabled, list(ids)))
            if self.runner.refill_width:
                raise self.g.GraphIncompleteError((0,), 700)
            if not self.runner._disabled and ids[0] == 0:
                raise self.g.GraphIncompleteError((0,), 700)
            return [[i] for i in ids], 24000
        waves, rate = self.q._run_chunked_batches(self.model, 6, lambda i: 1024,
                                                 call, refill=True)
        self.assertEqual(rows, [(4,False,[5,4,3,2,1,0]),
                                (None,False,[0,1,2,3]), (None,True,[0,1,2,3]),
                                (None,False,[4,5,5,5])])
        self.assertFalse(self.runner._disabled)
        self.assertIsNone(self.runner.refill_width)
        self.assertEqual(waves, [[i] for i in range(6)])

    def test_budget_miss_does_not_disable_future_graph(self):
        rows = []
        def call(ids):
            rows.append(self.runner._disabled)
            if len(rows) == 1:
                raise self.g.GraphBudgetExceeded("window pressure")
            return [[i] for i in ids], 24000
        waves, rate = self.q._run_chunked_batches(self.model, 8, lambda i: 1024, call)
        self.assertEqual(rows, [False, True, False])
        self.assertEqual(waves, [[i] for i in range(8)])
        self.assertFalse(self.runner._disabled)

    def test_partial_refill_preserves_good_rows_and_drops_capped_wave(self):
        calls=[]
        def call(ids):
            calls.append(ids)
            self.assertTrue(self.runner._allow_partial_eos)
            self.runner._partial_missing=((1,), 96)
            return [[i] for i in ids], 24000
        with self.assertRaises(self.g.OfficialGenerationIncompleteError) as cm:
            self.q._run_chunked_batches(self.model, 6, lambda i: 96, call, refill=True)
        self.assertEqual(len(calls),1)
        self.assertEqual(cm.exception.indices,(4,))
        self.assertEqual(cm.exception.partial_wavs,{i:[i] for i in range(6) if i!=4})
        self.assertFalse(self.runner._allow_partial_eos)
        self.assertFalse(self.runner._disabled)

    def test_only_graph_capacity_capped_row_gets_full_budget_retry(self):
        calls=[]
        def call(ids):
            calls.append((self.runner._disabled,list(ids)))
            if not self.runner._disabled:
                # The first two reversed rows are missing EOS; only row 5
                # actually requested a longer budget than the graph allowed.
                self.runner._partial_missing=((0,1),96)
            return [[i] for i in ids],24000
        with self.assertRaises(self.g.OfficialGenerationIncompleteError) as cm:
            self.q._run_chunked_batches(self.model,6,lambda i:1024 if i==5 else 96,call,refill=True)
        self.assertEqual(calls,[(False,[5,4,3,2,1,0]),(True,[5])])
        self.assertEqual(cm.exception.indices,(4,))
        self.assertEqual(cm.exception.partial_wavs,{i:[i] for i in range(6) if i!=4})
        self.assertFalse(self.runner._disabled)

    def test_full_budget_retry_denied_preserves_completed_rows(self):
        calls=[]
        def call(ids):
            calls.append(list(ids))
            self.runner._partial_missing=((1,),96)
            return [[i] for i in ids],24000
        with patch.object(self.q,"_official_batch_limit",side_effect=MemoryError("low free memory")):
            with self.assertRaises(self.g.OfficialGenerationIncompleteError) as cm:
                self.q._run_chunked_batches(self.model,4,lambda i:1024,call)
        self.assertEqual(calls,[[0,1,2,3]])
        self.assertEqual(cm.exception.indices,(1,))
        self.assertEqual(cm.exception.partial_wavs,{0:[0],2:[2],3:[3]})
        self.assertFalse(self.runner._disabled)

    def test_service_isolates_only_missing_rows(self):
        from novel_tts.services import synth
        calls=[]
        def batch(jobs, **kw):
            calls.append(jobs)
            exc=self.g.OfficialGenerationIncompleteError((1,3),96)
            exc.partial_pcm={0:"valid-zero",2:"valid-two"}
            raise exc
        engine=N(synthesize_batch=batch)
        outcomes, stopped=synth._generate_isolated(engine,list(range(4)),speed=1,
                                                    sample_rate=24000,sampling=None,batch_size=4)
        self.assertEqual(len(calls),1)
        self.assertFalse(stopped)
        self.assertEqual([x[1] for x in outcomes],["valid-zero",None,"valid-two",None])
        self.assertEqual([x[2].indices for x in outcomes if x[2]],[(1,),(3,)])
        self.assertFalse(hasattr(outcomes[1][2],"partial_pcm"))

    def test_official_cap_is_an_error_not_a_successful_wave(self):
        import torch
        # No CUDA calls: exercise the wrapper's final-code validation using CPU tensors.
        eos = 2150
        calls = []
        def official(**kwargs):
            return N(hidden_states=[((None,), None), ((None,), torch.tensor([[10,0],[10,0]])),
                                    ((None,), torch.tensor([[eos,0],[calls[-1],0]]))])
        talker = N(generate=official, config=N(codec_eos_token_id=eos))
        with patch.object(self.g, "graph_enabled", return_value=True),                 patch.object(self.g, "GraphTalker", return_value=N(_disabled=True)):
            self.assertIsNotNone(self.g.install(talker))
        calls.append(10)
        z = torch.zeros((2,1,1))
        runner = talker._novel_tts_graph
        with self.assertRaisesRegex(RuntimeError, "without EOS"):
            talker.generate(z,z,z,z,max_new_tokens=2)
        runner._warmup_allow_truncation = True
        self.assertIsNotNone(talker.generate(z,z,z,z,max_new_tokens=2))
        runner._warmup_allow_truncation = False
        with self.assertRaisesRegex(RuntimeError, "without EOS"):
            talker.generate(z,z,z,z,max_new_tokens=2)
        calls.append(eos)
        self.assertIsNotNone(talker.generate(z,z,z,z,max_new_tokens=2))


    def test_warmup_scope_cleared_on_success_and_failure(self):
        runner = N(_warmup_allow_truncation=False)
        calls = []
        def warm(**kwargs):
            self.assertTrue(runner._warmup_allow_truncation)
            self.assertEqual(kwargs["max_new_tokens"], 24)
            calls.append(len(kwargs["text"]))
        model = N(model=N(talker=N(_novel_tts_graph=runner)),
                  get_supported_speakers=lambda: ["Vivian"],
                  generate_custom_voice=warm)
        engine = self.q.Qwen3TTSEngine()
        with patch.dict("os.environ", NOVEL_TTS_WARMUP_SYNTH="1"):
            self.assertTrue(engine._warm_synth("custom", model))
            self.assertGreaterEqual(len(calls), 1)
            self.assertFalse(runner._warmup_allow_truncation)
            def fail(**kwargs):
                self.assertTrue(runner._warmup_allow_truncation)
                raise RuntimeError("intentional warmup test failure")
            model.generate_custom_voice = fail
            self.assertFalse(engine._warm_synth("custom", model))
            self.assertFalse(runner._warmup_allow_truncation)


if __name__ == "__main__":
    unittest.main()
