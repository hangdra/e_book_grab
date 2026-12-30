"""Safe corpus-index projection tests; never use the application's actual data."""
from pathlib import Path
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from synthesis.src.novel_tts.services import corpus_manifest_pins as pins


class ManifestPinsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "synthesis" / "readaloud" / "asset-pool"
        self.root.mkdir(parents=True)
        self.reader = self.base / "reader"
        self.reader.mkdir()
        self.a, self.b, self.c, self.d, self.e, self.f = (x * 64 for x in "abcdef")

    def write(self, path, doc):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc), encoding="utf8")
        return path

    def manifest(self, path, *ids, **kw):
        return self.write(path, dict(storage_kind="pool_manifest_v1",
                                     pool={"parts": [{"asset_id": a} for a in ids]},
                                     **kw))

    def collect(self, ids=None, **kw):
        return pins.collect(self.root, ids, reader_root=self.reader, **kw)

    def test_ownerless_and_wrong_owner_generation_pins_all_book_roots(self):
        external = self.base / "external.readaloud"
        current = self.reader / "readaloud" / "current.readaloud"
        previous = self.base / "previous.readaloud"
        legacy = self.reader / "readaloud" / "old.readaloud"
        self.manifest(external / "voices" / "v1" / "chapters" / "000001-001.json", self.a)
        self.manifest(current / "c0001-002.json", self.b, pool_owner="bad", pool_generation="old")
        self.manifest(previous / "c0002-003.json", self.c)
        self.manifest(legacy / "voices" / "v1" / "c0004-000.json", self.d)
        self.manifest(self.root.parent / "reuse-history" / "h" / "v" / "chapters" / "000001-000.json", self.e)
        self.manifest(self.root.parent.parent / "novels" / "unregistered.readaloud" / "000001-000.json", self.f)
        self.write(self.root.parent / "books.json", {"books": {"id": {"dir": str(external)}}})
        self.write(self.reader / "library.json", {"books": [{"audio_dir": "readaloud/current.readaloud",
                        "previous_audio_dirs": [str(previous)]}],
                        "legacy_audio_views": [{"audio_dir": str(legacy)}]})
        expected = {self.a, self.b, self.c, self.d, self.e, self.f}
        self.assertEqual(self.collect(fresh=True), expected)
        self.assertEqual(self.collect({self.b, self.d, "0"*64}), {self.b, self.d})

    def test_no_read_body_audio_or_pool_blobs(self):
        folder = self.root.parent / "bk_example" / "voices" / "v" / "chapters"
        self.manifest(folder / "000001-001.json", self.a)
        (folder / "book.json").write_bytes(b"not valid JSON, should never be read")
        (folder / "000001-001.opus").write_bytes(b"not audio, should never be read")
        (self.root / "000001-001.json").write_bytes(b"not a book manifest")
        self.assertEqual(self.collect(), {self.a})

    def test_invalid_chunk_refuses_even_empty_candidate_set(self):
        folder = self.reader / "readaloud" / "book.readaloud"
        self.manifest(folder / "c0000-000.json", self.a)
        (folder / "c0001-000.json").write_bytes(b"broken")
        with self.assertRaises(ValueError):
            self.collect(set())

    def test_partial_or_malformed_recipe_refuses(self):
        folder = self.root.parent / "book"
        p = self.write(folder / "000000-000.json", {"storage_kind": "pool_manifest_v1", "pool": {"parts": []}})
        with self.assertRaises(ValueError):
            self.collect()
        self.manifest(p, "not_valid_id")
        with self.assertRaises(ValueError):
            self.collect()

    def test_caches_recheck_file_replacement_and_roots(self):
        folder = self.reader / "readaloud" / "book.readaloud"
        p = self.manifest(folder / "c0000-000.json", self.a)
        self.assertEqual(self.collect(), {self.a})
        self.assertEqual(self.collect(), {self.a})
        q = self.manifest(folder / "temporary.json", self.b)
        os.replace(q, p)
        self.manifest(folder / "c0001-001.json", self.c)
        self.assertEqual(self.collect(), {self.b, self.c})

    def test_warm_projection_reparses_only_changed_manifest(self):
        folder = self.root.parent / "book" / "voices" / "v" / "chapters"
        files = [self.manifest(folder / f"000001-{i:03}.json", self.a) for i in range(200)]
        self.collect(fresh=True, parallel=True)
        with patch.object(pins, "_ids", wraps=pins._ids) as parser:
            self.assertEqual(self.collect(), {self.a})
            self.assertEqual(parser.call_count, 0)
            replacement = self.manifest(folder / "replace.tmp", self.b)
            os.replace(replacement, files[2])
            self.assertEqual(self.collect(), {self.a, self.b})
            self.assertEqual(parser.call_count, 1)
        self.assertLessEqual(pins.cache_info()["packed_id_bytes"], pins._MAX_CACHED_IDS * 32)
        self.assertTrue(all(isinstance(key, bytes) and len(key) == 32 and len(value[0]) == 32
                            for key, value in pins._CACHE.items()))

    def test_busy_before_scan_defers_without_reading(self):
        with patch.object(pins, "_manifest_paths") as paths:
            with self.assertRaises(RuntimeError):
                self.collect(allowed=lambda: False)
            paths.assert_not_called()

    def test_changed_after_read_refuses(self):
        p = self.manifest(self.root.parent / "book" / "000000-000.json", self.a)
        original = pins._project
        def race(path, tracked, fresh):
            result = original(path, tracked, fresh)
            self.manifest(p, self.b, self.c)
            return result
        with patch.object(pins, "_project", side_effect=race):
            with self.assertRaises(RuntimeError):
                self.collect(fresh=True)

    def test_history_part_index_exact_outside_registration_pin(self):
        p = self.manifest(self.base / "historical.readaloud" / "c0000-000.json", self.a)
        index = self.root.parent.parent / "cache" / "reader-sentence-parts.sqlite3"
        index.parent.mkdir()
        conn = sqlite3.connect(index)
        with conn:
            conn.execute("CREATE TABLE manifests(path TEXT)")
            conn.execute("INSERT INTO manifests VALUES (?)", (str(p),))
        conn.close()
        self.assertEqual(self.collect(), {self.a})

    def test_unknown_external_registration_is_not_recursed(self):
        arbitrary = self.base / "arbitrary"
        arbitrary.mkdir()
        self.write(self.root.parent / "books.json", {"books": {"id": {"dir": str(arbitrary)}}})
        with self.assertRaises(ValueError):
            self.collect()

    def test_legacy_named_asset_pool_recipe(self):
        self.write(self.root.parent / "book" / "000000-000.json",
                   {"storage_kind": "asset_pool", "asset_recipe": {"parts": [{"asset_id": self.a}]}})
        self.assertEqual(self.collect(), {self.a})

    def test_custom_reader_root_must_be_explicit(self):
        r = self.base / "custom" / "readaloud" / "asset-pool"
        r.mkdir(parents=True)
        with patch.dict(os.environ, {"EBOOK_TTS_DATA_DIR": str(r.parent.parent)}, clear=True):
            with self.assertRaises(ValueError):
                pins.collect(r)
            self.assertEqual(pins.collect(r, reader_root=self.reader), set())


if __name__ == "__main__":
    unittest.main()

