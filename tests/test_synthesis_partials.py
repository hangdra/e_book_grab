import errno
import sys
import tempfile
import unittest
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


@unittest.skipUnless(find_spec("numpy"), "requires optional synthesis dependencies")
class SynthesisPartialsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.dict("os.environ", NOVEL_TTS_DATA_DIR=tmp.name, NOVEL_TTS_SENTENCE_VARIANTS="0"))
        src = str(Path(__file__).resolve().parents[1] / "synthesis" / "src")
        self.enterContext(patch.object(sys, "path", [src, *sys.path]))
        from novel_tts.services import synth
        self.synth = synth

    def test_interleaved_writes_and_resume_with_low_file_limit(self):
        import numpy as np
        synth = self.synth
        count = 64
        self.enterContext(patch.object(synth, "settings", replace(synth.settings, batch_size=count)))
        self.enterContext(patch.object(synth, "_engine_for", return_value=SimpleNamespace(name="mock")))
        handles = []
        real_open = open

        def limited_open(path, *args, **kwargs):
            if str(path).endswith(".part"):
                if sum(not f.closed for f in handles) >= 4:
                    raise OSError(errno.EMFILE, "Too many open files")
                handles.append(real_open(path, *args, **kwargs))
                return handles[-1]
            return real_open(path, *args, **kwargs)

        self.enterContext(patch("builtins.open", limited_open))
        batches = []
        completed = []

        def reuse(items, rate):
            batches.append(len(items))
            return {i: np.ones(20 + group, dtype=np.float32) for i, group, _ in items}

        def emit(index, result):
            self.assertTrue(all(f.closed for f in handles))
            self.assertEqual([p["count"] for p in result.reusable_parts], [20 + index] * 2)
            completed.append(index)

        options = dict(
            groups=[["好。", "太阳已经升起来了。"]] * count,
            voice=synth.VoiceAsset("test", "test", "preset"),
            partial_dirs=[self.root / f"book-{i % 2}" for i in range(count)],
            group_keys=[(i // 2 + 1, 0) for i in range(count)],
            context_breaks=range(2, count * 2, 2),
            previous_parts=reuse, on_group=emit, auto_markup=False,
        )
        run = synth.synthesize_groups_streaming
        self.assertTrue(run(**options, should_stop=lambda: bool(batches))["stopped"])
        self.assertEqual(completed, [])
        self.assertEqual(len(list(self.root.glob("book-*/*.part"))), count)
        self.assertFalse(run(**options)["stopped"])
        self.assertCountEqual(completed, range(count))
        self.assertEqual(batches, [count, count])

    def test_sentence_dedup_variants_and_timelines(self):
        import numpy as np
        synth = self.synth
        for configured, cap in ((None, 4), ("1", 1), ("2", 2), ("invalid", 4)):
            calls, completed = [], []
            def generate(jobs, **kwargs):
                calls.extend((text, kwargs["sampling"].seed) for text, voice in jobs)
                return [np.ones(1000, dtype=np.float32) * .1 for _ in jobs]
            engine = SimpleNamespace(name="mock", synthesize_batch=generate)
            with patch.dict("os.environ"), \
                    patch.object(synth.paths, "tmp_dir", return_value=self.root), \
                    patch.object(synth, "_engine_for", return_value=engine), \
                    patch.object(synth.quality, "check_audio", return_value=synth.quality.QualityReport()), \
                    patch.object(synth, "_slow_rate", return_value=None):
                import os
                if configured is None:
                    os.environ.pop("NOVEL_TTS_SENTENCE_VARIANTS", None)
                else:
                    os.environ["NOVEL_TTS_SENTENCE_VARIANTS"] = configured
                result = synth.synthesize_groups_streaming(
                    [["Hello."] * 4, ["Hello."] * 4],
                    synth.VoiceAsset("test", "test", "preset"), auto_markup=False,
                    on_group=lambda i, r: completed.append((i, r)))
            self.assertEqual(result["parts"], 8)
            self.assertEqual(len(calls), cap)
            self.assertEqual(len(completed), 2)
            self.assertTrue(all(len(r.reusable_parts) == 4 for i, r in completed))
            self.assertEqual(len({p["reuse_key"] for i, r in completed for p in r.reusable_parts}), cap)

    def test_continuous_mixed_long_ragged_queue_and_stop(self):
        import numpy as np
        synth = self.synth
        calls, completed, progress = [], [], []
        lengths = [8,32,57,90,132,11,42,72,155,19,61]
        groups = [["甲"*n+"。"] for n in lengths]
        def generate(jobs, **kwargs):
            calls.append([len(text) for text,_ in jobs])
            return [np.full(len(text)*10, .1, dtype=np.float32) for text,_ in jobs]
        engine = SimpleNamespace(name="qwen3tts", synthesize_batch=generate)
        voice = synth.VoiceAsset("test","test","preset",design={"speaker":"test"})
        self.enterContext(patch.dict("os.environ", NOVEL_TTS_CONTINUOUS="1",
            NOVEL_TTS_INCREMENTAL_PENALTY="1", NOVEL_TTS_REFILL_QUEUE_BATCHES="3",
            NOVEL_TTS_BATCH_MAX_PADDED_CHARS=""))
        self.enterContext(patch.object(synth,"settings",replace(synth.settings,batch_size=4)))
        self.enterContext(patch.object(synth.paths,"tmp_dir",return_value=self.root))
        self.enterContext(patch.object(synth,"_engine_for",return_value=engine))
        self.enterContext(patch.object(synth.quality,"check_audio",return_value=synth.quality.QualityReport()))
        self.enterContext(patch.object(synth,"_slow_rate",return_value=None))
        result = synth.synthesize_groups_streaming(groups,voice,auto_markup=False,
            on_group=lambda i,r:completed.append((i,r.reusable_parts[0]["count"])),
            on_batches=lambda done,total:progress.append((done,total)))
        self.assertEqual(len(calls),1)
        self.assertEqual(len(calls[0]),11)
        self.assertGreater(max(calls[0]),24)
        self.assertEqual(result["parts"],11)
        self.assertCountEqual(completed,[(i,(n+1)*10) for i,n in enumerate(lengths)])
        self.assertEqual(progress[-1],(3,3))
        calls.clear()
        completed.clear()
        # A stop during a bounded engine window commits completed PCM and
        # will not begin another queue. Resume uses the existing checkpoint.
        many = groups * 2
        options = dict(groups=many,voice=voice,auto_markup=False,
            partial_dir=self.root/"resume",group_keys=[(i,0) for i in range(len(many))],
            on_group=lambda i,r:completed.append(i))
        stopped = synth.synthesize_groups_streaming(**options,should_stop=lambda:bool(calls))
        self.assertTrue(stopped["stopped"])
        self.assertEqual(len(calls),1)
        self.assertEqual(stopped["parts"],12)
        calls.clear()
        self.assertFalse(synth.synthesize_groups_streaming(**options)["stopped"])
        self.assertEqual(sum(map(len,calls)),10)

    def test_retry_each_sentence_uses_its_own_seed(self):
        import numpy as np
        synth = self.synth
        calls = []
        def generate(jobs, **kwargs):
            calls.append((kwargs["sampling"].seed,len(jobs)))
            return [np.ones(1000,dtype=np.float32)*.1 for _ in jobs]
        engine = SimpleNamespace(name="mock",synthesize_batch=generate)
        voice = synth.VoiceAsset("test","test","preset")
        failures = [dict(index=i,text="测试。",voice=voice,piece=np.zeros(1000,dtype=np.float32),
                         report=synth.quality.QualityReport(),mode="hard",seed=seed)
                    for i,seed in enumerate((42,100,42))]
        with patch.object(synth.quality,"seed_retries",return_value=1),                 patch.object(synth.quality,"check_audio",return_value=synth.quality.QualityReport()),                 patch.object(synth,"_slow_rate",return_value=None):
            resolved,retries,stopped = synth._retry_failed_pieces(failures,engine,speed=1,
                sample_rate=24000,params=synth.SamplingParams(seed=999),batch_size=32)
        self.assertEqual(calls,[(43,2),(101,1)])
        self.assertEqual(set(resolved),{0,1,2})
        self.assertEqual(retries,3)
        self.assertFalse(stopped)

    def test_generation_cap_isolates_aliases_and_continues(self):
        import numpy as np
        synth = self.synth
        class OfficialGenerationIncompleteError(RuntimeError):
            def __init__(self,indices):
                self.indices=indices; self.limit=1024
                super().__init__("official no EOS")
        calls, failures, complete = [], [], []
        def generate(jobs, **kwargs):
            texts=[t for t,_ in jobs]
            calls.append((texts,kwargs["sampling"].seed))
            bad=[i for i,t in enumerate(texts) if "失败" in t]
            if bad:
                raise OfficialGenerationIncompleteError(bad)
            return [np.ones(1000,dtype=np.float32)*.1 for _ in jobs]
        engine=SimpleNamespace(name="qwen3tts",synthesize_batch=generate)
        voice=synth.VoiceAsset("test","test","preset",design={"speaker":"test"})
        self.enterContext(patch.dict("os.environ",NOVEL_TTS_SENTENCE_VARIANTS="1",
            NOVEL_TTS_CONTINUOUS="1",NOVEL_TTS_INCREMENTAL_PENALTY="1"))
        self.enterContext(patch.object(synth,"settings",replace(synth.settings,batch_size=4)))
        self.enterContext(patch.object(synth,"_engine_for",return_value=engine))
        self.enterContext(patch.object(synth.quality,"seed_retries",return_value=1))
        self.enterContext(patch.object(synth.quality,"check_audio",return_value=synth.quality.QualityReport()))
        self.enterContext(patch.object(synth,"_slow_rate",return_value=None))
        groups=[["失败。","合格甲。"],["失败。"],["正常乙。","正常丙。","正常丁。","正常戊。"]]
        result=synth.synthesize_groups_streaming(groups,voice,partial_dir=self.root,
            group_keys=[(0,0),(1,0),(2,0)],auto_markup=False,sampling={"seed":42},
            on_group=lambda i,r:complete.append(i),on_failed_group=lambda i,d:failures.append((i,d)))
        self.assertFalse(result["stopped"])
        self.assertEqual(result["failed"],2)  # each original occurrence, not just leader
        self.assertEqual(result["parts"],5)
        self.assertEqual(complete,[2])
        self.assertEqual(sorted(i for i,_ in failures),[0,1])
        for _,detail in failures:
            self.assertEqual(detail["sentence_index"],0)
            self.assertEqual(detail["part_index"],0)
            self.assertEqual(detail["reason"],"generation_cap_no_eos")
            self.assertEqual(detail["attempts"],2)
            self.assertEqual(detail["seeds"],[42,43])
        self.assertTrue(synth.partials.part_path(self.root,0,0).exists())
        # Same failed sentences can recover later; successful PCM is not redone.
        calls.clear()
        def recover(jobs,**kwargs):
            calls.extend(t for t,_ in jobs)
            return [np.ones(1000,dtype=np.float32)*.1 for _ in jobs]
        engine.synthesize_batch=recover
        complete.clear()
        again=synth.synthesize_groups_streaming(groups,voice,partial_dir=self.root,
            group_keys=[(0,0),(1,0),(2,0)],auto_markup=False,sampling={"seed":42},
            on_group=lambda i,r:complete.append(i),on_failed_group=lambda i,d:failures.append((i,d)))
        self.assertEqual(again["failed"],0)
        self.assertEqual(again["parts"],7)
        self.assertEqual(calls,["失败。"])
        self.assertCountEqual(complete,[0,1,2])

    def test_selective_retry_preserves_unselected_failure_and_resolves_part(self):
        import numpy as np
        synth=self.synth
        calls, failures, done, resolved = [], [], [], []
        def generate(jobs, **kwargs):
            calls.extend(t for t,_ in jobs)
            return [np.ones(1000,dtype=np.float32)*(.1 if "合格" in t else .2) for t,_ in jobs]
        engine=SimpleNamespace(name="mock",synthesize_batch=generate)
        voice=synth.VoiceAsset("test","test","preset")
        def qc(piece,rate,text):
            return synth.quality.QualityReport(ok="失败" not in text,issues=["test_bad"] if "失败" in text else [])
        self.enterContext(patch.object(synth,"_engine_for",return_value=engine))
        self.enterContext(patch.object(synth.quality,"seed_retries",return_value=0))
        self.enterContext(patch.object(synth.quality,"check_audio",side_effect=qc))
        self.enterContext(patch.object(synth,"_slow_rate",return_value=None))
        options=dict(groups=[["失败甲。","失败乙。","合格丙。"]],voice=voice,
            partial_dir=self.root,group_keys=[(0,0)],auto_markup=False,
            on_group=lambda i,r:done.append(i),on_failed_group=lambda i,d:failures.append((i,d)))
        first=synth.synthesize_groups_streaming(**options)
        self.assertEqual(first["failed"],2)
        self.assertEqual(first["parts"],1)
        self.assertEqual(done,[])
        calls.clear(); failures.clear()
        with patch.object(synth.quality,"check_audio",return_value=synth.quality.QualityReport()):
            second=synth.synthesize_groups_streaming(**options,retry_targets={0:{(0,None)}},
                on_retry_resolved=lambda i,d:resolved.append((i,d)))
            self.assertEqual(calls,["失败甲。"])
            self.assertEqual(second["retry_selected_parts"],1)
            self.assertEqual(second["retry_resolved_parts"],1)
            self.assertEqual(second["parts"],2)
            self.assertEqual(done,[])
            self.assertEqual(failures,[])
            self.assertEqual(resolved[0][1]["sentence_index"],0)
            self.assertTrue(resolved[0][1]["persisted"])
            self.assertTrue(resolved[0][1]["sentence_complete"])
            calls.clear(); resolved.clear()
            final=synth.synthesize_groups_streaming(**options,retry_targets={0:{(1,0),(0,0)}},
                on_retry_resolved=lambda i,d:resolved.append((i,d)))
            self.assertEqual(calls,["失败乙。"])
            self.assertEqual(final["parts"],3)
            self.assertEqual(final["retry_resolved_parts"],2)
            self.assertEqual(done,[0])
            self.assertEqual({d["sentence_index"] for _,d in resolved},{0,1})
            self.assertTrue(any(d["from_checkpoint"] for _,d in resolved))

    def test_system_error_not_bisected_or_skipped(self):
        synth=self.synth
        calls=[]
        def generate(jobs,**kwargs):
            calls.append(len(jobs))
            raise RuntimeError("CUDA kernel launch failure")
        engine=SimpleNamespace(name="mock",synthesize_batch=generate)
        with self.assertRaisesRegex(RuntimeError,"kernel launch"):
            synth._generate_isolated(engine,[("a",None)]*8,speed=1,sample_rate=24000,
                sampling=synth.SamplingParams(),batch_size=4)
        self.assertEqual(calls,[8])

    def test_oversize_legacy_sentence_never_reaches_engine(self):
        import numpy as np
        synth = self.synth
        calls, completed = [], []
        def generate(jobs, **kwargs):
            calls.extend(text for text, voice in jobs)
            return [np.ones(1000, dtype=np.float32) for _ in jobs]
        engine = SimpleNamespace(name="mock", synthesize_batch=generate)
        with patch.object(synth, "_engine_for", return_value=engine), \
                patch.object(synth.quality, "check_audio", return_value=synth.quality.QualityReport()):
            with self.assertRaisesRegex(ValueError, "1801"):
                synth.synthesize_groups_streaming(
                    [["甲" * 1801, "有效。"], ["第二句。"]], synth.VoiceAsset("test", "test", "preset"),
                    partial_dir=self.root, group_keys=[(0, 0), (1, 0)],
                    auto_markup=False, on_group=lambda i, r: completed.append(i))
        self.assertCountEqual(calls, ["有效。", "第二句。"])
        self.assertEqual(completed, [1])
        self.assertTrue(synth.partials.part_path(self.root, 0, 0).exists())

    def test_safe_batch_length_and_stop(self):
        synth = self.synth
        texts = ["甲" * 160] * 32
        with patch.dict("os.environ", NOVEL_TTS_BATCH_MAX_PADDED_CHARS=""):
            self.assertEqual([len(x) for x in synth._safe_slots(list(range(32)), texts, 32, "qwen3tts")], [32])
        with patch.dict("os.environ", NOVEL_TTS_BATCH_MAX_PADDED_CHARS="1280"):
            slots = list(synth._safe_slots(list(range(32)), texts, 32, "qwen3tts"))
        self.assertEqual([len(x) for x in slots], [8, 8, 8, 8])
        with patch.object(synth, "interactive_pending", return_value=True):
            self.assertFalse(synth._wait_for_interactive(lambda: True))
        self.assertTrue(synth._memory_failure(RuntimeError("CUDA out of memory")))

    def test_global_completed_index_works_without_work_id(self):
        import json, wave
        from novel_tts.services import library, reuse_index
        old = self.root / "other_book" / "voices" / "test" / "chapters"
        old.mkdir(parents=True)
        wav = old / "000000-000.wav"
        with wave.open(str(wav), "wb") as dest:
            dest.setnchannels(1); dest.setsampwidth(2); dest.setframerate(24000)
            dest.writeframes(b"\x01\x00" * 100)
        key = "a" * 64
        meta = old / "000000-000.json"
        meta.write_text(json.dumps(dict(sample_rate=24000, bytes=wav.stat().st_size,
                                        ext="wav", reusable_parts=[dict(key=key,start=10,count=20)])), "utf8")
        context = dict(book_id="new", variant="test", meta=dict(work_id="different"))
        with patch.object(library, "_load_index", return_value={"books":{"old":{"work_id":"unrelated"}}}), \
                patch.object(library, "locate", return_value=self.root / "other_book"):
            lookup = library._previous_audio([(context, 99, 0, 0, [], {})])
            hits = lookup([(0,0,key),(1,0,"b"*64)], 24000)
            self.assertEqual(list(hits), [0])
            self.assertEqual(len(hits[0]), 20)
            self.assertEqual(lookup([(0,0,key)], 16000), {})
        self.assertTrue((self.root / "cache" / "reader-sentence-parts.sqlite3").is_file())
        # Archive before an in-place revision; source files are not deleted by archive.
        reuse_index.preserve_chapter(self.root, [("test",old,False)], 0)
        self.assertTrue(wav.exists() and meta.exists())
        archived = list(reuse_index.archive_root(self.root).rglob("000000-000.wav"))
        self.assertEqual(len(archived),1)
        self.assertEqual(archived[0].read_bytes(), wav.read_bytes())

    def test_open_error_preserves_existing_progress(self):
        partials = self.synth.partials
        path = self.root / "test.part"
        handle, _ = partials.open_for_resume(path, "hash", "config")
        handle.close()
        original = path.read_bytes()
        with patch("builtins.open", side_effect=OSError(errno.EMFILE, "Too many open files")):
            with self.assertRaises(OSError):
                partials.open_for_resume(path, "hash", "config")
        self.assertEqual(path.read_bytes(), original)

    def test_compact_after_reuse_and_stop(self):
        import numpy as np
        synth = self.synth
        calls = []

        def run_batch(jobs, sampling, **kwargs):
            calls.append((len(jobs), sampling.seed))
            return [np.ones(1000, dtype=np.float32) for _ in jobs]

        engine = SimpleNamespace(name="mock", synthesize_batch=run_batch)
        self.enterContext(patch.object(synth, "_engine_for", return_value=engine))
        self.enterContext(patch.object(synth, "settings", replace(synth.settings, batch_size=4)))
        check = self.enterContext(patch.object(synth.quality, "check_audio"))
        check.return_value = synth.quality.QualityReport(ok=False, issues=["test"])
        options = dict(groups=[["甲。", "乙。"]] * 8, auto_markup=False,
                       voice=synth.VoiceAsset("test", "test", "preset"),
                       partial_dir=self.root, group_keys=[(n, 0) for n in range(8)],
                       previous_parts=lambda rows, sr: {i: np.ones(1000) for i, g, k in rows if i % 2 == 0},
                       sampling={"seed": 42})
        run = synth.synthesize_groups_streaming
        self.assertTrue(run(**options, should_stop=lambda: bool(calls))["stopped"])
        self.assertEqual(calls, [(4, 42)])
        check.return_value = synth.quality.QualityReport()
        self.assertFalse(run(**options)["stopped"])
        self.assertEqual(calls[1:], [(4, 42), (4, 43)])
        self.assertEqual((self.root / "retry-seeds.json").read_text(), "{}")
        self.assertEqual(run(**options)["parts"], 16)
        self.assertEqual(len(calls), 3)

    def test_retry_does_not_block_other_groups(self):
        import numpy as np
        synth = self.synth
        seeds = []

        def generate(jobs, sampling, **kwargs):
            seeds.append(sampling.seed)
            return [np.ones(1000) for _ in jobs]

        self.enterContext(patch.object(synth, "_engine_for", return_value=SimpleNamespace(
            name="mock", synthesize_batch=generate)))
        self.enterContext(patch.object(synth, "settings", replace(synth.settings, batch_size=2)))
        self.enterContext(patch.object(synth.quality, "seed_retries", return_value=1))
        self.enterContext(patch.object(synth.quality, "record_failed_audio", return_value=None))
        self.enterContext(patch.object(synth.quality, "check_audio",
            side_effect=lambda w, sr, text: synth.quality.QualityReport(ok="甲" not in text)))
        completed = []
        with self.assertRaises(synth.quality.QualityError):
            synth.synthesize_groups_streaming(
                [["甲。"], ["甲。"], ["乙。"], ["乙。"]], synth.VoiceAsset("test", "test", "preset"),
                partial_dir=self.root, group_keys=[(i, 0) for i in range(4)], auto_markup=False,
                sampling={"seed": 42}, on_group=lambda i, result: completed.append(i))
        self.assertEqual(seeds, [42, 43, 42])
        self.assertEqual(completed, [2, 3])

    def test_stream_reports_distinct_group_failures(self):
        import numpy as np
        from novel_tts.services import library
        synth = self.synth
        engine = SimpleNamespace(name="mock", synthesize_batch=lambda jobs, **kwargs:
                                 [np.ones(1000) for _ in jobs])
        events, completed = [], []
        with patch.object(synth, "_engine_for", return_value=engine), \
                patch.object(synth.quality, "seed_retries", return_value=0), \
                patch.object(synth.quality, "record_failed_audio", return_value=None), \
                patch.object(synth.quality, "check_audio", side_effect=lambda w,sr,text:
                             synth.quality.QualityReport(ok=text=="正常。", issues=[] if text=="正常。" else ["duration_too_long"])):
            result = synth.synthesize_groups_streaming(
                [["甲。"], ["乙。"], ["正常。"]], synth.VoiceAsset("test", "test", "preset"),
                partial_dir=self.root, group_keys=[(i,0) for i in range(3)], auto_markup=False,
                on_group=lambda i,r: completed.append(i),
                on_failed_group=lambda i,d: events.append((i,d)))
        self.assertEqual(result["failed"], 2)
        self.assertEqual(completed, [2])
        self.assertEqual({i for i,d in events}, {0,1})
        jobs = [dict(book_id="book_a",job={}),dict(book_id="book_b",job={})]
        entries = [(jobs[0],1,117,1170,["甲。"],{"title":"第二章 逆鳞"}),
                   (jobs[1],0,25,250,["乙。"],{"title":"第一回 梅园"})]
        for i, detail in events:
            library._record_group_failure(entries[i], detail)
        for i, ctx in enumerate(jobs):
            self.assertEqual(ctx["job"]["failure_count"], 1)
            failure = ctx["job"]["failure_details"][0]
            self.assertEqual(failure["book_id"], ctx["book_id"])
            self.assertEqual(failure["raw_text"], entries[i][4][0])
            self.assertIn(str(entries[i][3]+1), failure["message"])
        self.assertNotIn("乙",jobs[0]["job"]["failure_details"][0]["message"])
        self.assertNotIn("甲",jobs[1]["job"]["failure_details"][0]["message"])

    def test_old_duplicate_error_is_not_attributed_to_each_book(self):
        from novel_tts.services import library
        error = "QualityError: same old batch error"
        items = [dict(status="error",book_id=k, message=error,
                      job=dict(status="error",message=error)) for k in ("book_a", "book_b")]
        batch = dict(status="error", items=items, message="《错误书名》" + error)
        out = library._public_batch(batch)
        self.assertIn("旧版未记录准确书籍归属",out["message"])
        self.assertNotIn("错误书名",out["message"])
        self.assertTrue(all("未标明本书" in item["message"] for item in out["items"]))
        self.assertEqual(batch["message"], "《错误书名》" + error)

    def test_decorative_quotes_retry_and_single_metrics(self):
        import numpy as np
        from novel_tts.engines.qwen3tts import Qwen3TTSEngine
        self.assertEqual(self.synth._retry_text("『吟』『吟』"), "吟吟")
        self.assertEqual(self.synth._retry_text("『色』怒『色』"), "色怒色")
        self.assertEqual(self.synth._retry_text("他喊：『走！』"), "他喊：『走！』")
        engine = Qwen3TTSEngine()
        with patch.object(engine, "synthesize", return_value=np.ones(24000)), \
                patch.object(self.synth.performance, "record") as record:
            engine.synthesize_batch([("甲", None)])
        self.assertEqual(record.call_args.args[0], 1)
        self.assertEqual(record.call_args.args[2], 1.0)

    def test_batch_restore_skips_deleted_editions(self):
        from novel_tts.services import library
        stale = dict(book_id="book_old", name="同名书", chapters=[4], pending_chars=90)
        valid = dict(book_id="book_keep", name="保留书", chapters=[1], pending_chars=10)
        history = dict(status="stopped", current_book_id="book_old", items=[stale, valid])
        books = {"book_new": {"name": "同名书"}, "book_keep": {"name": "保留书"}}
        with patch.object(library, "_batch_record", return_value=history), \
                patch.object(library, "_read_book", side_effect=books.get), \
                patch.object(library, "_batch_item_job", return_value=None):
            result = library.batch_state()
            self.assertEqual([i["book_id"] for i in result["items"]], ["book_keep"])
            self.assertEqual(result["items"][0]["chapters"], [1])
            self.assertEqual(result["task_chars_total"], 10)
            self.assertFalse(result["current_book_id"])
            self.assertEqual(len(history["items"]), 2)
            books.pop("book_keep")
            self.assertIsNone(library.batch_state())

    def test_revision_partial_index(self):
        import numpy as np
        from novel_tts.services import library, partials
        synth = self.synth
        self.enterContext(patch.object(synth, "_engine_for", return_value=SimpleNamespace(name="mock")))
        folder = self.root / "voices" / "test" / "partial"
        pending = {}
        options = dict(voice=synth.VoiceAsset("test", "test", "preset"), auto_markup=False)
        synth.synthesize_groups_streaming(
            [["春风来了。", "天气很好。"]], partial_dir=folder, group_keys=[(1, 0)],
            previous_parts=lambda items, rate: {i: np.ones(30+i) for i, _, _ in items},
            index_rows=[pending], **options)
        partials.refresh_index(folder, pending)
        db = folder / "parts.sqlite3"
        self.assertTrue(db.exists())
        ctx = dict(book_id="new", variant="test", meta=dict(work_id="shared"))
        self.enterContext(patch.object(library, "_load_index", return_value={
            "books": {"old": {"work_id": "shared"}}}))
        self.enterContext(patch.object(library, "_book_dir_key", side_effect=str))
        self.enterContext(patch.object(library, "locate", return_value=self.root))
        self.enterContext(patch.object(library, "_read_book", return_value={"chapters": {}}))
        lookup = library._previous_audio([(ctx, 7, 0, 0, [], {})])
        hits = {}
        def revision(items, rate):
            hits.update(lookup(items, rate))
            return {i: hits.get(i, np.zeros(20)) for i, _, _ in items}
        with patch.object(partials, "index_completed", side_effect=AssertionError):
            synth.synthesize_groups_streaming(
                [["天气很好。", "春雨来了。"]], partial_dir=self.root / "new",
                group_keys=[(7, 0)], previous_parts=revision, **options)
        self.assertEqual(list(hits), [0])
        self.assertEqual(len(hits[0]), 31)
        print(db.resolve())
        db.unlink()
        recovered = {}
        partials.refresh_index(folder, found=recovered)
        self.assertEqual(len(recovered), 2)
        print(folder.resolve())
        library.delete_partials("old1")
        self.assertFalse(db.exists())
        self.assertFalse(folder.exists())

    def test_old_part_keeps_sentence_positions(self):
        import json
        import numpy as np
        synth = self.synth
        engine = SimpleNamespace(name="mock")
        self.enterContext(patch.object(synth, "_engine_for", return_value=engine))
        options = dict(groups=[["韩立神『色』平静的说道。"]], auto_markup=False,
                       voice=synth.VoiceAsset("test", "test", "preset"),
                       partial_dir=self.root, group_keys=[(0, 0)])
        run = synth.synthesize_groups_streaming
        prepare = synth._unit_from_marked_sentence

        def legacy(text, **kwargs):
            return prepare(text, **dict(kwargs, legacy=True))

        emitted = []
        def reuse(items, rate):
            return {i: np.ones(20 + i, dtype=np.float32) for i, _, _ in items}

        with patch.object(synth, "_unit_from_marked_sentence", legacy):
            run(**options, previous_parts=reuse, on_group=lambda _, result: emitted.append(result))
        path = synth.partials.part_path(self.root, 0, 0)
        line, pcm = path.read_bytes().split(b"\n", 1)
        header = json.loads(line)
        header["params"].pop("embedded_char_v2")
        path.write_bytes(json.dumps(header).encode() + b"\n" + pcm)
        run(**options, on_group=lambda _, result: emitted.append(result))
        self.assertEqual(len(emitted), 2)
        self.assertEqual(len(emitted[0].reusable_parts), 3)
        self.assertEqual(emitted[0].reusable_parts, emitted[1].reusable_parts)
