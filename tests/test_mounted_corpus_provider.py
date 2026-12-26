"""Retired direct-mount coexistence experiment, isolated TEMP only.

The user selected native single-pool import, so former production guard
wiring is intentionally not installed. Exercise experimental hooks explicitly.
"""
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path
import sqlite3
from unittest.mock import patch
import unittest
from tests import test_corpus_shard_store as fixtures

@unittest.skipUnless(find_spec("numpy") and find_spec("soundfile"),"optional audio dependencies")
class ProductionMountTest(unittest.TestCase):
    def setUp(self):
        from novel_tts.services import corpus_shard_store as s
        from novel_tts.services import corpus_transfer as tr
        from novel_tts.services.asset_pool import AssetPool
        from reader_app import mounted_corpus as m
        self.s=s;self.tr=tr;self.m=m
        src=fixtures.source_fixture.ShardSourceTest("test_exact_immutable_two_tables_and_known_pack_elision")
        self.addCleanup(src.doCleanups);src.setUp();self.src=src;self.f=src.f;self.payload=src.payload;self.counter=0
        self.poolroot=(self.f.root/"destination"/"asset-pool").resolve();self.scope_root=(self.f.root/"destination"/"reader"/"readaloud").resolve();self.scope_root.mkdir(parents=True)
        self.pool=AssetPool(self.poolroot)
        p,fp=self._source_file();self.all=p;pk=p["pack_ids"][0];self.shared=pk
        with closing(self.f.corpus.get_pool()._checkpoint_connection()) as db:
            pack=tuple(db.execute("SELECT * FROM packs WHERE id=?",(pk,)).fetchone())
            asset=tuple(db.execute("SELECT * FROM assets WHERE pack=? LIMIT 1",(pk,)).fetchone())
        self.original=pack[1]
        with self.pool._tx() as db:
            db.execute("INSERT INTO packs VALUES(?,?,?,?,?,?,?)",pack);db.execute("INSERT INTO assets VALUES(?,?,?,?,?,?,?)",asset)
            db.execute("INSERT INTO refs VALUES(?,?,?,?)",("old-owner","old-generation",0,asset[0]))
        self.cat=m.ProductionShardCatalog(self.poolroot,self.scope_root)
        self.addCleanup(lambda:self.cat.close())
        self.config=patch.object(m,"_configured",return_value=(self.poolroot,self.scope_root));self.config.start();self.addCleanup(self.config.stop)
        self.open=patch.object(m,"open_catalog",side_effect=lambda create=False:self.cat);self.open.start();self.addCleanup(self.open.stop)
    _source_file=fixtures.ExperimentalShardStoreTest._source_file
    _contract=fixtures.ExperimentalShardStoreTest._contract
    _source_bytes=fixtures.ExperimentalShardStoreTest._source_bytes

    def scope(self,name):
        path=self.scope_root/name;path.mkdir(exist_ok=True)
        self.cat.register_scope(str(path),"local-book","local-revision",self.src.fx.book_md5,"work-"+name)
        return str(path)

    def ingest(self,p,path,scope,*,fault=None):
        contract=self._contract(p,scope)
        res=self.cat.reserve(contract,p["pack_ids"],source_missing=p["missing"])
        with path.open("rb") as stream:st=self.cat.stage(res,stream,p["sha256"],p["bytes"])
        return self.cat.ingest(st,fault=fault)

    def experimental_gc(self):
        # Production central GC is restored to its existing implementation.
        # The now-retired mount candidate's exact pin protection is invoked
        # only here, in the isolated fixture, for regression evidence.
        from novel_tts.services.legacy_shard_pins import unpinned
        with self.pool._tx() as db:
            db.execute("DELETE FROM assets WHERE NOT EXISTS(SELECT 1 FROM refs WHERE asset=assets.id) AND NOT EXISTS(SELECT 1 FROM staged WHERE asset=assets.id) AND NOT EXISTS(SELECT 1 FROM pending_parts WHERE asset=assets.id)")
            db.execute("DELETE FROM packs WHERE NOT EXISTS(SELECT 1 FROM assets WHERE pack=packs.id)"+unpinned(db))
    def center(self):
        with closing(sqlite3.connect(self.pool.db_path)) as db:
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            pins=db.execute("SELECT count(*) FROM external_shard_pins").fetchone()[0] if "external_shard_pins" in tables else 0
            return db.execute("SELECT count(*) FROM packs").fetchone()[0],pins,db.execute("SELECT count(*) FROM assets").fetchone()[0]

    def test_center_pin_no_duplicate_exact_playback_and_last_shared_release(self):
        scope=self.scope("a")
        p,path=self._source_file(known=[self.shared]);result=self.ingest(p,path,scope)
        self.assertEqual(self.center(),(1,1,1));self.assertEqual(self.cat.stats()["packs"],len(p["pack_ids"])-1)
        rs=self.cat.list_scope(scope);self.assertEqual(len(rs),8)
        hit=next(r for r in rs if self.shared in r["packs"]);m=hit["manifest"];n=next(i for i,x in enumerate(hit["parts"]) if x["pack"]==self.shared)
        self.assertEqual(self.cat.read_owner_asset(hit["owner"],n)[0],self.original)
        self.assertEqual(hit["local_identity"]["work_id"],"work-a")
        self.pool.release("old-owner","old-generation")
        self.experimental_gc()
        self.assertEqual(self.center(),(1,1,0))
        # New central writers cannot create a second physical BLOB.
        pk=next(x for x in p["pack_ids"] if x!=self.shared);raw,meta=self.cat.read_pack(pk)
        from novel_tts.services.legacy_shard_pins import install_insert_guard
        with self.assertRaises(sqlite3.IntegrityError):
            with self.m.central_write_guard(self.poolroot) as predicate,self.pool._tx() as db:
                install_insert_guard(db,predicate)
                db.execute("INSERT INTO packs VALUES(?,?,?,?,?,?,?)",(pk,raw,meta["rate"],meta["count"],meta["format"],meta["bitrate"],meta["bytes"]))
        self.assertEqual(self.center(),(1,1,0))
        # Reader uses original source recipe; no new primary pool row.
        dest=self.f.root/"mounted-read.wav";self.m.materialize(m,dest)
        from novel_tts.platform import audio
        pcm,sr=audio.load_wav(dest);self.assertEqual((sr,len(pcm)),(m["pool"]["sample_rate"],m["pool"]["count"]))
        self.assertEqual(self.cat.manifest_at(scope,m["chapter"],m["chunk"])["pool_generation"],m["pool_generation"])
        index=self.cat.index_for_scope(scope);self.assertTrue(all(ck["storage_kind"]==self.m.KIND for c in index["chapters"] for ck in c["chunks"]))
        # Two mounts reference both providers. First delete retains second.
        scope2=self.scope("b");q,fn=self._source_file(known=p["pack_ids"]);self.ingest(q,fn,scope2)
        self.assertEqual(self.center(),(1,2,0))
        plan=self.cat.preview_delete(scope);self.cat.delete_positions(scope,plan["token"])
        self.assertEqual(self.center(),(1,1,0))
        self.assertIsNone(self.cat.manifest_at(scope,m["chapter"],m["chunk"]))
        self.assertEqual(self.cat.read_pack(self.shared)[0],self.original)
        plan=self.cat.preview_delete_scopes([scope2]);out=self.cat.delete_scopes([scope2],plan["token"])
        self.assertFalse(out["cleanup_pending"]);self.assertEqual(self.center(),(0,0,0))
        self.assertEqual(self.cat.stats()["packs"],0);self.assertEqual(list(self.cat.shards_dir.iterdir()),[])
        self.assertFalse(self.cat.index_for_scope(scope,index)["chapters"])

    def test_partial_delete_compaction_restart_and_exact_missing_without_index(self):
        scope=self.scope("a");p,path=self._source_file(known=[self.shared]);out=self.ingest(p,path,scope)
        records=self.cat.list_scope(scope);chapters=sorted({r["manifest"]["chapter"] for r in records})
        target=chapters[0];keep=[r for r in records if r["manifest"]["chapter"]!=target]
        before={r["owner"]:self.cat.read_owner_asset(r["owner"],0)[0] for r in keep}
        plan=self.cat.preview_delete(scope,[target]);self.cat.delete_positions(scope,plan["token"],[target])
        self.assertFalse(self.cat.coverage(scope,self.src.fx.book_md5,"",self.f.variant,target))
        index=self.cat.index_for_scope(scope);self.assertEqual([r["index"] for r in index["chapters"]],chapters[1:])
        for owner,blob in before.items():self.assertEqual(self.cat.read_owner_asset(owner,0)[0],blob)
        self.cat.close();self.cat=self.m.ProductionShardCatalog(self.poolroot,self.scope_root)
        self.assertEqual([r["index"] for r in self.cat.index_for_scope(scope)["chapters"]],chapters[1:])
        remaining=self.cat.missing_contract(self._contract(p,scope))
        self.assertEqual([r["local"] for r in remaining["chapters"]],[target])
        with self.assertRaises(self.s.ShardError):self.cat.delete_positions(scope,plan["token"],[target])
        self.assertEqual(self.m.scopes_under(self.scope_root),[scope])

    def test_cancel_pin_and_union_token_survive_old_ref_release(self):
        scope=self.scope("a");p,path=self._source_file(known=[self.shared])
        r=self.cat.reserve(self._contract(p,scope),p["pack_ids"],source_missing=p["missing"])
        self.assertEqual(self.center(),(1,1,1));self.cat.cancel(r);self.assertEqual(self.center(),(1,0,1))
        self.ingest(p,path,scope)
        token=self.cat.preview_delete_scopes([scope])["token"]
        self.pool.release("old-owner","old-generation");self.experimental_gc()
        self.assertEqual(self.cat.preview_delete_scopes([scope])["token"],token)
        self.cat.delete_scopes([scope],token);self.assertEqual(self.center(),(0,0,0))
