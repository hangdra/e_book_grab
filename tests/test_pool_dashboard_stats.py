"""No production data: exercise read-only counters, stale age, and single-flight refresh."""
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

SRC = str(Path(__file__).resolve().parents[1] / "synthesis" / "src")


class PoolDashboardStatsTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [SRC, *sys.path]))
        from novel_tts.services.pool_summary import DashboardSnapshot, read_counts
        self.cache, self.read = DashboardSnapshot, read_counts
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.tmp)

    def test_empty_does_not_create(self):
        root = self.root / "not-created"
        self.assertTrue(all(v == 0 for v in self.read(root).values()))
        self.assertFalse(root.exists())

    def test_summary_counts_and_concurrent_writer(self):
        from novel_tts.services.asset_pool import AssetPool
        pool = AssetPool(self.root)
        with closing(sqlite3.connect(pool.db_path)) as writer:
            for i in range(3):
                key = str(i)
                writer.execute("INSERT INTO packs VALUES (?,?,?,?,?,?,?)", (key,b"xx",24000,1,"opus",24000,2))
                writer.execute("INSERT INTO assets VALUES (?,?,0,1,?,?,?)",(key,key,key,key,key))
            writer.executemany("INSERT INTO refs VALUES ('o','g',?,?)", [(0,"0"),(1,"0"),(2,"1")])
            writer.execute("INSERT INTO pending_chunks VALUES ('a','b','s',0,0,'h','k',1,'opus',1)")
            writer.execute("INSERT INTO pending_parts VALUES ('a','b',0,0,'2','k','r',0,0,1,1)")
            writer.execute("INSERT INTO pending_slow VALUES ('a','b',0,0,42,2,0,1.2,'pending',0)")
            writer.commit()
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("DELETE FROM refs WHERE position=1")
            writer.execute("UPDATE pending_slow SET state='final', attempts=2")
            x = self.read(self.root)
            self.assertEqual(x["pending_soft_refs"],1) # only committed snapshot
            self.assertEqual([x[k] for k in ("packs","assets","bytes","references","pending_chunks","pending_refs")],[3,3,6,3,1,1])
            self.assertGreater(x["db_physical_bytes"],0)
            self.assertNotIn("reclaimable_bytes", x)
            self.assertNotIn("saved_reference_bytes", x)
            writer.commit()
            self.assertEqual(self.read(self.root)["references"], 2)
            self.assertEqual(self.read(self.root)["pending_soft_refs"],0)
            soft_plan=[r[3] for r in writer.execute("EXPLAIN QUERY PLAN SELECT count(*) FROM pending_slow WHERE state='pending'")]
            self.assertTrue(any("COVERING INDEX pending_slow_state" in item for item in soft_plan),soft_plan)
            plan = [r[3] for r in writer.execute("EXPLAIN QUERY PLAN SELECT count(*) FROM packs p WHERE EXISTS(SELECT 1 FROM assets a JOIN refs r ON r.asset=a.id WHERE a.pack=p.id)")]
            self.assertTrue(any("assets_pack_id" in v and "SEARCH" in v for v in plan))
            self.assertTrue(any("packs_bytes" in r[3] for r in writer.execute("EXPLAIN QUERY PLAN SELECT SUM(bytes) FROM packs")))
        full = pool.stats()
        self.assertEqual((full["reclaimable_packs"], full["unique_blob_bytes"],full["unique_referenced_bytes"],full["pending_only_bytes"]), (0,6,4,2))

    def test_legacy_summary_without_slow_table_stays_read_only(self):
        from novel_tts.services.asset_pool import AssetPool
        pool=AssetPool(self.root)
        with closing(sqlite3.connect(pool.db_path)) as db,db:
            db.execute("DROP TABLE pending_slow")
        self.assertEqual(self.read(self.root)["pending_soft_refs"],0)
        with closing(sqlite3.connect(pool.db_path)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='pending_slow'").fetchone())

    def test_reopen_migrates_without_touching_rows(self):
        from novel_tts.services.asset_pool import AssetPool
        pool = AssetPool(self.root)
        with closing(sqlite3.connect(pool.db_path)) as db:
            db.execute("DROP INDEX assets_pack_id")
            db.execute("DROP INDEX packs_bytes")
            db.execute("INSERT INTO packs VALUES ('k',x'ff',24000,1,'opus',24000,1)")
            db.commit()
        AssetPool(self.root); AssetPool(self.root)
        with closing(sqlite3.connect(pool.db_path)) as db:
            self.assertEqual(db.execute("SELECT blob FROM packs WHERE id='k'").fetchone()[0],b"\xff")
            self.assertEqual(db.execute("SELECT count(*) FROM sqlite_master WHERE name IN ('assets_pack_id','packs_bytes')").fetchone()[0],2)

    def _wait(self, cache, root, predicate):
        until = time.monotonic() + 2
        while time.monotonic() < until:
            result = cache.get(root)
            if predicate(result):
                return result
            time.sleep(.005)
        self.fail("snapshot worker did not reach requested state")

    def test_concurrent_cold_stale_failure_retry_and_root_isolation(self):
        calls, clock, error = [], [10.], [False]
        gate = threading.Event()
        started = threading.Event()
        def read(root):
            calls.append(root); started.set()
            if not gate.wait(2): raise RuntimeError("test gate timeout")
            if error[0]: raise OSError("test read failure")
            return {"assets":len(calls)}
        c = self.cache(read,ttl=30,retry=10,clock=lambda:clock[0])
        cold = c.get(self.root)
        self.assertTrue(started.wait(1))
        self.assertFalse(cold["available"])
        self.assertNotIn("assets", cold)
        threads = [threading.Thread(target=c.get,args=(self.root,)) for _ in range(24)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(len(calls),1)
        gate.set()
        fresh = self._wait(c,self.root,lambda r:r["available"])
        self.assertEqual(fresh["assets"],1)
        self.assertFalse(fresh["stale"])
        self.assertGreater(fresh["sampled_at"],0.)
        clock[0] += 31; gate.clear(); error[0] = True
        old = c.get(self.root)
        self.assertTrue(old["stale"] and old["refreshing"])
        self.assertEqual(old["sampled_at"],fresh["sampled_at"])
        with self.assertLogs("novel_tts.services.pool_summary",level="WARNING"):
            gate.set()
            failed = self._wait(c,self.root,lambda r:r["refresh_failed"])
        self.assertTrue(failed["available"] and failed["stale"])
        self.assertFalse(failed["refreshing"])
        self.assertEqual(len(calls),2)
        clock[0] += 11; error[0] = False
        self.assertTrue(c.get(self.root)["refreshing"])
        self.assertEqual(self._wait(c,self.root,lambda r:not r["stale"])["assets"],3)
        other = self.root / "other"
        self.assertFalse(c.get(other)["available"])
        new = self._wait(c,other,lambda r:r["available"])
        self.assertEqual(new["assets"],4)


if __name__ == "__main__":
    unittest.main()
