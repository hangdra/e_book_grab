import sys
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch


@unittest.skipUnless(find_spec("numpy") and find_spec("soundfile"), "optional synthesis deps")
class AssetPoolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        src = str(Path(__file__).resolve().parents[1] / "synthesis" / "src")
        self.enterContext(patch.object(sys, "path", [src, *sys.path]))
        from novel_tts.services.asset_pool import AssetPool, materialize_manifest
        from novel_tts.platform import audio
        self.pool = AssetPool(self.root / "pool")
        self.materialize = materialize_manifest
        self.audio = audio

    def test_wav_exact_dedup_refs_and_gc(self):
        import numpy as np
        x = np.arange(-1000, 1000, dtype=np.float32) / 32768
        pcm = np.concatenate([x, np.zeros(32, dtype=np.float32), x, np.zeros(8, dtype=np.float32)])
        parts = [dict(start=0, count=len(x), key="k", reuse_key="r", variant_slot=0),
                 dict(start=len(x)+32, count=len(x), key="k", reuse_key="r", variant_slot=0)]
        one = self.pool.prepare(pcm, 24000, parts, 0.5, "wav")
        self.assertEqual(one["parts"][0]["asset_id"], one["parts"][1]["asset_id"])
        self.assertTrue(self.pool.validate(one))
        self.assertEqual(self.pool.gc(False)["packs"], 0)  # unpublished stage pin
        self.pool.publish("A", "1", one)
        two = self.pool.prepare(pcm, 24000, parts, 1.0, "wav")
        self.pool.publish("B", "1", two)
        self.assertEqual(self.pool.stats()["assets"], 1)
        self.assertEqual(self.pool.stats()["packs"], 1)
        self.assertEqual(self.pool.stats()["references"], 4)
        np.testing.assert_array_equal(self.pool.read(one), pcm * 0.5)
        np.testing.assert_array_equal(self.pool.read(two), pcm)
        np.testing.assert_array_equal(self.pool.lookup([(0, 0, "k")], 24000)[0], x)
        np.testing.assert_array_equal(self.pool.lookup([(0, 0, "r")], 24000, True)[0], x)
        self.assertTrue(self.pool.exists(self.pool.root))
        self.assertFalse(self.pool.exists(self.root / "absent"))
        path = self.materialize({"storage_kind":"pool_manifest_v1", "pool":one},
                                self.root / "output.wav", self.pool.root)
        self.assertEqual(self.audio.load_wav(path)[1], 24000)
        self.pool.release("A")
        self.assertEqual(self.pool.gc(False)["packs"], 0)
        np.testing.assert_array_equal(self.pool.read(two), pcm)
        self.pool.release("B")
        self.assertEqual(self.pool.gc()["packs"], 1)
        self.assertEqual(self.pool.stats()["packs"], 1)
        self.assertEqual(self.pool.gc(False)["packs"], 1)
        self.assertEqual(self.pool.stats()["packs"], 0)
        self.assertFalse(self.pool.validate(two))

    def test_bounded_decode_lru_and_gc(self):
        import numpy as np
        from novel_tts.services.asset_pool import AssetPool
        pool = AssetPool(self.root / "lru", cache_bytes=400)
        x = np.ones(100, dtype=np.float32) * 0.25
        r1 = pool.prepare(x, 24000, [dict(start=0,count=100,key="a")], fmt="wav")
        r2 = pool.prepare(x * 0.5, 24000, [dict(start=0,count=100,key="b")], fmt="wav")
        pool.publish("A", "1", r1)
        pool.publish("B", "1", r2)
        with patch.object(pool, "_decode", wraps=pool._decode) as decode:
            first = pool.lookup([(0, 0, "a")], 24000)[0]
            first[:] = 0  # returned PCM must not mutate the cached immutable array
            np.testing.assert_array_equal(pool.lookup([(0, 0, "a")], 24000)[0], x)
            self.assertEqual(decode.call_count, 1)
            pool.read(r2)
            pool.read(r1)
            self.assertEqual(decode.call_count, 3)  # B evicted A, so A decoded once again
            pool.release("A")
            pool.gc(False)
            self.assertEqual(pool.lookup([(0, 0, "a")], 24000), {})
            with self.assertRaises(ValueError):
                pool.read(r1)
            self.assertLessEqual(pool._pcm_cache_bytes, 400)

    def test_stats_read_only_under_writer(self):
        import numpy as np
        import sqlite3
        x = np.ones(100, dtype=np.float32) * 0.25
        recipe = self.pool.prepare(np.concatenate([x,x]), 24000,
            [dict(start=0,count=100),dict(start=100,count=100)], fmt="wav")
        self.pool.publish("A", "1", recipe)
        orphan = self.pool.prepare(x * 0.5, 24000, [dict(start=0,count=100)], fmt="wav")
        self.pool.discard(orphan)
        # An active writer must not block stats on the last committed snapshot.
        writer = sqlite3.connect(self.pool.db_path, timeout=1)
        try:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("DELETE FROM refs")  # uncommitted: reader must still see both
            stats = self.pool.stats()
        finally:
            writer.rollback()
            writer.close()
        self.assertEqual(stats["references"], 2)
        self.assertEqual(stats["reclaimable_assets"], 1)
        self.assertGreater(stats["reclaimable_bytes"], 0)
        self.assertEqual(stats["logical_reference_bytes"], 2 * stats["unique_referenced_bytes"])
        self.assertEqual(stats["saved_reference_bytes"], stats["unique_referenced_bytes"])
        self.assertEqual(stats["unique_blob_bytes"], stats["unique_referenced_bytes"] + stats["reclaimable_bytes"])
        self.assertGreaterEqual(stats["db_physical_bytes"], stats["unique_blob_bytes"])

    def test_gap_and_generation_guard(self):
        import numpy as np
        x = np.ones(100, dtype=np.float32) * 0.25
        with self.assertRaises(ValueError):
            self.pool.prepare(x, 24000, [{"start":1,"count":99}], fmt="wav")
        one = self.pool.prepare(x, 24000, [{"start":0,"count":100}], fmt="wav")
        self.pool.publish("A", 1, one)
        two = self.pool.prepare(x * 0.5, 24000, [{"start":0,"count":100}], fmt="wav")
        with self.assertRaises(ValueError):
            self.pool.publish("A", 1, two)
        self.pool.publish("A", 2, two)
        self.pool.release("A", 1)
        self.assertEqual(self.pool.gc(False)["packs"], 1)
        np.testing.assert_array_equal(self.pool.read(two), x * 0.5)
        staged = self.pool.prepare(x, 24000, [{"start":0,"count":100}], fmt="wav")
        self.pool.discard(staged)
        self.assertEqual(self.pool.gc(False)["packs"], 1)

    def test_native_opus_import_bit_exact_and_slice_refs(self):
        import copy
        import hashlib
        import numpy as np
        if not self.audio.ffmpeg_available():
            self.skipTest("ffmpeg unavailable")
        rng = np.random.default_rng(9)
        pcm = rng.integers(-1000, 1000, 6631).astype(np.float32) / 32768
        old = self.root / "old.ogg"
        self.audio.save_encoded(old, pcm, 24000, "opus", 24000)
        original = old.read_bytes()
        decoded_path = self.audio.transcode_to_wav(old, self.root / "decoded.wav", 24000)
        decoded, sr = self.audio.load_wav(decoded_path)
        manifest = dict(sample_rate=sr, bytes=len(original), format="opus", bitrate=24000,
            duration_ms=round(len(decoded)*1000/sr),
            reusable_parts=[dict(start=10,count=3000,key="a"),dict(start=3020,count=3500,key="b")])
        recipe = self.pool.import_legacy(manifest,old)
        self.pool.publish("old","1",recipe)
        self.assertTrue(self.pool.validate(recipe))
        self.assertEqual(self.pool.stats()["packs"],1)
        self.assertEqual(self.pool.stats()["logical_reference_bytes"],len(original))
        np.testing.assert_array_equal(self.pool.read(recipe),decoded)
        self.assertEqual(self.pool.read_native(recipe,"opus"),original)
        self.assertIsNone(self.pool.read_native(recipe,"wav"))
        exported = self.materialize({"storage_kind":"pool_manifest_v1","pool":recipe},
                                     self.root/"native.ogg",self.pool.root,fmt="opus")
        self.assertEqual(hashlib.sha256(exported.read_bytes()).digest(),hashlib.sha256(original).digest())
        wav = self.materialize({"storage_kind":"pool_manifest_v1","pool":recipe},
                                self.root/"native.wav",self.pool.root)
        np.testing.assert_array_equal(self.audio.load_wav(wav)[0],decoded)
        forged = copy.deepcopy(recipe)
        forged["gain"] = 0.5
        with self.assertRaises(ValueError):
            self.pool.read_native(forged,"opus")
        # A new book references only one original slice, without encoding.
        piece = self.pool.lookup([(0,0,"a")],sr)[0]
        newer = self.pool.prepare(piece,sr,[dict(start=0,count=len(piece),key="a")],
                                  fmt="opus",bitrate=24000)
        first = next(r for r in recipe["parts"] if r["key"]=="a")
        self.assertEqual(newer["parts"][0]["asset_id"],first["asset_id"])
        self.pool.publish("new","1",newer)
        self.pool.release("old")
        self.pool.gc(False)
        self.assertEqual(self.pool.stats()["packs"],1)
        np.testing.assert_array_equal(self.pool.read(newer),piece)
        self.pool.release("new")
        self.assertEqual(self.pool.gc(False)["packs"],1)
        self.assertEqual(old.read_bytes(),original)

    def test_opus_pack_duration_and_reuse(self):
        import numpy as np
        if not self.audio.ffmpeg_available():
            self.skipTest("ffmpeg unavailable")
        # Deterministic numerical PCM fixture, intentionally not music/speech.
        rng = np.random.default_rng(17)
        x = rng.integers(-1000, 1000, 2413).astype(np.float32) / 32768
        y = rng.integers(-1000, 1000, 3921).astype(np.float32) / 32768
        pcm = np.concatenate([x, y, x])
        parts = [dict(start=0,count=len(x),key="x"), dict(start=len(x),count=len(y),key="y"),
                 dict(start=len(x)+len(y),count=len(x),key="x")]
        import time, io
        from novel_tts.services import partials
        started = time.perf_counter()
        recipe = self.pool.prepare(pcm, 24000, parts, fmt="opus", bitrate=24000)
        print(f"Independent Opus encode+verify: {(time.perf_counter()-started)*1000:.1f} ms / 2 assets")
        self.pool.publish("opus", "1", recipe)
        self.assertEqual(len(self.pool.read(recipe)), len(pcm))
        self.assertEqual(self.pool.stats()["packs"], 2)
        self.assertEqual(self.pool.stats()["assets"], 2)
        self.assertEqual(recipe["parts"][0]["asset_id"], recipe["parts"][2]["asset_id"])
        decoded = self.pool.lookup([(0,0,"x")], 24000)[0]
        with io.BytesIO() as handle:
            offset, count = partials.append_part(handle, 0, 0, decoded)
            decoded = partials.read_part(handle, offset, count)
        second = self.pool.prepare(decoded, 24000, [dict(start=0,count=len(decoded),key="x")],
                                   fmt="opus", bitrate=24000)
        self.assertEqual(second["parts"][0]["asset_id"], recipe["parts"][0]["asset_id"])
        self.pool.publish("only-x", "1", second)
        self.pool.release("opus")
        report = self.pool.gc(False)
        self.assertEqual(report["assets"], 1)
        self.assertGreater(report["bytes"], 0)
        self.assertEqual(self.pool.stats()["assets"], 1)
        self.assertEqual(self.pool.stats()["packs"], 1)
        self.assertEqual(len(self.pool.read(second)), len(x))
