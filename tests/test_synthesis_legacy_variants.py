"""CPU-only test for historical recordings filling sentence variant slots."""
import sys
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


@unittest.skipUnless(find_spec("numpy"), "requires optional synthesis dependencies")
class LegacyVariantsTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp)
        src = str(Path(__file__).resolve().parents[1] / "synthesis" / "src")
        self.enterContext(patch.object(sys, "path", [src, *sys.path]))
        self.enterContext(patch.dict("os.environ", NOVEL_TTS_DATA_DIR=tmp,
                                     NOVEL_TTS_SENTENCE_VARIANTS="4",
                                     NOVEL_TTS_SHARED_POOL="1"))
        from novel_tts.services import synth
        self.synth = synth

    def test_four_distinct_historical_variants(self):
        import numpy as np
        s = self.synth
        pieces = [np.full(100 + 50*i, (i+1)/10, dtype=np.float32) for i in range(4)]
        exact_rows, semantic_rows, old_rows, emitted = [], [], [], []

        def exact(rows, rate):
            exact_rows.extend(rows)
            return {i: pieces[0] for i, _, _ in rows if i == 0}

        def semantic(rows, rate):
            semantic_rows.extend(rows)
            return {i: pieces[1] for i, _, _ in rows if i == 1}

        def legacy(rows, rate):
            old_rows.extend(rows)
            return {i: pieces[slot] for i, _, _, slot in rows}

        exact.semantic = semantic
        exact.legacy_variants = legacy
        engine = SimpleNamespace(name="mock", synthesize_batch=lambda *a, **k:
                                 self.fail("No fresh GPU synthesis should be required"))
        with patch.object(s, "_engine_for", return_value=engine):
            result = s.synthesize_groups_streaming(
                groups=[["Same."]*4], voice=s.VoiceAsset("test", "test", "preset"),
                partial_dir=self.root, group_keys=[(0, 0)], previous_parts=exact,
                auto_markup=False, on_group=lambda i, r: emitted.append(r))
        self.assertFalse(result["stopped"])
        self.assertEqual(len(emitted), 1)
        self.assertEqual({i for i, _, _ in exact_rows}, set(range(4)))
        self.assertEqual({i for i, _, _ in semantic_rows}, {1, 2, 3})
        self.assertEqual({slot for _, _, _, slot in old_rows}, {2, 3})
        base = next(key for i, _, key in exact_rows if i == 0)
        self.assertTrue(all(key == base for _, _, key, _ in old_rows))
        completed = emitted[0]
        self.assertEqual(completed.reused_parts, 4)
        self.assertEqual([row["variant_slot"] for row in completed.reusable_parts], [0,1,2,3])
        cursor = 0
        for row, piece in zip(completed.reusable_parts, pieces):
            self.assertEqual((row["start"], row["count"]), (cursor, len(piece)))
            expected = np.rint(piece * 32767.0).astype("<i2").astype(np.float32) / 32767.0
            np.testing.assert_array_equal(completed.pool_pcm[cursor:cursor+len(piece)], expected)
            cursor += len(piece)
        self.assertEqual(cursor, len(completed.audio))
        self.assertEqual([seg.index for seg in completed.segments], [0,1,2,3])

    def test_without_callback_still_generates_missing_variants(self):
        import numpy as np
        s = self.synth
        calls, completed = [], []
        def generate(jobs, **kwargs):
            calls.extend(jobs)
            return [np.full(1000, .25, np.float32) for _ in jobs]
        def exact(rows, rate):
            return {i: np.full(1000, .25, np.float32) for i, _, _ in rows if i == 0}
        engine = SimpleNamespace(name="mock", synthesize_batch=generate)
        with patch.object(s, "_engine_for", return_value=engine),                 patch.object(s.quality, "check_audio", return_value=s.quality.QualityReport()),                 patch.object(s, "_slow_rate", return_value=None):
            stats = s.synthesize_groups_streaming(
                groups=[["Same."]*4], voice=s.VoiceAsset("test", "test", "preset"),
                partial_dir=self.root, group_keys=[(0,0)], previous_parts=exact,
                auto_markup=False, on_group=lambda i, r: completed.append(r))
        self.assertFalse(stats["stopped"])
        self.assertEqual(len(calls), 3)
        self.assertEqual(completed[0].reused_parts, 1)


if __name__ == "__main__":
    unittest.main()
