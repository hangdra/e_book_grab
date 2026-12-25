"""CPU-only regression for the optional shared-pool raw PCM assembly."""
import sys
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


@unittest.skipUnless(find_spec("numpy"), "requires optional synthesis dependencies")
class SharedPoolAudioTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp)
        src = str(Path(__file__).resolve().parents[1] / "synthesis" / "src")
        self.enterContext(patch.object(sys, "path", [src, *sys.path]))
        self.enterContext(patch.dict("os.environ", NOVEL_TTS_DATA_DIR=tmp,
                                     NOVEL_TTS_SENTENCE_VARIANTS="0"))
        from novel_tts.services import synth
        self.synth = synth

    def run_group(self, flag, samples, tag, persistent=True):
        import numpy as np
        synth = self.synth
        emitted = []
        voice = synth.VoiceAsset("test", "test", "preset")
        pieces = [np.full(100, samples[0], np.float32), np.full(200, samples[1], np.float32)]
        engine = SimpleNamespace(name="mock", synthesize_batch=lambda jobs, **kw: pieces)
        options = dict(groups=[["First.", "Second."]], voice=voice, auto_markup=False,
                       on_group=lambda i, r: emitted.append(r))
        if persistent:
            options.update(partial_dir=self.root / tag, group_keys=[(1, 0)],
                           previous_parts=lambda rows, rate: {i: pieces[i] for i, _, _ in rows})
        with patch.dict("os.environ", NOVEL_TTS_SHARED_POOL=flag),                 patch.object(synth, "_engine_for", return_value=engine),                 patch.object(synth.paths, "tmp_dir", return_value=self.root),                 patch.object(synth.quality, "check_audio", return_value=synth.quality.QualityReport()),                 patch.object(synth, "_slow_rate", return_value=None):
            stats = synth.synthesize_groups_streaming(**options)
        self.assertFalse(stats["stopped"])
        self.assertEqual(len(emitted), 1)
        return emitted[0], pieces

    def test_opt_in_preserves_audio_and_integer_offsets(self):
        import numpy as np
        disabled, _ = self.run_group("0", (0.2, -0.4), "off")
        enabled, pieces = self.run_group("1", (0.2, -0.4), "on")
        self.assertIsNone(disabled.pool_pcm)
        self.assertIsNone(disabled.pool_gain)
        self.assertEqual(enabled.pool_pcm.dtype, np.float32)
        self.assertEqual(len(enabled.audio), len(enabled.pool_pcm))
        np.testing.assert_array_equal(enabled.audio, disabled.audio)
        self.assertEqual(enabled.segments, disabled.segments)
        self.assertEqual(enabled.reusable_parts, disabled.reusable_parts)
        for part, piece in zip(enabled.reusable_parts, pieces):
            start, count = part["start"], part["count"]
            expected = np.rint(piece * 32767.0).astype("<i2").astype(np.float32) / 32767.0
            self.assertEqual(count, len(piece))
            np.testing.assert_array_equal(enabled.pool_pcm[start:start+count], expected)
        peak = np.max(np.abs(enabled.pool_pcm))
        self.assertAlmostEqual(enabled.pool_gain, 10.0 ** (-3.0 / 20.0) / peak)
        np.testing.assert_array_equal(enabled.pool_pcm * enabled.pool_gain, enabled.audio)

    def test_silence_and_nonpersistent(self):
        import numpy as np
        silent, _ = self.run_group("1", (0.0, 0.0), "silent")
        self.assertEqual(silent.pool_gain, 1.0)
        self.assertEqual(len(silent.pool_pcm), 300)
        np.testing.assert_array_equal(silent.pool_pcm, silent.audio)
        transient, _ = self.run_group("1", (0.2, -0.4), "transient", persistent=False)
        self.assertIsNone(transient.pool_pcm)
        self.assertIsNone(transient.pool_gain)


if __name__ == "__main__":
    unittest.main()
