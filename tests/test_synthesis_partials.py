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
        self.enterContext(patch.dict("os.environ", NOVEL_TTS_DATA_DIR=tmp.name))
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
