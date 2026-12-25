import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class MigrationPlannerTest(unittest.TestCase):
    def test_representatives_timeline_and_read_only_sources(self):
        import numpy as np
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = str(Path(__file__).resolve().parents[1] / "synthesis" / "src")
            with patch.object(sys, "path", [src,*sys.path]):
                from novel_tts.platform import audio
                from novel_tts.services.pool_migration import MigrationPlanner
                rate = 24000
                key = hashlib.sha256(b"complete configured sentence key").hexdigest()
                parts, segs, chunks = [], [], []
                cursor = 0
                # More than four different existing PCM recordings; the fifth
                # and later variants are mapped to nearest-duration reps.
                for i in range(16):
                    pcm = np.full(24000+i*113, (i+1)/64, np.float32)
                    gap = np.full(24, .015625, np.float32) if i == 7 else np.zeros(24, np.float32)
                    chunks.append(gap)
                    cursor += len(gap)
                    parts.append(dict(key=key,start=cursor,count=len(pcm)))
                    segs.append(dict(index=i,part_index=0,part_count=1,text="same",
                                     start_ms=round(cursor*1000/rate),
                                     duration_ms=round(len(pcm)*1000/rate),
                                     pause_after_ms=20))
                    chunks.append(pcm)
                    cursor += len(pcm)
                ap = root / "old.wav"
                audio.save_wav(ap,np.concatenate(chunks),rate)
                mp = root / "old.json"
                old = dict(sample_rate=rate,bytes=ap.stat().st_size,format="wav",bitrate=0,
                           duration_ms=round(cursor*1000/rate),segments=segs,reusable_parts=parts)
                mp.write_text(json.dumps(old),encoding="utf8")
                original = ap.read_bytes(), mp.read_bytes()
                planner = MigrationPlanner(root/"scratch")
                result = planner.plan_block(mp,ap)
                self.assertTrue(result["accepted"],result)
                self.assertGreater(result["net_savings_bytes"],0)
                self.assertEqual(result["replaced_occurrences"],12)
                new = result["new_manifest"]
                self.assertEqual(len(new["segments"]),16)
                self.assertEqual([s["index"] for s in new["segments"]],list(range(16)))
                self.assertTrue(all(s["pause_after_ms"]==20 for s in new["segments"]))
                self.assertEqual(len({p["asset_id"] for p in result["recipe"]["parts"] if p["key"]}),4)
                self.assertTrue(any(not p["key"] for p in result["recipe"]["parts"]))
                decoded = planner.pool.read(result["recipe"])
                self.assertEqual(new["duration_ms"],round(len(decoded)*1000/rate))
                for part,seg in zip(new["reusable_parts"],new["segments"]):
                    self.assertEqual(seg["start_ms"],round(part["start"]*1000/rate))
                    self.assertEqual(seg["duration_ms"],round(part["count"]*1000/rate))
                self.assertEqual((ap.read_bytes(),mp.read_bytes()),original)
                # Unalignable metadata is never guessed or changed.
                bad = root / "bad.json"
                bad.write_text(json.dumps(dict(old,segments=[])),encoding="utf8")
                self.assertFalse(planner.plan_block(bad,ap)["accepted"])
                self.assertEqual((ap.read_bytes(),mp.read_bytes()),original)
