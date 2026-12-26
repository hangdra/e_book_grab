"""TEMP-only shard storage: real original Opus, exact lifecycle and fault tests."""
from contextlib import closing
from importlib.util import find_spec
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import threading
import unittest
from unittest.mock import patch
from tempfile import TemporaryDirectory

from tests import test_corpus_shard_source as source_fixture


@unittest.skipUnless(find_spec("numpy") and find_spec("soundfile"),"optional Opus fixture dependencies")
class ExperimentalShardStoreTest(unittest.TestCase):
    def setUp(self):
        from novel_tts.services import corpus_shard_store as s
        self.s=s
        f=source_fixture.ShardSourceTest("test_exact_immutable_two_tables_and_known_pack_elision")
        self.addCleanup(f.doCleanups);f.setUp()
        self.src=f;self.f=f.f;self.payload=f.payload
        self.store=s.ExperimentalShardStore(self.f.root/"experimental-shard-index")
        self.addCleanup(self.store.close)
        self.counter=0

    def _source_file(self,known=(),selected=None):
        self.counter+=1;path=self.f.root/("source-shard-%d.sqlite3"%self.counter)
        payload=dict(self.payload,known_packs=list(known))
        if selected is not None:payload["chapters"]=selected
        path.touch(mode=0o600,exist_ok=False)
        p=self.src.shard.export_file(self.f.lib,self.f.book,payload,path)
        return p,path

    def _contract(self,prepared,scope):
        plans={}
        for c in prepared["selected"]:
            detail=self.f.lib.chapter_detail(self.f.book,c["chapter"],self.f.variant)
            rows={r["index"]:r for r in detail["chunks"]}
            plans[c["chapter"]]=dict(md5=c["md5"],local_chapter=c["chapter"],expected={i:rows[i] for i in c["chunks"]})
        return self.s.selection_contract(scope,self.f.book,self.src.fx.book_md5,"",self.f.variant,plans)

    def _reserve(self,p,scope):
        return self.store.reserve(self._contract(p,scope),p["pack_ids"],source_missing=p["missing"])

    def _ingest(self,prepared,path,scope,*,fault=None):
        r=self._reserve(prepared,scope)
        st=self.store.adopt(r,path,prepared["sha256"],prepared["bytes"])
        return self.store.ingest(st,fault=fault)

    def _meta(self):
        with closing(sqlite3.connect(self.store.path)) as db:
            return {table:db.execute("SELECT count(*) FROM "+table).fetchone()[0] for table in ("shards","packs","assets","owners","refs","reservations","journal_files","retired_shards")}

    def _source_bytes(self,pk):
        with closing(self.f.corpus.get_pool()._checkpoint_connection()) as db:
            return db.execute("SELECT blob FROM packs WHERE id=?",(pk,)).fetchone()[0]

    def _subset(self,p):
        # Choose one real chunk whose referenced pack subset is smaller than
        # the original source shard, not a synthetic metadata-only fixture.
        for c in p["selected"]:
            detail=self.f.lib.chapter_detail(self.f.book,c["chapter"],self.f.variant)
            for ix in c["chunks"]:
                ss=[dict(chapter=c["chapter"],md5=c["md5"],chunks=[ix])]
                pp,fn=self._source_file(selected=ss)
                if 0<len(pp["pack_ids"])<len(p["pack_ids"]):return ss,pp,fn
        self.fail("actual fixture must have independently shareable packs")

    def test_actual_opus_exact_hardlink_and_metadata_only_dedup(self):
        p,path=self._source_file()
        original=path.stat()
        result=self._ingest(p,path,"reader-a")
        self.assertEqual(self._meta()["packs"],len(p["pack_ids"]))
        self.assertEqual(self._meta()["refs"],16)
        shard=self.store._final_path(result["new_shard"])
        self.assertEqual((shard.stat().st_dev,shard.stat().st_ino),(original.st_dev,original.st_ino))
        self.assertEqual(shard.stat().st_size,p["bytes"])
        owner=result["owners"][0][0];manifest=self.store.read_owner(owner)
        aid=manifest["pool"]["parts"][0]["asset_id"]
        blob,a,pm=self.store.read_asset(aid)
        self.assertEqual(blob,self._source_bytes(a["pack"]))
        from novel_tts.platform import audio
        opus=self.f.root/"verify.opus";wav=self.f.root/"verify.wav";opus.write_bytes(blob)
        audio.transcode_to_wav(opus,wav,pm["rate"]);pcm,sr=audio.load_wav(wav)
        self.assertEqual((len(pcm),sr),(pm["count"],pm["rate"]))
        with self.assertRaises(self.s.ReprepareRequired) as known:self._reserve(p,"reader-b")
        self.assertEqual(known.exception.known,tuple(p["pack_ids"]))
        q,qpath=self._source_file(known=known.exception.known)
        self.assertEqual(q["missing"],[])
        second=self._ingest(q,qpath,"reader-b")
        self.assertIsNone(second["new_shard"])
        self.assertEqual(self._meta()["shards"],1);self.assertEqual(self._meta()["refs"],32)
        # Idempotent retry with exact all-known manifest and same local scope.
        q2,qpath2=self._source_file(known=q["pack_ids"])
        again=self._ingest(q2,qpath2,"reader-b");self.assertEqual(again["owners"],second["owners"])
        self.assertEqual(self._meta()["refs"],32)
        self.assertEqual(self.store.delete_scope("reader-a",self.src.fx.book_md5,"",self.f.variant)["packs"],0)
        self.assertTrue(shard.is_file());self.assertEqual(self._meta()["refs"],16)
        self.assertEqual(self.store.read_pack(a["pack"])[0],blob)
        done=self.store.delete_scope("reader-b",self.src.fx.book_md5,"",self.f.variant)
        self.assertEqual(done["packs"],len(p["pack_ids"]))
        self.assertFalse(shard.exists());self.assertEqual(self._meta()["refs"],0);self.assertEqual(list(self.store.shards_dir.iterdir()),[])

    def test_real_shared_compaction_and_delete_crash_recovery(self):
        p,path=self._source_file();first=self._ingest(p,path,"reader-a")
        selected,pp,_fn=self._subset(p)
        q,qpath=self._source_file(known=pp["pack_ids"],selected=selected)
        second=self._ingest(q,qpath,"reader-b")
        old=self.store._final_path(first["new_shard"]);pk=q["pack_ids"][0];expected=self.store.read_pack(pk)[0]
        def before(point):
            if point=="after_compaction_promote":raise RuntimeError("simulated crash before locator swap")
        with self.assertRaises(RuntimeError):self.store.delete_scope("reader-a",self.src.fx.book_md5,"",self.f.variant,fault=before)
        self.assertTrue(old.is_file());self.assertEqual(self._meta()["packs"],len(p["pack_ids"]))
        self.assertEqual(self.store.read_pack(pk)[0],expected)
        rec=self.store.recover();self.assertEqual(rec["blocked"],[])
        self.assertEqual(len(list(self.store.shards_dir.iterdir())),1)
        def after(point):
            if point=="after_delete_commit":raise RuntimeError("simulated crash after locator swap")
        with self.assertRaises(RuntimeError):self.store.delete_scope("reader-a",self.src.fx.book_md5,"",self.f.variant,fault=after)
        self.assertTrue(old.exists());self.assertEqual(self._meta()["packs"],len(q["pack_ids"]))
        self.assertGreater(self._meta()["retired_shards"],0)
        self.assertEqual(self.store.read_pack(pk)[0],expected)
        self.assertEqual(self.store.read_owner(second["owners"][0][0])["source_book_id"],self.f.book)
        root=self.store.root;self.store.close()
        self.store=self.s.ExperimentalShardStore(root);self.addCleanup(self.store.close)
        rec=self.store.recover();self.assertEqual(rec["blocked"],[])
        self.assertFalse(old.exists());self.assertEqual(len(list(self.store.shards_dir.iterdir())),1)
        self.assertEqual(self._meta()["retired_shards"],0);self.assertEqual(self.store.read_pack(pk)[0],expected)
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
            sid=db.execute("SELECT shard FROM packs WHERE id=?",(pk,)).fetchone()[0]
        with closing(sqlite3.connect(self.store._final_path(sid).as_uri()+"?mode=ro&immutable=1",uri=True)) as sd:
            self.assertEqual(sd.execute("SELECT count(*) FROM packs").fetchone()[0],len(q["pack_ids"]))

    def test_reservation_no_duplicate_and_interrupted_stream(self):
        p,path=self._source_file();r=self._reserve(p,"reader-a")
        with self.assertRaises(self.s.ReservationBusy):self._reserve(p,"reader-b")
        data=path.read_bytes()
        with self.assertRaises(self.s.ShardError):self.store.stage(r,io.BytesIO(data[:-1]),p["sha256"],p["bytes"])
        self.assertEqual(self._meta()["journal_files"],0);self.assertEqual(self._meta()["refs"],0)
        with self.assertRaises(self.s.ShardDeferred):self.store.stage(r,io.BytesIO(data),p["sha256"],p["bytes"],allowed=lambda:False)
        self.assertEqual(list(self.store.incoming.iterdir()),[])
        self.store.cancel(r)
        rr=self._reserve(p,"reader-b")
        st=self.store.stage(rr,io.BytesIO(data),p["sha256"],p["bytes"])
        self.assertEqual(self._meta()["refs"],0)
        out=self.store.ingest(st);self.assertEqual(len(out["owners"]),8)
        self.assertEqual(self._meta()["refs"],16)

    def test_file_proof_releases_central_lock_and_blocks_cross_instance_cancel(self):
        p,path=self._source_file();res=self._reserve(p,"reader-a")
        staged=self.store.adopt(res,path,p["sha256"],p["bytes"])
        started=threading.Event();release=threading.Event();central=threading.Event();errors=[]
        original=self.s._rows_check
        def delayed(*args,**kwargs):
            started.set();self.assertTrue(release.wait(5))
            return original(*args,**kwargs)
        def ingest():
            try:self.store.ingest(staged)
            except BaseException as exc:errors.append(exc)
        def check_other():
            other=self.s.ExperimentalShardStore(self.store.root)
            try:
                with other._locked() as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM refs").fetchone()[0],0)
                with self.assertRaises(self.s.ReservationBusy):other.cancel(res)
                central.set()
            except BaseException as exc:errors.append(exc);central.set()
            finally:other.close()
        with patch.object(self.s,"_rows_check",side_effect=delayed):
            worker=threading.Thread(target=ingest);worker.start()
            self.assertTrue(started.wait(3))
            peer=threading.Thread(target=check_other);peer.start()
            try:self.assertTrue(central.wait(2),"immutable source verification held central lock")
            finally:release.set()
            worker.join(8);peer.join(8)
        self.assertFalse(worker.is_alive() or peer.is_alive());self.assertEqual(errors,[])
        self.assertEqual(self._meta()["refs"],16)

    def test_ingest_crash_before_after_commit_and_unknown_file_preserved(self):
        p,path=self._source_file();r=self._reserve(p,"reader-a");st=self.store.adopt(r,path,p["sha256"],p["bytes"])
        unknown=self.store.incoming/"unrelated.sqlite3.part";unknown.write_bytes(b"unknown")
        def fault(point):
            if point=="before_commit":raise RuntimeError("fixture power loss before commit")
        with self.assertRaises(RuntimeError):self.store.ingest(st,fault=fault)
        self.assertEqual(self._meta()["refs"],0);self.assertEqual(self._meta()["shards"],0)
        self.assertTrue(self.store._final_path(p["sha256"]).exists())
        root=self.store.root;self.store.close()
        self.store=self.s.ExperimentalShardStore(root);self.addCleanup(self.store.close)
        recovered=self.store.recover()
        self.assertEqual(recovered["blocked"],[]);self.assertIn(unknown.name,recovered["unknown"])
        self.assertEqual(unknown.read_bytes(),b"unknown");self.assertFalse(self.store._final_path(p["sha256"]).exists())
        rr=self._reserve(p,"reader-a");st=self.store.adopt(rr,path,p["sha256"],p["bytes"])
        def fault2(point):
            if point=="after_commit":raise RuntimeError("fixture power loss after commit")
        with self.assertRaises(RuntimeError):self.store.ingest(st,fault=fault2)
        self.assertEqual(self._meta()["refs"],16);self.assertEqual(self._meta()["journal_files"],1)
        # If the committed final link disappeared before cleanup, preserve
        # the last exact copy in the journaled staging inode and restore it.
        self.store._final_path(p["sha256"]).unlink()
        root=self.store.root;self.store.close()
        self.store=self.s.ExperimentalShardStore(root);self.addCleanup(self.store.close)
        self.assertEqual(self.store.recover()["blocked"],[])
        self.assertEqual(self._meta()["journal_files"],0);self.assertEqual(self._meta()["refs"],16)
        self.assertTrue(self.store._final_path(p["sha256"]).exists())
        self.assertEqual(self.store.read_pack(p["pack_ids"][0])[0],self._source_bytes(p["pack_ids"][0]))

    def _modified(self,p,path,callback):
        self.counter+=1;q=self.f.root/("mutated-%d.sqlite3"%self.counter)
        q.write_bytes(path.read_bytes())
        with closing(sqlite3.connect(q)) as db,db:callback(db)
        return dict(p,bytes=q.stat().st_size,sha256=hashlib.sha256(q.read_bytes()).hexdigest()),q

    def test_untrusted_schema_and_bloated_metadata_rejected(self):
        p,path=self._source_file()
        for sql in ("CREATE VIEW bad AS SELECT load_extension('never')",
                    "CREATE TRIGGER bad AFTER INSERT ON packs BEGIN DELETE FROM manifest; END",
                    "CREATE TABLE extra(foo TEXT)",
                    "CREATE INDEX extra ON packs(bytes)"):
            q,qpath=self._modified(p,path,lambda db:db.execute(sql))
            rr=self._reserve(q,"reader-a");st=self.store.adopt(rr,qpath,q["sha256"],q["bytes"])
            with self.assertRaises(self.s.ShardError):self.store.ingest(st)
            self.assertEqual(self._meta()["packs"],0);self.store.cancel(rr)
        # The read-only authorizer permits no user-controlled attachments or
        # SQL-side file access even inside the validated schema helper.
        with self.s._readonly(path) as db:
            with self.assertRaises(sqlite3.Error):db.execute("ATTACH DATABASE ? AS injected",(str(self.f.root/"never-attach.sqlite"),))
            with self.assertRaises(sqlite3.Error):db.execute("DELETE FROM packs")
        self.assertFalse((self.f.root/"never-attach.sqlite").exists())

    def test_corrupt_pack_valid_file_hash_and_wrong_identity_do_not_write(self):
        p,path=self._source_file()
        def corrupt(db):
            row=db.execute("SELECT id,blob FROM packs LIMIT 1").fetchone()
            db.execute("UPDATE packs SET blob=? WHERE id=?",(bytes([row[1][0]^1])+row[1][1:],row[0]))
        for callback in (corrupt,lambda db: db.execute("PRAGMA user_version=2")):
            q,qpath=self._modified(p,path,callback)
            rr=self._reserve(q,"test");st=self.store.adopt(rr,qpath,q["sha256"],q["bytes"])
            with self.assertRaises(self.s.ShardError):self.store.ingest(st)
            self.assertEqual(self._meta()["refs"],0);self.store.cancel(rr)
        def wrong(db):
            doc=json.loads(db.execute("SELECT doc FROM manifest").fetchone()[0]);doc["chapters"][0]["chapter_md5"]="f"*32
            db.execute("UPDATE manifest SET doc=?",(json.dumps(doc).encode(),))
        q,qpath=self._modified(p,path,wrong)
        rr=self._reserve(q,"test");st=self.store.adopt(rr,qpath,q["sha256"],q["bytes"])
        with self.assertRaises(self.s.ShardError):self.store.ingest(st)
        self.assertEqual(self._meta()["refs"],0);self.store.cancel(rr)

    def test_known_pack_corruption_and_active_reservation_prevents_delete(self):
        p,path=self._source_file();out=self._ingest(p,path,"reader-a")
        q,qpath=self._source_file(known=p["pack_ids"])
        res=self._reserve(q,"reader-b")
        with self.assertRaises(self.s.ShardError):self.store.delete_scope("reader-a",self.src.fx.book_md5,"",self.f.variant)
        self.store.cancel(res)
        shard=self.store._final_path(out["new_shard"])
        shard.chmod(0o600)
        with closing(sqlite3.connect(shard)) as db,db:
            b=db.execute("SELECT id,blob FROM packs LIMIT 1").fetchone()
            db.execute("UPDATE packs SET blob=? WHERE id=?",(bytes([b[1][0]^1])+b[1][1:],b[0]))
        with self.assertRaises(self.s.ShardError):self._reserve(q,"reader-b")
        self.assertEqual(self._meta()["refs"],16)

    def test_experiment_rejects_non_temp_and_symlink_source(self):
        with self.assertRaises(self.s.ShardError):self.s.ExperimentalShardStore(Path.cwd()/"not-created-shard-store")
        self.assertFalse((Path.cwd()/"not-created-shard-store").exists())
        p,path=self._source_file();r=self._reserve(p,"reader-a")
        link=self.f.root/"symlink.sqlite";link.symlink_to(path)
        with self.assertRaises(self.s.ShardError):self.store.adopt(r,link,p["sha256"],p["bytes"])
        self.store.cancel(r)

    def _trusted_setup(self,*,store_key=True,drop=False,unsigned=False):
        import secrets
        key=secrets.token_bytes(32)
        self.src.clear_store()
        self.src.store=self.src.shard.ShardStore(proof_key=None if unsigned else key)
        http,calls,_,_=self.src.make_http(key=key,drop=drop)
        http.capabilities()
        store=self.s.ExperimentalShardStore(self.f.root/f"trusted-{self.counter}",trusted_proof_key=key if store_key else None)
        self.addCleanup(store.close);self.counter+=1
        return key,http,store,calls

    def _http_reserve(self,http,store,scope,payload=None):
        payload=payload or self.payload
        receipt=http.prepare(self.f.book,payload)
        reservation=store.reserve(self._contract(receipt,scope),receipt["pack_ids"],source_missing=receipt["missing"])
        return receipt,reservation

    def test_authenticated_range_stream_skips_only_equivalent_new_pack_reads(self):
        key,http,store,calls=self._trusted_setup(drop=True)
        p,r=self._http_reserve(http,store,"trusted-a")
        with http.download(self.f.book,self.payload,p,self.src.spool) as d:
            self.assertEqual(d.resume_requests,1);self.assertTrue(self.src.transport.is_verified_download(d))
            st=store.adopt_download(r,d)
            # Another store instance cannot cancel this private inode while
            # transport and adopted receiver still hold the same flock.
            other=self.s.ExperimentalShardStore(store.root,trusted_proof_key=key)
            try:
                with self.assertRaises(self.s.ReservationBusy):other.cancel(r)
            finally:other.close()
            with patch.object(self.s,"_file_hash",side_effect=AssertionError("must not rehash exact trusted inbound file")), \
                 patch.object(self.s,"_blob_check",side_effect=AssertionError("must not rehash new source BLOBs")):
                result=store.ingest(st)
            self.assertEqual(result["verification"],"trusted");self.assertFalse(result["cleanup_pending"])
        owner=result["owners"][0][0];manifest=store.read_owner(owner)
        blob,a,pm=store.read_asset(manifest["pool"]["parts"][0]["asset_id"])
        self.assertEqual(blob,self._source_bytes(pm["id"]))
        payload=dict(self.payload,known_packs=p["pack_ids"])
        second,res=self._http_reserve(http,store,"trusted-b",payload)
        self.assertEqual(second["missing"],[])
        with http.download(self.f.book,payload,second,self.src.spool) as d:
            q=store.adopt_download(res,d)
            with patch.object(self.s,"_file_hash",side_effect=AssertionError("trusted manifest-only file no rehash")), \
                 patch.object(self.s,"_blob_check",wraps=self.s._blob_check) as known:
                r2=store.ingest(q)
            self.assertEqual(r2["verification"],"trusted")
            self.assertEqual(known.call_count,len(p["pack_ids"])) # reused local bytes still checked
            self.assertIsNone(r2["new_shard"])
        self.assertEqual(len(list(store.shards_dir.iterdir())),1)

    def test_signed_proof_tampering_wrong_manifest_and_wrong_geometry(self):
        from novel_tts.services import corpus_shard_proof
        key,http,store,_=self._trusted_setup()
        receipt,res=self._http_reserve(http,store,"tamper")
        with http.download(self.f.book,self.payload,receipt,self.src.spool) as d:
            d.proof["proof"]["hmac_sha256"]="0"*64
            with self.assertRaises(self.s.ShardError):store.adopt_download(res,d)
        store.cancel(res)
        self.assertEqual(list(store.incoming.iterdir()),[])
        # A valid HMAC over a false manifest claim is caught by independent
        # lightweight local manifest SHA validation.
        receipt=http.prepare(self.f.book,self.payload)
        receipt["proof"]=corpus_shard_proof.sign_receipt(receipt,"0"*64,key)
        res=store.reserve(self._contract(receipt,"manifest"),receipt["pack_ids"],source_missing=receipt["missing"])
        with http.download(self.f.book,self.payload,receipt,self.src.spool) as d:
            st=store.adopt_download(res,d)
            with self.assertRaisesRegex(self.s.ShardError,"清单SHA"):
                store.ingest(st)
            store.cancel(res)
        # Authentic source signature still cannot override local expected
        # sentence geometry or book revision.
        p=http.prepare(self.f.book,self.payload)
        c=self._contract(p,"geometry");c["chapters"][0]["chunks"][0]["first"]+=1
        r=store.reserve(c,p["pack_ids"],source_missing=p["missing"])
        with http.download(self.f.book,self.payload,p,self.src.spool) as d:
            st=store.adopt_download(r,d)
            with self.assertRaises(self.s.ShardError):store.ingest(st)
            store.cancel(r)
        p=http.prepare(self.f.book,self.payload)
        c=self._contract(p,"wrong-book");c["book_md5"]="0"*32
        r=store.reserve(c,p["pack_ids"],source_missing=p["missing"])
        with http.download(self.f.book,self.payload,p,self.src.spool) as d:
            with self.assertRaises(self.s.ShardError):store.adopt_download(r,d)
        store.cancel(r)
        self.assertEqual(list(store.shards_dir.iterdir()),[])

    def test_authenticated_inode_substitution_and_post_adopt_mutation_fail(self):
        import copy,os
        key,http,store,_=self._trusted_setup()
        p,r=self._http_reserve(http,store,"forged")
        with http.download(self.f.book,self.payload,p,self.src.spool) as d:
            with self.assertRaises(self.s.ShardError):store.adopt_download(r,copy.copy(d))
            # Replace pathname while original guarded inode remains open;
            # the actual transport receipt cannot authorize this new inode.
            replacement=d.path.with_name("replacement.sqlite")
            replacement.write_bytes(d.path.read_bytes())
            os.replace(replacement,d.path)
            with self.assertRaises(self.s.ShardError):store.adopt_download(r,d)
        store.cancel(r)
        p,r=self._http_reserve(http,store,"mutated")
        with http.download(self.f.book,self.payload,p,self.src.spool) as d:
            st=store.adopt_download(r,d)
            # The same-process writer FD simulates external corruption of
            # the private inode after adoption. Even spoofed mtime is caught
            # by ctime stability before any trusted shortcut.
            stat0=d.path.stat();fd=d.guard_fd
            byte=os.pread(fd,1,4096)
            os.pwrite(fd,bytes([byte[0]^1]),4096);os.fsync(fd)
            os.utime(d.path,ns=(stat0.st_atime_ns,stat0.st_mtime_ns))
            with self.assertRaisesRegex(self.s.ShardError,"inode"):
                store.ingest(st)
            store.cancel(r)
        with closing(sqlite3.connect(store.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM refs").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM packs").fetchone()[0],0)

    def test_missing_key_unsigned_and_restart_force_strict_verification(self):
        key,http,store,_=self._trusted_setup(store_key=False)
        p,r=self._http_reserve(http,store,"no-key")
        with http.download(self.f.book,self.payload,p,self.src.spool) as d:
            st=store.adopt_download(r,d)
            with patch.object(self.s,"_file_hash",wraps=self.s._file_hash) as sha, \
                 patch.object(self.s,"_blob_check",wraps=self.s._blob_check) as raw:
                result=store.ingest(st)
            self.assertEqual(result["verification"],"strict");self.assertTrue(sha.call_count)
            self.assertEqual(raw.call_count,len(p["missing"]))
        key,http,store,_=self._trusted_setup(unsigned=True)
        p,r=self._http_reserve(http,store,"unsigned")
        self.assertNotIn("proof",p)
        with http.download(self.f.book,self.payload,p,self.src.spool) as d:
            st=store.adopt_download(r,d)
            result=store.ingest(st);self.assertEqual(result["verification"],"strict")
        key,http,store,_=self._trusted_setup()
        p,r=self._http_reserve(http,store,"restart")
        with http.download(self.f.book,self.payload,p,self.src.spool) as d:
            st=store.adopt_download(r,d)
            root=store.root;store.close()
        store=self.s.ExperimentalShardStore(root,trusted_proof_key=key)
        self.addCleanup(store.close)
        # The transport's guard and process-local proof are gone. A complete
        # disk SHA+per-BLOB validation is required; persisted journal is not
        # a substitute for the streamed-proof chain.
        with patch.object(self.s,"_file_hash",wraps=self.s._file_hash) as sha, \
             patch.object(self.s,"_blob_check",wraps=self.s._blob_check) as raw:
            result=store.ingest(st)
        self.assertEqual(result["verification"],"strict");self.assertTrue(sha.call_count)
        self.assertEqual(raw.call_count,len(p["missing"]))
