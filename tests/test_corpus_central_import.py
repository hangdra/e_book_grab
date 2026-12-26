"""ESC1 native INSERT SELECT receiver, real Opus, private TEMP only."""
from contextlib import closing
import hashlib
from importlib.util import find_spec
import json
from pathlib import Path
import secrets
import sqlite3
import unittest
from tests.test_corpus_central_stage_source import CentralStageSourceTest

@unittest.skipUnless(find_spec("numpy") and find_spec("soundfile"),"optional Opus fixture")
class CentralNativeImportTest(unittest.TestCase):
    def setUp(self):
        from novel_tts.services import corpus_central_import as imp,corpus_shard_store as s
        from novel_tts.services.asset_pool import AssetPool
        fx=CentralStageSourceTest("test_native_source_stage_tables_exact_known_and_signature");fx.setUp();self.addCleanup(fx.doCleanups)
        self.fx=fx;self.f=fx.f;self.stage=fx.stage;self.imp=imp;self.s=s;self.key=secrets.token_bytes(32)
        self.store=self.stage.StageStore(proof_key=self.key)
        self.addCleanup(lambda:[self.store.release(self.f.book,t) for t in list(self.store.packages)])
        self.pool=AssetPool(self.f.root/"native-receiver-pool")
        self.folders={0:self.f.root/"native-audio",1:self.f.root/"native-audio"};self.folders[0].mkdir()
        self.counter=0

    def stage_file(self,known=()):
        r=self.store.prepare(self.f.lib,self.f.book,dict(self.fx.payload,known_packs=list(known)))
        self.counter+=1;p=self.f.root/("stage-received-%d.sqlite3"%self.counter)
        lease=self.store.lease(self.f.book,r["package_id"])
        with p.open("wb") as out:
            for b in lease.chunks():out.write(b)
        self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(),r["sha256"])
        return r,p

    def contract(self,r):
        plans={}
        for c in r["selected"]:
            detail=self.f.lib.chapter_detail(self.f.book,c["chapter"],self.f.variant)
            rows={x["index"]:x for x in detail["chunks"]}
            plans[c["chapter"]]=dict(md5=c["md5"],local_chapter=c["chapter"],expected={i:rows[i] for i in c["chunks"]})
        return self.s.selection_contract("native-local",self.f.book,self.fx.fx.book_md5,"",self.f.variant,plans)

    def write(self,path,raw):path.write_bytes(raw)
    def receive(self,r,p,**kw):
        return self.imp.receive_file(self.pool,p,r,self.contract(r),self.folders,self.write,trusted_key=self.key,**kw)
    def meta(self):
        with closing(self.pool._checkpoint_connection()) as db:return tuple(db.execute("SELECT count(*) FROM "+t).fetchone()[0] for t in ("packs","assets","refs"))

    def test_native_actual_original_bytes_refs_idempotent_and_known_only(self):
        r,p=self.stage_file()
        receipts,counts=self.receive(r,p)
        self.assertEqual(counts["new_packs"],len(r["pack_ids"]));self.assertEqual(counts["new_refs"],16)
        self.assertEqual(self.meta()[2],16)
        with closing(self.pool._checkpoint_connection()) as db,closing(self.f.corpus.get_pool()._checkpoint_connection()) as source:
            for row in db.execute("SELECT * FROM packs"):
                self.assertEqual(tuple(row),tuple(source.execute("SELECT * FROM packs WHERE id=?",(row[0],)).fetchone()))
            for path in self.folders[0].glob("c*.json"):
                m=json.loads(path.read_bytes())
                self.assertEqual([tuple(x) for x in db.execute("SELECT position,asset FROM refs WHERE owner=? AND generation=? ORDER BY position",(m["pool_owner"],m["pool_generation"]))],
                                 [(i,x["asset_id"]) for i,x in enumerate(m["pool"]["parts"])])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
        self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(),r["sha256"])
        raw,again=self.receive(r,p);self.assertEqual(again,dict(new_packs=0,new_assets=0,new_refs=0));self.assertEqual(raw,receipts)
        q,path=self.stage_file(known=r["pack_ids"]);self.assertFalse(q["missing"])
        raw,again=self.receive(q,path);self.assertEqual(again,dict(new_packs=0,new_assets=0,new_refs=0));self.assertEqual(raw,receipts)
        self.assertTrue(self.pool.validate_manifests([json.loads(q.read_bytes()) for q in self.folders[0].glob("c*.json")]))

    def test_rollback_then_after_commit_resume(self):
        r,p=self.stage_file()
        def fault(point):
            if point=="after_packs":raise RuntimeError("injected native SQL crash")
        with self.assertRaises(RuntimeError):self.receive(r,p,fault=fault)
        self.assertEqual(self.meta(),(0,0,0));self.assertFalse(list(self.folders[0].glob("c*.json")))
        def late(point):
            if point=="after_commit":raise RuntimeError("publication interruption")
        with self.assertRaises(RuntimeError):self.receive(r,p,fault=late)
        self.assertEqual(self.meta()[2],16);self.assertFalse(list(self.folders[0].glob("c*.json")))
        q,path=self.stage_file(known=r["pack_ids"]);receipts,counts=self.receive(q,path)
        self.assertEqual(counts,dict(new_packs=0,new_assets=0,new_refs=0));self.assertEqual(len(list(self.folders[0].glob("c*.json"))),8)

    def test_same_attached_stage_group_commits_partial_resume_no_duplicate(self):
        from novel_tts.services.corpus_transfer import ReceiveWriter,ReceivePartialError
        r,p=self.stage_file();metrics={}
        writer=ReceiveWriter();self.addCleanup(writer.close)
        decision={"groups":0}
        def stop(point):
            if point=="before_commit":
                decision["groups"]+=1
                if decision["groups"]==2:raise RuntimeError("later group rejected")
        with self.assertRaises(ReceivePartialError) as err:
            self.receive(r,p,group_bytes=1,writer=writer,metrics=metrics,fault=stop)
        self.assertTrue(err.exception.receipts)
        self.assertGreater(self.meta()[2],0);self.assertLess(self.meta()[2],16)
        self.assertGreater(len(list(self.folders[0].glob("c*.json"))),0)
        full,counts=self.receive(r,p,group_bytes=1,writer=writer,metrics=metrics)
        self.assertEqual(sum(len(rows) for _,rows in full),8);self.assertEqual(self.meta()[2],16)
        self.assertGreater(metrics["native_group_count"],1)
        _,again=self.receive(r,p,group_bytes=1,writer=writer,metrics=metrics)
        self.assertEqual(again,dict(new_packs=0,new_assets=0,new_refs=0))

    def test_invalid_schema_and_wrong_local_contract_fail_without_changes(self):
        r,p=self.stage_file()
        with closing(sqlite3.connect(p)) as db:db.execute("CREATE VIEW malicious AS SELECT blob FROM packs");db.commit()
        q=dict(r,sha256=hashlib.sha256(p.read_bytes()).hexdigest(),bytes=p.stat().st_size)
        with self.assertRaises(ValueError):
            self.imp.receive_file(self.pool,p,q,self.contract(r),self.folders,self.write)
        self.assertEqual(self.meta(),(0,0,0))
        r,p=self.stage_file()
        contract=self.contract(r);contract["chapters"][0]["chunks"][0]["first"]+=1
        with self.assertRaises(ValueError):
            self.imp.receive_file(self.pool,p,r,contract,self.folders,self.write,trusted_key=self.key)
        self.assertEqual(self.meta(),(0,0,0))
