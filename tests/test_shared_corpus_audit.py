import json
from pathlib import Path
import tempfile
import unittest

from scripts.audit_shared_corpus import audit, collect_roots, manifests


class SharedCorpusAuditTest(unittest.TestCase):
    def test_audit(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            synthesis = data / "synthesis"
            index = synthesis / "readaloud"
            root = synthesis / "novels" / "example.readaloud"
            chapters = root / "voices" / "v1" / "chapters"
            chapters.mkdir(parents=True)
            index.mkdir()
            (index / "books.json").write_text(json.dumps({"books": {"a": {"dir": str(root)}, "b": {"dir": str(root)}}}))
            for number in (1, 2):
                base = chapters / f"000000-{number:03d}"
                base.with_suffix(".ogg").write_bytes(bytes(100))
                base.with_suffix(".json").write_text(json.dumps({"bytes":100, "ext":"ogg", "sample_rate":10,
                    "duration_ms":1000, "count":1, "segments":[{"text":"secret"}],
                    "reusable_parts":[{"key":"a"*64, "reuse_key":"b"*64, "start":0, "count":10}]}))
            registered, found, archive = collect_roots(data)
            self.assertEqual(len(registered | found), 1)
            result = audit(manifests(registered | found))
            self.assertEqual(result["stats"]["audio_bytes"], 200)
            self.assertEqual(result["stats"]["indexed_refs"], 2)
            self.assertEqual(result["legacy"]["duplicate_refs"], 1)
            self.assertEqual(result["reuse"]["duplicate_seconds"], 1)
            self.assertEqual(result["reuse"]["duplicate_bytes_est"], 100)
            self.assertNotIn("secret", json.dumps(result))
            self.assertFalse(archive.exists())
