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
