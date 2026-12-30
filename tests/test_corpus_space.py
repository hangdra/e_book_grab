"""Temporary metadata-only corpus fixtures; no real user data/service."""
import hashlib
import json
import os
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


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


class MockLibrary:
    def __init__(self):
        self._BOOK_REGISTRATION_LOCK=threading.RLock()
        self._POOL_MIGRATION_LOCK=threading.RLock()
        self._POOL_AUDIO_READ_LOCK=threading.RLock()
        self._POOL_MIGRATION_ACTIVE=False
        self._POOL_AUDIO_LEASES={}
        self.slot=threading.Lock()
    def generation_busy(self):return self.slot.locked()
    def try_acquire_generation_slot(self):return self.slot.acquire(False)
    def release_generation_slot(self):self.slot.release()


class MockWindows:
    def __init__(self):
        self.cv=threading.RLock()
        self.windows={}
        self.tasks={}
    def _purge(self, now):pass


class CorpusSpaceTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys,"path",[SRC,*sys.path]))
        from novel_tts.services import corpus_space, corpus_activity
        from novel_tts.services.asset_pool import AssetPool
        self.s,self.a=corpus_space,corpus_activity
        self.tmp=self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ,{"EBOOK_DATA_DIR":self.tmp,"NOVEL_TTS_NOVELS_DIR":""}))
        self.root=Path(self.tmp)/"synthesis"/"readaloud"/"asset-pool"
        self.pool=AssetPool(self.root)
        self.lib=MockLibrary()
        self.windows=MockWindows()
        self.enterContext(patch.object(self.s,"snapshot",self.s.Snapshot(reader=lambda _:self.s._zero())))
        self.live=self.root/"live-recipes.sqlite3"
        with closing(sqlite3.connect(self.live)) as db,db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE live_recipes(key TEXT PRIMARY KEY,owner TEXT NOT NULL,generation TEXT NOT NULL,payload TEXT NOT NULL,accessed REAL NOT NULL,retiring INTEGER NOT NULL DEFAULT 0)")
        self.addCleanup(self.s._previews.clear)

    def pack(self,name,amount,assets=None):
        pk=sha("p"+name); ids=[sha("a"+v) for v in (assets or [name])]
        with self.pool._tx() as db:
            db.execute("INSERT INTO packs VALUES(?,?,?,?,?,?,?)",(pk,b"x"*amount,24000,len(ids),"opus",24000,amount))
            for i,ai in enumerate(ids):
                db.execute("INSERT INTO assets VALUES(?,?,?,?,?,?,?)",(ai,pk,i,1,ai,ai,ai))
                db.execute("INSERT INTO keys VALUES(?,?,?)",(0,"reuse:"+ai,ai))
        return pk,ids

    def live_recipe(self,name,ids,*,malformed=False):
        key=sha("l"+name); own="live-"+key
        recipe={"version":1,"sample_rate":24000,"count":len(ids),"gain":1,
                "format":"opus","bitrate":24000,
                "parts":[{"asset_id":ai,"start":i,"count":1} for i,ai in enumerate(ids)]}
        gen=self.s._digest(recipe)
        with self.pool._tx() as db:
            db.executemany("INSERT INTO refs VALUES(?,?,?,?)",[(own,gen,i,a) for i,a in enumerate(ids)])
        if malformed:
            recipe["count"]+=1
        with closing(sqlite3.connect(self.live)) as db,db:
            db.execute("INSERT INTO live_recipes VALUES(?,?,?,?,?,0)",
                       (key,own,gen,json.dumps({"recipe":recipe}),1234))
        return key,own,gen

    def bookref(self,asset,name="historical"):
        with self.pool._tx() as db:
            db.execute("INSERT INTO refs VALUES(?,?,?,?)",(sha(name),"book-generation",0,asset))

    def test_exact_bytes_mixed_pack_dedupe_and_associations(self):
        # 6 packs, 7 assets. The mixed pack has one book-owned and one
        # orphaned asset; its BLOB is charged to neither reclaimable byte total.
        _,old=self.pack("old",100);self.bookref(old[0])
        _,live=self.pack("live",11);self.live_recipe("one",live);self.live_recipe("two",live)
        _,shared=self.pack("shared",39);self.bookref(shared[0],"other");self.live_recipe("shared",shared)
        _,mixed=self.pack("mixed",37,["mixed-book","mixed-empty"]);self.bookref(mixed[0],"mixed")
        _,empty=self.pack("empty",7)
        _,pending=self.pack("pending",13)
        scope=str(self.root.parent/"live-pending"/sha("pending-key")/"0")
        with self.pool._tx() as db:
            db.execute("INSERT INTO pending_chunks VALUES('a','b',?,0,0,'h','k',24000,'opus',24000)",(scope,))
            db.execute("INSERT INTO pending_parts VALUES('a','b',0,0,?,'k','r',0,0,1,1)",(pending[0],))
        s=self.s.read_counts(self.root)
        self.assertEqual(s["total"],dict(assets=7,packs=6,bytes=207))
        self.assertEqual(s["unindexed"],dict(assets=4,packs=3,bytes=31))
        self.assertEqual(s["protected"],dict(assets=1,packs=1,bytes=13))
        expected=dict(assets=3,packs=2,bytes=18,live_recipes=3,live_refs=3,keys=3,retained_shared_assets=1)
        self.assertEqual(s["deletable"],expected)
        p=self.s.preview(self.root,self.lib,self.windows)
        self.assertEqual({k:p[k] for k in expected},expected)
        self.assertEqual(self.s.cleanup(self.root,self.lib,self.windows,p["token"]),expected)
        with closing(sqlite3.connect(self.pool.db_path)) as db:
            self.assertEqual({x[0] for x in db.execute("SELECT id FROM assets")},{old[0],shared[0],mixed[0],pending[0]})
            self.assertEqual(db.execute("SELECT count(*) FROM refs").fetchone()[0],3)
            self.assertEqual(db.execute("SELECT count(*) FROM pending_parts").fetchone()[0],1)
        with closing(sqlite3.connect(self.live)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM live_recipes").fetchone()[0],0)
        self.assertEqual(self.s.read_counts(self.root)["total"]["bytes"],189)
        with self.assertRaises(self.a.Busy):self.s.cleanup(self.root,self.lib,self.windows,p["token"])

    def test_all_ownership_pins_and_bad_live_preserved(self):
        _,bad=self.pack("bad",12);self.live_recipe("bad",bad,malformed=True)
        _,staged=self.pack("staged",17)
        _,a=self.pack("approval",19)
        _,q=self.pack("regen",23)
        _,sense=self.pack("sense",29)
        pk,shard=self.pack("shard",31,["shard-a","shard-b"])
        _,true_empty=self.pack("empty2",7)
        with self.pool._tx() as db:
            db.execute("INSERT INTO staged VALUES('token',?)",(staged[0],))
            db.execute("INSERT INTO quality_approvals VALUES('issue','t','o','g',0,0,?,'now','{}')",(a[0],))
            db.execute("INSERT INTO quality_regenerations(token,nonce,state,expected_asset,requested_at,updated_at) VALUES('t','n','queued',?,'now','now')",(q[0],))
            db.execute("INSERT INTO sense_checks(token,asset) VALUES('t',?)",(sense[0],))
            db.execute("CREATE TABLE external_shard_pins(owner TEXT,pack TEXT REFERENCES packs(id),PRIMARY KEY(owner,pack))")
            db.execute("INSERT INTO external_shard_pins VALUES('direct:mount',?)",(pk,))
        p=self.s.preview(self.root,self.lib,self.windows)
        self.assertEqual((p["assets"],p["packs"],p["bytes"],p["live_recipes"]),(1,1,7,0))
        self.s.cleanup(self.root,self.lib,self.windows,p["token"])
        self.assertEqual(self.s.read_counts(self.root)["total"]["bytes"],131)
        with closing(sqlite3.connect(self.live)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM live_recipes").fetchone()[0],1)

    def test_changed_reference_and_expiry_reject_without_partial_delete(self):
        _,x=self.pack("x",14);self.live_recipe("x",x)
        _,y=self.pack("y",20)
        p=self.s.preview(self.root,self.lib,self.windows)
        self.bookref(x[0])
        with self.assertRaises(self.a.Busy):self.s.cleanup(self.root,self.lib,self.windows,p["token"])
        self.assertEqual(self.s.read_counts(self.root)["total"]["bytes"],34)
        p=self.s.preview(self.root,self.lib,self.windows)
        with patch.object(self.s.time,"time",return_value=time.time()+360):
            with self.assertRaises(self.a.Busy):self.s.cleanup(self.root,self.lib,self.windows,p["token"])
        self.assertEqual(self.s.read_counts(self.root)["total"]["bytes"],34)

    def test_busy_protects_cancelled_downloadable_windows_and_work(self):
        _,x=self.pack("x",14)
        self.windows.windows["cancelled"]=object()
        with self.assertRaises(self.a.Busy):self.s.preview(self.root,self.lib,self.windows)
        self.windows.windows.clear()
        for kind in ("audio","gen","lease"):
            p=self.s.preview(self.root,self.lib,self.windows)
            if kind=="audio":
                with self.a.operation():
                    with self.assertRaises(self.a.Busy):self.s.cleanup(self.root,self.lib,self.windows,p["token"])
            elif kind=="gen":
                self.lib.slot.acquire()
                try:
                    with self.assertRaises(self.a.Busy):self.s.cleanup(self.root,self.lib,self.windows,p["token"])
                finally:self.lib.slot.release()
            else:
                self.lib._POOL_AUDIO_LEASES["file"]=1
                try:
                    with self.assertRaises(self.a.Busy):self.s.cleanup(self.root,self.lib,self.windows,p["token"])
                finally:self.lib._POOL_AUDIO_LEASES.clear()
        self.assertEqual(self.s.read_counts(self.root)["total"]["bytes"],14)
        with self.a.maintenance():
            with self.assertRaises(self.a.Busy):
                with self.a.operation():pass

    def test_rollback_on_delete_trigger_and_unknown_schema(self):
        _,x=self.pack("x",14);self.live_recipe("x",x)
        p=self.s.preview(self.root,self.lib,self.windows)
        with self.pool._tx() as db:
            db.execute("CREATE TRIGGER reject_cleanup BEFORE DELETE ON packs BEGIN SELECT RAISE(ABORT,'test rollback'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.s.cleanup(self.root,self.lib,self.windows,p["token"])
        s=self.s.read_counts(self.root)
        self.assertEqual(s["deletable"]["live_refs"],1)
        self.assertEqual(s["total"]["bytes"],14)
        with self.pool._tx() as db:db.execute("CREATE TABLE future_owner(asset TEXT)")
        with self.assertRaises(ValueError):self.s.preview(self.root,self.lib,self.windows)

    def test_ownerless_manifest_and_new_file_pins_are_protected(self):
        _,existing=self.pack("ownerless",14)
        _,new=self.pack("later",23)
        corpus=Path(self.tmp)/"reader"/"readaloud"/"legacy-book"
        corpus.mkdir(parents=True)
        def manifest(path,aid):
            path.write_text(json.dumps({"storage_kind":"pool_manifest_v1",
                "pool":{"version":1,"parts":[{"asset_id":aid}]}}),encoding="utf-8")
        manifest(corpus/"c0-0.json",existing[0])
        p=self.s.preview(self.root,self.lib,self.windows)
        self.assertEqual((p["assets"],p["bytes"]),(1,23))
        manifest(corpus/"c0-1.json",new[0])
        with self.assertRaises(self.a.Busy):
            self.s.cleanup(self.root,self.lib,self.windows,p["token"])
        self.assertEqual(self.s.read_counts(self.root)["total"]["bytes"],37)
        self.assertEqual(self.s.read_counts(self.root)["unindexed"]["assets"],0)
        self.assertIsNone(self.s.preview(self.root,self.lib,self.windows)["token"])

    def test_corrupt_manifest_blocks_cleanup(self):
        _,x=self.pack("orphan",12)
        p=self.s.preview(self.root,self.lib,self.windows)
        corpus=self.root.parent/"historical-book"
        corpus.mkdir()
        (corpus/"c0-0.json").write_text("{broken",encoding="utf8")
        with self.assertRaises(ValueError):
            self.s.cleanup(self.root,self.lib,self.windows,p["token"])
        with closing(sqlite3.connect(self.pool.db_path)) as db:
            self.assertEqual(db.execute("SELECT sum(bytes) FROM packs").fetchone()[0],12)

    def test_conflicting_audit_is_rejected_without_second_scan(self):
        _,x=self.pack("audit",8)
        token=self.s.preview(self.root,self.lib,self.windows)["token"]
        with self.s._audit():
            with self.assertRaises(self.a.Busy):self.s.preview(self.root,self.lib,self.windows)
            with self.assertRaises(self.a.Busy):self.s.cleanup(self.root,self.lib,self.windows,token)
        self.assertEqual(self.s.read_counts(self.root)["total"]["bytes"],8)

    def test_cache_background_single_flight_and_force(self):
        gate=threading.Event();calls=[]
        def read(root):
            calls.append(root)
            if not gate.wait(3):raise RuntimeError("test")
            return {"total":{"bytes":len(calls)}}
        c=self.s.Snapshot(reader=read,ttl=600)
        blocked=c.get(self.root,auto_refresh=False)
        self.assertEqual(blocked["state"],"empty")
        self.assertTrue(blocked["deferred"])
        self.assertEqual(calls,[])
        self.assertEqual(c.get(self.root)["state"],"refreshing")
        for _ in range(20):self.assertEqual(c.get(self.root,force=True)["state"],"refreshing")
        gate.set()
        for _ in range(200):
            out=c.get(self.root)
            if out["state"]=="ready":break
            time.sleep(.005)
        self.assertEqual(out["stats"]["total"]["bytes"],1)
        for _ in range(20):self.assertEqual(c.get(self.root)["state"],"ready")
        self.assertEqual(len(calls),1)
        gate.clear();c.get(self.root,force=True)
        self.assertEqual(c.get(self.root)["stats"]["total"]["bytes"],1)
        gate.set()
        for _ in range(200):
            out=c.get(self.root)
            if out["state"]=="ready":break
            time.sleep(.005)
        self.assertEqual(out["stats"]["total"]["bytes"],2)
        self.assertEqual(len(calls),2)


if __name__=="__main__":unittest.main()
