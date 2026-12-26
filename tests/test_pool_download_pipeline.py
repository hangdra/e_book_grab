"""Bounded Reader download prefetch against actual isolated Opus recipes."""
from contextlib import closing
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit,parse_qs
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
import zipfile
from importlib.util import find_spec

from tests import test_corpus_transfer as _fixtures


@unittest.skipUnless(find_spec("numpy") and find_spec("soundfile"),"optional audio dependencies")
class PoolDownloadPipelineTest(unittest.TestCase):
    setUp=_fixtures.CorpusTransferTest.setUp
    package=_fixtures.CorpusTransferTest.package

    def configure(self,n=3):
        lib=self.reader.Library(self.root/"pipeline-reader")
        job=dict(status="running",mode="missing",remote_book_id=self.book,voices=[],pause_requested=False,cancel_requested=False)
        voice=dict(voice_id="test",voice_name="test",variant_id=self.variant,tasks=[
            dict(index=i,remote_index=0,book_id=self.book,md5=self.md5,title="fixture") for i in range(n)])
        job["voices"]=[voice];lib.sync_jobs["j"]=job
        def local(*a,**k):
            path=self.folder/"index.json"
            return (json.loads(path.read_text()) if path.exists() else {},path.exists(),self.folder,[],"legacy")
        self.enterContext(patch.object(lib,"resolve_audio",return_value=self.folder))
        self.enterContext(patch.object(lib,"_read_local_sync_index",side_effect=local))
        self.enterContext(patch.object(self.reader,"_pool_backend",return_value=(self.dest,self.assets.materialize_manifest,self.dest.root)))
        self.enterContext(patch.object(lib,"_tts_get_json",return_value=self.detail))
        # This fixture represents an older peer with the exact v1 endpoint.
        # The genuine v2 HTTP contract is verified by its dedicated tests.
        from reader_app import pool_download_v2
        self.enterContext(patch.object(pool_download_v2,"capabilities",return_value=None))
        self.enterContext(patch.dict(os.environ,EBOOK_POOL_V1_SHARED_WRITER="0",EBOOK_POOL_TRANSFER_MODE="v1"))
        return lib,job,voice

    def run_voice(self,lib,job,voice):
        lib._download_voice("j",job,dict(name="fixture"),"http://127.0.0.1",dict(book_md5="fixture"),voice)

    def test_real_pack_overlap_single_writer_and_resume_no_repeat(self):
        lib,job,voice=self.configure()
        owner=threading.get_ident();network=[];writers=[];sessions=[];next_read=threading.Event()
        def fetch(base,path,**kw):
            ids=[int(i) for i in parse_qs(urlsplit(path).query)["chunks"][0].split(",")]
            network.append((threading.get_ident(),ids))
            if len(network)==2:next_read.set()
            return self.transfer.export(self.lib,self.book,0,self.variant,ids,self.md5),{}
        receive=self.transfer.receive
        def persist(*a,**kw):
            writers.append(threading.get_ident());sessions.append(kw["writer"])
            if len(writers)==1:self.assertTrue(next_read.wait(2),"next package was not fetched before the first publication")
            return receive(*a,**kw)
        with patch.object(lib,"_tts_get_bytes",side_effect=fetch),patch.object(self.transfer,"receive",side_effect=persist),patch.object(self.assets.AssetPool,"_decode",side_effect=AssertionError("no decode during transfer")):
            self.run_voice(lib,job,voice)
            self.assertEqual(voice["downloaded_chunks"],12);self.assertEqual(voice["failed"] if "failed" in voice else 0,0)
            self.assertEqual(len(network),3);self.assertEqual(writers,[owner]*3)
            self.assertEqual(network[0][0],owner);self.assertTrue(all(t!=owner for t,_ in network[1:]))
            self.assertEqual(job["pool_transfer"]["prefetch_hits"],2)
            self.assertEqual(job["pool_transfer"]["committed_chunks"],12)
            self.assertTrue(all(w is sessions[0] for w in sessions))
            self.assertTrue(sessions[0]._closed);self.assertIsNone(sessions[0]._db)
            stats=job["pool_transfer"]
            phases=("persist_zip_sha_wall_ms","persist_sql_begin_wall_ms","persist_sql_work_wall_ms","persist_sql_commit_wall_ms","persist_manifest_wall_ms")
            self.assertTrue(all(stats[k]>0 for k in phases))
            self.assertLessEqual(sum(stats[k] for k in phases),stats["persist_wall_ms"])
            self.assertGreater(stats["persist_writer_close_wall_ms"],0)
            self.assertEqual(self.dest.stats()["references"],24)
            stored=json.loads((self.folder/"index.json").read_text())
            self.assertEqual([c["index"] for c in stored["chapters"]],[0,1,2])
            self.assertEqual(stored["variant_id"],self.variant)
            self.assertEqual(list(self.folder.glob("*.opus")),[])
            voice["tasks"]=[dict(index=i,remote_index=0,book_id=self.book,md5=self.md5,title="fixture") for i in range(3)]
            self.run_voice(lib,job,voice)
            self.assertEqual(len(network),3);self.assertEqual(self.dest.stats()["references"],24)

    def test_cancel_drains_prefetched_reads_and_preserves_committed_then_resume(self):
        lib,job,voice=self.configure()
        network=[];second=threading.Event();released=threading.Event();receive=self.transfer.receive
        def fetch(base,path,**kw):
            network.append(path)
            if len(network)==2:
                second.set();self.assertTrue(released.wait(3))
            return self.package(),{}
        calls=[]
        def persist(*a,**kw):
            calls.append(a[7])
            result=receive(*a,**kw)
            if len(calls)==1:
                self.assertTrue(second.wait(2))
                with lib.sync_guard:job["cancel_requested"]=True
                released.set()
            return result
        with patch.object(lib,"_tts_get_bytes",side_effect=fetch),patch.object(self.transfer,"receive",side_effect=persist):
            with self.assertRaises(self.reader.SyncCancelled):self.run_voice(lib,job,voice)
            self.assertEqual(len(network),2);self.assertEqual(len(calls),1)
            self.assertEqual([t["index"] for t in voice["tasks"]],[1,2])
            self.assertEqual(self.dest.stats()["references"],8)
            self.assertEqual([c["index"] for c in json.loads((self.folder/"index.json").read_text())["chapters"]],[0])
            with lib.sync_guard:job["cancel_requested"]=False
            self.run_voice(lib,job,voice)
            self.assertEqual(len(network),4);self.assertEqual(len(calls),3)
            self.assertEqual(self.dest.stats()["references"],24)
            self.assertEqual(job["pool_transfer"]["committed_chunks"],12)

    def test_pause_during_next_detail_stops_bundle_admission(self):
        lib,job,voice=self.configure(2)
        detail_started=threading.Event();release_detail=threading.Event();queries=[];requests=[];errors=[]
        def detail(*a,**kw):
            queries.append(a[1])
            if len(queries)==2:
                detail_started.set();self.assertTrue(release_detail.wait(3))
            return self.detail
        def fetch(*a,**kw):
            requests.append(a[1]);return self.package(),{}
        receive=self.transfer.receive
        first=True
        def persist(*a,**kw):
            nonlocal first
            result=receive(*a,**kw)
            if first:
                first=False;self.assertTrue(detail_started.wait(2))
                with lib.sync_guard:job["pause_requested"]=True
                release_detail.set()
            return result
        def run():
            try:self.run_voice(lib,job,voice)
            except Exception as exc:errors.append(exc)
        with patch.object(lib,"_tts_get_json",side_effect=detail),patch.object(lib,"_tts_get_bytes",side_effect=fetch),patch.object(self.transfer,"receive",side_effect=persist):
            t=threading.Thread(target=run);t.start()
            try:
                end=time.monotonic()+4
                while time.monotonic()<end and not job.get("paused"):time.sleep(.01)
                self.assertTrue(job.get("paused"));self.assertEqual(len(requests),1)
                self.assertEqual(self.dest.stats()["references"],8)
                with lib.sync_guard:job["pause_requested"]=False
            finally:release_detail.set();t.join(5)
            self.assertFalse(t.is_alive());self.assertEqual(errors,[])
            self.assertEqual(len(requests),2);self.assertEqual(self.dest.stats()["references"],16)

    def test_prefetched_corruption_does_not_overwrite_accepted_or_block_later_chapter(self):
        lib,job,voice=self.configure()
        calls=[]
        def fetch(*a,**kw):
            calls.append(a[1])
            return (b"corrupt" if len(calls)==2 else self.package()),{}
        with patch.object(lib,"_tts_get_bytes",side_effect=fetch):
            self.run_voice(lib,job,voice)
        self.assertEqual(len(calls),3)
        self.assertEqual(voice["done"],2);self.assertEqual(voice["failed"],1)
        self.assertEqual(self.dest.stats()["references"],16)
        self.assertFalse((self.folder/"c0001-000.json").exists())
        self.assertEqual([c["index"] for c in json.loads((self.folder/"index.json").read_text())["chapters"]],[0,2])

    def test_multi_bundle_subset_and_next_bundle_overlap(self):
        lib,job,voice=self.configure(1)
        with zipfile.ZipFile(io.BytesIO(self.package())) as z:
            original=json.loads(z.read("manifest.json"));blobs={p:z.read("packs/"+p+".bin") for p in original["packs"]}
        chunks=[]
        for i in range(20):
            m=deepcopy(original["chunks"][i%4]);offset=2*i-m["first"]
            m.update(chunk=i,first=2*i)
            for seg in m["segments"]:seg["index"]+=offset
            chunks.append(m)
        detail=dict(self.detail,chunks=[dict(index=i,first=2*i,count=2,ready=True,storage_kind="pool_manifest_v1") for i in range(20)])
        seen=[];next_read=threading.Event()
        def fetch(base,path,**kw):
            ids=[int(i) for i in parse_qs(urlsplit(path).query)["chunks"][0].split(",")]
            seen.append(ids)
            if ids==list(range(16,20)):next_read.set()
            if len(ids)==16:ids=ids[:8] # bounded source returned a valid subset
            selected=[deepcopy(chunks[i]) for i in ids]
            assets={p["asset_id"] for m in selected for p in m["pool"]["parts"]}
            packs={original["assets"][a]["pack"] for a in assets}
            doc=dict(original,chunks=selected,assets={a:original["assets"][a] for a in assets},packs={p:original["packs"][p] for p in packs})
            out=io.BytesIO()
            with zipfile.ZipFile(out,"w",compression=zipfile.ZIP_STORED) as z:
                z.writestr("manifest.json",json.dumps(doc).encode())
                for pk in packs:z.writestr("packs/"+pk+".bin",blobs[pk])
            return out.getvalue(),{}
        receive=self.transfer.receive
        n=0
        def persist(*a,**kw):
            nonlocal n
            n+=1
            if n==1:self.assertTrue(next_read.wait(2))
            return receive(*a,**kw)
        with patch.object(lib,"_tts_get_json",return_value=detail),patch.object(lib,"_tts_get_bytes",side_effect=fetch),patch.object(self.transfer,"receive",side_effect=persist):
            self.run_voice(lib,job,voice)
        self.assertEqual(voice["downloaded_chunks"],20);self.assertEqual(self.dest.stats()["references"],40)
        self.assertEqual(len(seen),4)
        self.assertIn(list(range(16,20)),seen)
        self.assertIn(list(range(8,12)),seen);self.assertIn(list(range(12,16)),seen)

    def test_bulk_exact_conflict_rollback_and_deterministic_asset_remap(self):
        package=self.package();expected=self.expected
        first=self.transfer.receive(self.dest,package,self.book,0,self.md5,self.variant,expected,0,self.folder,self.reader.atomic_write_bytes)
        target=self.root/"other-destination";target.mkdir()
        m=json.loads((self.folder/first[0]["manifest"]).read_text());aid=m["pool"]["parts"][0]["asset_id"]
        # Preserve a locally encoded asset with the same external asset ID,
        # but a different decoded hash. Source gets a deterministic remap.
        with self.dest._tx() as db:db.execute("UPDATE assets SET decoded_hash=? WHERE id=?",("a"*64,aid))
        second=self.transfer.receive(self.dest,package,self.book,0,self.md5,self.variant,expected,0,target,self.reader.atomic_write_bytes)
        new=json.loads((target/second[0]["manifest"]).read_text());self.assertNotEqual(new["pool"]["parts"][0]["asset_id"],aid)
        self.assertEqual(self.dest.stats()["references"],16)
        self.assertEqual(self.transfer.receive(self.dest,package,self.book,0,self.md5,self.variant,expected,0,target,self.reader.atomic_write_bytes),second)
        with self.dest._tx() as db:
            pk=db.execute("SELECT pack FROM assets WHERE id=?",(aid,)).fetchone()[0]
            db.execute("UPDATE packs SET blob=? WHERE id=?",(b"bad",pk))
        never=self.root/"never";never.mkdir()
        with self.assertRaisesRegex(self.transfer.TransferError,"不一致"):
            self.transfer.receive(self.dest,package,self.book,0,self.md5,self.variant,expected,0,never,self.reader.atomic_write_bytes)
        self.assertFalse(list(never.iterdir()))
        with closing(self.dest._checkpoint_connection()) as db:self.assertEqual(db.execute("SELECT count(*) FROM refs").fetchone()[0],16)

    def test_durable_writer_commit_before_manifest_and_failed_transaction_recovery(self):
        writer=self.transfer.ReceiveWriter();self.addCleanup(writer.close)
        package=self.package();metrics={}
        with writer.transaction(self.dest) as db:
            self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0],2)
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0],1)
            self.assertEqual(db.execute("PRAGMA cache_size").fetchone()[0],-65536)
            self.assertEqual(db.execute("PRAGMA wal_autocheckpoint").fetchone()[0],8192)
            db.execute("CREATE TRIGGER reject_fixture_ref BEFORE INSERT ON refs BEGIN SELECT RAISE(ABORT,'fixture fault'); END")
        session=writer._db
        with self.assertRaisesRegex(sqlite3.IntegrityError,"fixture fault"):
            self.transfer.receive(self.dest,package,self.book,0,self.md5,self.variant,self.expected,0,self.folder,
                                  self.reader.atomic_write_bytes,writer=writer,metrics=metrics)
        self.assertFalse(session.in_transaction)
        self.assertEqual(self.dest.stats()["references"],0)
        self.assertFalse(list(self.folder.glob("c*.json")))
        with closing(sqlite3.connect(self.dest.db_path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM packs").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM assets").fetchone()[0],0)
        with writer.transaction(self.dest) as db:db.execute("DROP TRIGGER reject_fixture_ref")
        publications=[]
        def write(path,data):
            self.assertFalse(session.in_transaction)
            manifest=json.loads(data)
            with closing(sqlite3.connect(self.dest.db_path.as_uri()+"?mode=ro",uri=True)) as db:
                actual=db.execute("SELECT count(*) FROM refs WHERE owner=? AND generation=?",(manifest["pool_owner"],manifest["pool_generation"])).fetchone()[0]
            self.assertEqual(actual,len(manifest["pool"]["parts"]))
            publications.append(path);self.reader.atomic_write_bytes(path,data)
        results=self.transfer.receive(self.dest,package,self.book,0,self.md5,self.variant,self.expected,0,self.folder,write,writer=writer,metrics=metrics)
        self.assertEqual(len(results),4);self.assertEqual(len(publications),4);self.assertIs(writer._db,session)
        self.assertFalse(session.in_transaction)
        self.assertEqual(self.dest.stats()["references"],8)
        self.assertEqual(self.transfer.receive(self.dest,package,self.book,0,self.md5,self.variant,self.expected,0,self.folder,write,writer=writer,metrics=metrics),results)
        self.assertEqual(len(publications),4)
        with writer.transaction(self.dest) as db:self.assertIs(db,session)
        changed=(writer._identity[0],writer._identity[1],writer._identity[2]+1)
        with patch.object(writer,"_file_identity",return_value=changed):
            with self.assertRaisesRegex(self.transfer.ReceiveWriterError,"数据库已更换"):
                with writer.transaction(self.dest):self.fail("replacement was accepted")
        errors=[]
        def wrong_thread():
            try:
                with writer.transaction(self.dest):pass
            except Exception as exc:errors.append(exc)
        t=threading.Thread(target=wrong_thread);t.start();t.join(2)
        self.assertEqual(len(errors),1);self.assertIsInstance(errors[0],self.transfer.ReceiveWriterError)
        writer.close();writer.close()
        with self.assertRaises(self.transfer.ReceiveWriterError):
            with writer.transaction(self.dest):self.fail("closed writer reused")

    def test_real_pinned_wal_guard_preserves_committed_package_and_allows_resume(self):
        writer=self.transfer.ReceiveWriter();self.addCleanup(writer.close);package=self.package()
        # A genuine old reader snapshot prevents checkpointing the new pages.
        with closing(sqlite3.connect(self.dest.db_path.as_uri()+"?mode=ro",uri=True)) as old:
            old.execute("BEGIN");self.assertEqual(old.execute("SELECT COUNT(*) FROM refs").fetchone()[0],0)
            first=self.transfer.receive(self.dest,package,self.book,0,self.md5,self.variant,self.expected,0,self.folder,self.reader.atomic_write_bytes,writer=writer)
            self.assertEqual(len(first),4)
            metrics={}
            with patch.object(writer,"WAL_SOFT_BYTES",1),patch.object(writer,"WAL_HARD_BYTES",1):
                with self.assertRaisesRegex(self.transfer.ReceiveWriterError,"WAL 被长时间读取"):
                    self.transfer.receive(self.dest,package,self.book,0,self.md5,self.variant,self.expected,1,self.folder,self.reader.atomic_write_bytes,writer=writer,metrics=metrics)
                self.assertFalse(writer._db.in_transaction)
                self.assertEqual(metrics["persist_wal_guard_checks"],1)
                self.assertFalse(list(self.folder.glob("c0001-*.json")))
                self.assertEqual(self.dest.stats()["references"],8)
                old.rollback()
                second=self.transfer.receive(self.dest,package,self.book,0,self.md5,self.variant,self.expected,1,self.folder,self.reader.atomic_write_bytes,writer=writer,metrics=metrics)
                self.assertEqual(len(second),4)
                self.assertEqual(self.dest.stats()["references"],16)

    def test_direct_pool_request_ignores_proxy_and_refuses_redirect(self):
        target_calls=[]
        class Target(BaseHTTPRequestHandler):
            def log_message(self,*a):pass
            def do_GET(self):
                target_calls.append(self.path);self.send_response(200);self.end_headers();self.wfile.write(b"wrong")
        target=ThreadingHTTPServer(("127.0.0.1",0),Target);tt=threading.Thread(target=target.serve_forever,daemon=True);tt.start()
        class Source(BaseHTTPRequestHandler):
            def log_message(self,*a):pass
            def do_GET(self):
                if "redirect" in self.path:
                    self.send_response(302);self.send_header("Location",f"http://127.0.0.1:{target.server_port}/not-the-configured-peer")
                    self.end_headers()
                else:self.send_response(200);self.end_headers();self.wfile.write(b"direct")
        source=ThreadingHTTPServer(("127.0.0.1",0),Source);st=threading.Thread(target=source.serve_forever,daemon=True);st.start()
        lib=self.reader.Library(self.root/"network-reader");base=f"http://127.0.0.1:{source.server_port}"
        try:
            with patch.dict(os.environ,http_proxy="http://127.0.0.1:9",HTTP_PROXY="http://127.0.0.1:9",no_proxy="",NO_PROXY=""):
                data,headers=lib._tts_get_bytes(base,"/pool-transfer?ok=1")
                self.assertEqual(data,b"direct")
                self.assertGreater(headers["pool_headers_wall_ms"],0)
                self.assertGreaterEqual(headers["pool_body_wall_ms"],0)
                lib.sync_jobs["wire-test"]={"id":"wire-test","status":"running","total":1,"done":0}
                lib.sync_job_ids.append("wire-test")
                self.assertEqual(lib._fetch_pool_chunks("wire-test",base,self.book,0,self.md5,self.variant,[self.detail["chunks"][0]]),b"direct")
                stats=lib.get_active_sync_job()["job"]["pool_transfer"]
                self.assertEqual((stats["http_timed_requests"],stats["http_body_bytes"],stats["wire_bytes"]),(1,6,6))
                self.assertGreater(stats["http_headers_wall_ms"],0)
                self.assertGreaterEqual(stats["http_body_wall_ms"],0)
                self.assertNotIn("first_monotonic",stats)
                with self.assertRaises(self.reader.ApiError) as exc:lib._tts_get_bytes(base,"/pool-transfer?redirect=1")
                self.assertEqual(exc.exception.extra["remote_status"],302);self.assertEqual(target_calls,[])
        finally:
            source.shutdown();target.shutdown();source.server_close();target.server_close();st.join(5);tt.join(5)
