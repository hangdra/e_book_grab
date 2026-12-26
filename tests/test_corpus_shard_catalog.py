"""Actual Opus/HTTP and crash recovery for the direct mount experiment."""
from contextlib import closing
import hashlib
import io
from pathlib import Path
import secrets
import sqlite3
import unittest
from unittest.mock import patch
from tempfile import TemporaryDirectory
from importlib.util import find_spec
from tests import test_corpus_shard_store as fixtures

@unittest.skipUnless(find_spec("numpy") and find_spec("soundfile"),"optional Opus fixture dependencies")
class DirectCatalogTest(unittest.TestCase):
    def setUp(self):
        from novel_tts.services import corpus_shard_store as s
        from novel_tts.services import corpus_shard_catalog as c
        self.s=s;self.c=c
        f=fixtures.source_fixture.ShardSourceTest("test_exact_immutable_two_tables_and_known_pack_elision")
        self.addCleanup(f.doCleanups);f.setUp()
        self.src=f;self.f=f.f;self.payload=f.payload;self.counter=0
        self.root=self.f.root/"direct-catalog"
        self.store=c.AuthoritativeShardCatalog(self.root)
        self.addCleanup(lambda:self.store.close())
    _source_file=fixtures.ExperimentalShardStoreTest._source_file
    _contract=fixtures.ExperimentalShardStoreTest._contract
    _reserve=fixtures.ExperimentalShardStoreTest._reserve
    _ingest=fixtures.ExperimentalShardStoreTest._ingest
    _source_bytes=fixtures.ExperimentalShardStoreTest._source_bytes
    _subset=fixtures.ExperimentalShardStoreTest._subset

    def _scope(self,scope):
        return (scope,self.src.fx.book_md5,"",self.f.variant)

    def test_direct_mount_exact_playback_restart_and_no_central_rows(self):
        p,path=self._source_file()
        res=self._ingest(p,path,"reader-a");oid,ch,ix=res["owners"][0]
        self.assertEqual(self.store.coverage(*self._scope("reader-a"),ch),(0,1,2,3))
        body=self.store.read_owner(oid)
        raw,a,meta=self.store.read_owner_asset(oid,0)
        self.assertEqual(raw,self._source_bytes(a["pack"]))
        self.assertEqual(body["pool"]["parts"][0]["asset_id"],a["id"])
        from novel_tts.platform import audio
        opus=self.f.root/"direct.opus";wav=self.f.root/"direct.wav";opus.write_bytes(raw)
        audio.transcode_to_wav(opus,wav,meta["rate"]);pcm,sr=audio.load_wav(wav)
        self.assertEqual((len(pcm),sr),(meta["count"],meta["rate"]))
        with self.store._locked() as db:
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"packs","assets","owners","refs"}.isdisjoint(tables))
        self.assertEqual(self.store.stats()["central_rows"],3)
        with self.assertRaises(self.s.ReservationBusy):self.c.AuthoritativeShardCatalog(self.root)
        self.store.close();self.store=self.c.AuthoritativeShardCatalog(self.root)
        self.assertEqual(self.store.read_owner(oid),body)
        self.assertEqual(self.store.read_owner_asset(oid,0)[0],raw)
        self.assertEqual(self.store.stats()["central_rows"],3)
        with self.assertRaises(self.s.ShardError):self._reserve(p,"reader-a")

    def test_nonoverlap_partial_mount_and_exact_shared_pack_cleanup(self):
        all_,old_path=self._source_file()
        subset,first,first_path=self._subset(all_)
        one=self._ingest(first,first_path,"reader-a")
        known=first["pack_ids"]
        remaining=[dict(c,chunks=[ix for ix in c["chunks"] if not any(x["chapter"]==c["chapter"] and ix in x["chunks"] for x in subset)]) for c in all_["selected"]]
        remaining=[c for c in remaining if c["chunks"]]
        plan=self.store.missing_contract(self._contract(all_,"reader-a"))
        self.assertEqual([(c["remote"],[r["index"] for r in c["chunks"]]) for c in plan["chapters"]],
                         [(c["chapter"],c["chunks"]) for c in remaining])
        second,second_path=self._source_file(known=known,selected=remaining)
        two=self._ingest(second,second_path,"reader-a")
        self.assertEqual(len(one["owners"])+len(two["owners"]),8)
        self.assertIsNone(self.store.missing_contract(self._contract(all_,"reader-a")))
        self.assertEqual(self.store.stats()["packs"],len(all_["pack_ids"]))
        with self.assertRaises(self.s.ShardError):self._reserve(first,"reader-a")
        # Second local book uses only a small subset of a now-shared shard.
        q,qpath=self._source_file(known=all_["pack_ids"],selected=subset)
        third=self._ingest(q,qpath,"reader-b")
        self.assertEqual(q["missing"],[]);self.assertEqual(self.store.stats()["packs"],len(all_["pack_ids"]))
        oid=third["owners"][0][0];before=self.store.read_owner_asset(oid,0)
        r=self.store.delete_scope(*self._scope("reader-a"))
        self.assertEqual(r["owners"],8);self.assertEqual(self.store.stats()["packs"],len(q["pack_ids"]))
        self.assertEqual(self.store.read_owner_asset(oid,0),before)
        self.store.close();self.store=self.c.AuthoritativeShardCatalog(self.root)
        self.assertEqual(self.store.read_owner_asset(oid,0),before)
        self.assertEqual(self.store.delete_scope(*self._scope("reader-b"))["owners"],1)
        self.assertEqual(self.store.stats()["central_rows"],0)
        self.assertEqual(list(self.store.shards_dir.iterdir()),[])

    def test_cancel_overlap_and_commit_crash_recovery(self):
        p,path=self._source_file()
        r=self._reserve(p,"reader-a")
        with self.assertRaises(self.s.ReservationBusy):self._reserve(p,"reader-a")
        self.store.cancel(r);self.assertEqual(self.store.stats()["claims"],0)
        res=self._reserve(p,"reader-a");st=self.store.adopt(res,path,p["sha256"],p["bytes"])
        def pre(point):
            if point=="before_commit":raise RuntimeError("crash before mount")
        with self.assertRaises(RuntimeError):self.store.ingest(st,fault=pre)
        self.assertEqual(self.store.stats()["owners"],0);self.store.close();self.store=self.c.AuthoritativeShardCatalog(self.root)
        self.assertEqual(self.store.recover()["blocked"],[])
        self.assertEqual(self.store.stats()["claims"],0)
        p,path=self._source_file()
        def post(point):
            if point=="after_commit":raise RuntimeError("crash after mount")
        with self.assertRaises(RuntimeError):self._ingest(p,path,"reader-a",fault=post)
        self.assertEqual(self.store.stats()["owners"],8);self.store.close();self.store=self.c.AuthoritativeShardCatalog(self.root)
        self.assertEqual(self.store.recover()["blocked"],[])
        self.assertEqual(self.store.stats()["owners"],8)
        selected,pp,_=self._subset(p)
        q,fp=self._source_file(known=pp["pack_ids"],selected=selected);out=self._ingest(q,fp,"reader-b")
        raw=self.store.read_owner_asset(out["owners"][0][0],0)
        def before_delete(point):
            if point=="after_compaction_promote":raise RuntimeError("before delete")
        with self.assertRaises(RuntimeError):self.store.delete_scope(*self._scope("reader-a"),fault=before_delete)
        self.assertEqual(self.store.stats()["owners"],9);self.assertEqual(self.store.recover()["blocked"],[])
        def after_delete(point):
            if point=="after_delete_commit":raise RuntimeError("after delete")
        with self.assertRaises(RuntimeError):self.store.delete_scope(*self._scope("reader-a"),fault=after_delete)
        self.store.close();self.store=self.c.AuthoritativeShardCatalog(self.root)
        self.assertEqual(self.store.recover()["blocked"],[])
        self.assertEqual(self.store.stats()["owners"],1)
        self.assertEqual(self.store.read_owner_asset(out["owners"][0][0],0),raw)

    def test_signed_actual_http_range_direct_mount_no_redundant_sha(self):
        key=secrets.token_bytes(32)
        self.src.clear_store();self.src.store=self.src.shard.ShardStore(proof_key=key)
        http,calls,_,_=self.src.make_http(key=key,drop=True);http.capabilities()
        self.store.close();self.store=self.c.AuthoritativeShardCatalog(self.root,trusted_proof_key=key)
        receipt=http.prepare(self.f.book,self.payload)
        r=self._reserve(receipt,"reader-a")
        with http.download(self.f.book,self.payload,receipt,self.src.spool) as d:
            self.assertEqual(d.resume_requests,1);self.assertTrue(self.src.transport.is_verified_download(d))
            st=self.store.adopt_download(r,d)
            with patch.object(self.s,"_file_hash",side_effect=AssertionError("must not rehash trusted same inode")),patch.object(self.s,"_blob_check",side_effect=AssertionError("must not rehash new source BLOBs")):
                result=self.store.ingest(st)
            self.assertEqual(result["verification"],"trusted")
        self.assertIsNone(self.store.missing_contract(self._contract(receipt,"reader-a")))
        raw,a,p=self.store.read_owner_asset(result["owners"][0][0],0)
        self.assertEqual(raw,self._source_bytes(p["id"]))
        payload=dict(self.payload,known_packs=receipt["pack_ids"])
        q=http.prepare(self.f.book,payload);r=self._reserve(q,"reader-b")
        self.assertFalse(q["missing"])
        with http.download(self.f.book,payload,q,self.src.spool) as d:
            st=self.store.adopt_download(r,d)
            with patch.object(self.s,"_blob_check",wraps=self.s._blob_check) as checked:
                result2=self.store.ingest(st)
            self.assertEqual(checked.call_count,len(q["pack_ids"]))
        self.assertEqual(self.store.stats()["files"],2)
        self.assertEqual(self.store.stats()["packs"],len(receipt["pack_ids"]))
        self.assertEqual(self.store.read_owner_asset(result2["owners"][0][0],0)[0],raw)

    def test_accepted_integer_gain_digest_survives_cache_eviction_reopen(self):
        p,path=self._source_file()
        with closing(sqlite3.connect(path)) as db:
            import json
            doc=json.loads(db.execute("SELECT doc FROM manifest").fetchone()[0])
            doc["chapters"][0]["chunks"][0]["pool"]["gain"]=1
            db.execute("UPDATE manifest SET doc=?",(self.s.tr.dumps(doc),));db.commit()
        p=dict(p,sha256=hashlib.sha256(path.read_bytes()).hexdigest(),bytes=path.stat().st_size)
        out=self._ingest(p,path,"reader-a");oid=out["owners"][0][0]
        body=self.store.read_owner(oid);self.assertEqual(body["pool"]["gain"],1.0)
        self.store._cache.clear()
        self.assertEqual(self.store.read_owner(oid),body)
        self.store.close();self.store=self.c.AuthoritativeShardCatalog(self.root)
        self.assertEqual(self.store.read_owner(oid),body)

    def test_malicious_extra_schema_and_wrong_geometry_rejected(self):
        p,path=self._source_file()
        with closing(sqlite3.connect(path)) as sql:sql.execute("CREATE VIEW outside AS SELECT * FROM packs");sql.commit()
        p=dict(p,sha256=hashlib.sha256(path.read_bytes()).hexdigest(),bytes=path.stat().st_size)
        r=self._reserve(p,"reader-a");st=self.store.adopt(r,path,p["sha256"],p["bytes"])
        with self.assertRaises(self.s.ShardError):self.store.ingest(st)
        self.store.cancel(r)
        p,path=self._source_file()
        contract=self._contract(p,"reader-a");contract["chapters"][0]["chunks"][0]["first"]+=1
        with self.assertRaises(self.s.ShardError):self.store.reserve(contract,p["pack_ids"])
        contract=self._contract(p,"reader-a");contract["chapters"][0]["md5"]="f"*32
        r=self.store.reserve(contract,p["pack_ids"])
        st=self.store.adopt(r,path,p["sha256"],p["bytes"])
        with self.assertRaises(self.s.ShardError):self.store.ingest(st)
        self.store.cancel(r)
        self.assertEqual(self.store.stats()["owners"],0)
