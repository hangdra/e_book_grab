import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch


class LegacyOccurrenceTest(unittest.TestCase):
    def test_migrate_existing_index_and_preserve_repeated_offsets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = str(Path(__file__).resolve().parents[1] / "synthesis" / "src")
            with patch.object(sys, "path", [src, *sys.path]):
                from novel_tts.services.reuse_index import PartIndex
                folder = root / "chapters"
                folder.mkdir()
                # Only index metadata is tested; no decoder or actual audio needed.
                audio = folder / "000001-000.ogg"
                audio.write_bytes(b"legacy audio fixture")
                metadata = folder / "000001-000.json"
                k = hashlib.sha256(b"config and text").hexdigest()
                metadata.write_text(json.dumps(dict(sample_rate=24000, bytes=audio.stat().st_size,
                    ext="ogg", reusable_parts=[dict(key=k,start=0,count=120),
                                              dict(key=k,start=240,count=140)])), encoding="utf8")
                original = (audio.read_bytes(), metadata.read_bytes())
                path = root / "old.sqlite3"
                index = PartIndex(path)
                index.refresh([folder])
                self.assertEqual(len(index.lookup([k], 24000)[k]), 1)
                # Simulate the exact old schema populated before upgrade.
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("DROP TABLE occurrences")
                    db.execute("DROP TABLE occurrence_scans")
                    self.assertEqual(db.execute("SELECT count(*) FROM parts").fetchone()[0], 1)
                index = PartIndex(path)
                self.assertEqual(len(index.lookup([k], 24000)[k]), 1)
                index.refresh([folder])
                rows = index.lookup_occurrences([k], 24000)[k]
                self.assertEqual([(r[3],r[4]) for r in rows], [(0,120),(240,140)])
                self.assertEqual(len(index.lookup_occurrences([k],24000,limit=1)[k]), 1)
                self.assertEqual(index.lookup_occurrences([k],16000), {})
                index.refresh([folder])
                self.assertEqual(index.lookup_occurrences([k],24000)[k], rows)
                self.assertEqual((audio.read_bytes(), metadata.read_bytes()), original)
                # Invalid source signatures invalidate both lookup paths.
                audio.write_bytes(b"changed")
                self.assertEqual(index.lookup_occurrences([k],24000), {})
                self.assertEqual(index.lookup([k],24000), {})
                index.refresh([folder])
                with closing(sqlite3.connect(path)) as db, db:
                    self.assertEqual(db.execute("SELECT count(*) FROM occurrences").fetchone()[0], 0)
