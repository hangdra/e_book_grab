"""Immutable SQLite shard source + actual isolated HTTP Range experiment."""
from contextlib import closing
import hashlib
import copy
import os
import secrets
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from importlib.util import find_spec
import json
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from tests import test_corpus_transfer_v2 as fixtures


@unittest.skipUnless(find_spec("numpy") and find_spec("soundfile"),"optional audio dependencies")
class ShardSourceTest(unittest.TestCase):
    def setUp(self):
        from novel_tts.services import corpus_shard_v1 as shard
        from reader_app import pool_shard_transport as transport
        self.shard,self.transport=shard,transport
        f=fixtures.CorpusTransferV2Test("test_exact_original_packs_deterministic_and_cross_chapter_dedupe")
        self.addCleanup(f.doCleanups);f.setUp()
        self.fx=f;self.f=f.f
        self.payload=dict(f.payload,revision="",known_packs=[])
        self.spool=self.f.root/"shard-spool";self.spool.mkdir()
        self.store=shard.ShardStore()
        self.addCleanup(self.clear_store)

    def clear_store(self):
        for key in list(self.store.packages):
            self.store.release(self.f.book,key)

    def get_file(self,reply,name):
        lease=self.store.lease(self.f.book,reply["package_id"])
        path=self.spool/name
        with path.open("wb") as file:
            for block in lease.chunks():file.write(block)
        self.assertEqual(path.stat().st_size,reply["bytes"])
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),reply["sha256"])
        return path

    def verify_shard(self,path,reply):
        shard=self.shard;f=self.f
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro&immutable=1",uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            self.assertEqual(db.execute("PRAGMA application_id").fetchone()[0],shard.APPLICATION_ID)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0],1)
            self.assertEqual(db.execute("PRAGMA page_size").fetchone()[0],4096)
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0],"delete")
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0],"ok")
            self.assertEqual(set(db.execute("SELECT type,name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'")),{
                             ("table","packs"),("table","manifest")})
            docs=db.execute("SELECT doc FROM manifest").fetchall();self.assertEqual(len(docs),1)
            self.assertIsInstance(docs[0][0],bytes)
            doc=json.loads(docs[0][0]);self.assertEqual(doc["protocol"],shard.FORMAT)
            self.assertEqual(doc["book_md5"],self.fx.book_md5);self.assertEqual(doc["book_id"],f.book)
            self.assertEqual(doc["variant"],f.variant);self.assertEqual(doc["revision"],"")
            self.assertEqual(sorted(doc["packs"]),reply["pack_ids"])
            self.assertEqual(doc["missing"],reply["missing"])
            self.assertEqual([tuple((c["chapter"],c["chapter_md5"],[m["chunk"] for m in c["chunks"]])) for c in doc["chapters"]],
                [(c["chapter"],c["md5"],c["chunks"]) for c in reply["selected"]])
            rows=list(db.execute("SELECT id,blob,rate,count,format,bitrate,bytes FROM packs ORDER BY id"))
            self.assertEqual([row[0] for row in rows],reply["missing"])
            with closing(f.corpus.get_pool()._checkpoint_connection()) as src:
                for row in rows:
                    self.assertEqual(tuple(row),tuple(src.execute("SELECT id,blob,rate,count,format,bitrate,bytes FROM packs WHERE id=?",(row[0],)).fetchone()))
                    self.assertEqual(hashlib.sha256(row[1]).hexdigest(),row[0])
        return doc

    def test_exact_immutable_two_tables_and_known_pack_elision(self):
        f=self.f;shard=self.shard;src=f.corpus.get_pool();before=src.stats()
        with patch.object(f.assets.AssetPool,"_decode",side_effect=AssertionError("no codec during source shard")),\
             patch.object(f.audio,"save_encoded",side_effect=AssertionError("no re-encoding")):
            start=time.perf_counter();p=self.store.prepare(f.lib,f.book,self.payload);build=time.perf_counter()-start
            q=self.store.prepare(f.lib,f.book,self.payload)
        try:
            self.assertEqual(p["sha256"],q["sha256"])
            d=self.verify_shard(self.get_file(p,"all.sqlite3"),p)
            self.assertEqual(len(d["chapters"]),2);self.assertEqual(sum(len(c["chunks"]) for c in d["chapters"]),8)
            used=[{x["asset_id"] for c in ch["chunks"] for x in c["pool"]["parts"]} for ch in d["chapters"]]
            self.assertTrue(used[0]&used[1],"fixture must share actual packs")
            self.assertEqual(set(d["assets"]),used[0]|used[1])
            self.assertEqual(p["pack_ids"],p["missing"])
            known=p["pack_ids"][:max(1,len(p["pack_ids"])//2)]
            half=self.store.prepare(f.lib,f.book,dict(self.payload,known_packs=known))
            try:
                hdoc=self.verify_shard(self.get_file(half,"half.sqlite3"),half)
                self.assertEqual(half["pack_ids"],p["pack_ids"]);self.assertEqual(set(half["missing"]),set(p["pack_ids"])-set(known))
                self.assertEqual(hdoc["assets"],d["assets"]);self.assertEqual(hdoc["packs"],d["packs"])
            finally:self.store.release(f.book,half["package_id"])
            meta=self.store.prepare(f.lib,f.book,dict(self.payload,known_packs=p["pack_ids"]))
            try:
                mdoc=self.verify_shard(self.get_file(meta,"metadata.sqlite3"),meta)
                self.assertEqual(meta["missing"],[]);self.assertEqual(mdoc["chapters"],d["chapters"])
                # SQLite page granularity can mask tiny BLOB savings.
                self.assertLessEqual(meta["bytes"],p["bytes"])
            finally:self.store.release(f.book,meta["package_id"])
            self.assertEqual(src.stats(),before)
            from novel_tts.services import corpus_transfer_v2
            zipstore=corpus_transfer_v2.PackageStore()
            start=time.perf_counter();z=zipstore.prepare(f.lib,f.book,self.fx.payload);zipbuild=time.perf_counter()-start
            zipstore.release(f.book,z["package_id"])
            print(f"actual 2ch/8 blocks/unique {len(p['pack_ids'])} packs: SQLite {p['bytes']} B build {build*1000:.2f}ms; ZIP {z['bytes']} B {zipbuild*1000:.2f}ms; all-known metadata shard {meta['bytes']} B")
        finally:
            for reply in (p,q):self.store.release(f.book,reply["package_id"])

    def test_stale_and_bounds_and_failed_construction_cleanup(self):
        f=self.f;shard=self.shard
        for bad in [dict(self.payload,book_md5="0"*32),dict(self.payload,revision="changed"),
                    dict(self.payload,known_packs=["x"*64]),
                    dict(self.payload,known_packs=["a"*64]*2),
                    dict(self.payload,chapters=[dict(chapter=0,md5="0"*32,chunks=[0])])]:
            with self.assertRaises(f.transfer.TransferError):self.store.prepare(f.lib,f.book,bad)
        self.assertFalse(self.store.packages)
        with patch.object(shard,"TARGET_BYTES",1):
            p=self.store.prepare(f.lib,f.book,self.payload)
        try:self.assertEqual(p["selected"],[dict(chapter=0,md5=self.fx.md5s[0],chunks=[0])])
        finally:self.store.release(f.book,p["package_id"])
        seen=[]
        def bad_export(_lib,_book,_payload,path):
            seen.append(path);path.write_bytes(b"incomplete")
            raise OSError("fixture build interruption")
        with patch.object(shard,"export_file",side_effect=bad_export):
            with self.assertRaises(OSError):self.store.prepare(f.lib,f.book,self.payload)
        self.assertFalse(seen[0].exists());self.assertEqual(self.store.building,0)
        with patch.object(shard.shutil,"disk_usage",return_value=SimpleNamespace(free=1)):
            with self.assertRaises(Exception):self.store.prepare(f.lib,f.book,self.payload)
        self.assertFalse(self.store.packages)

    def make_http(self,*,drop=True,key=None,corrupt=False):
        shard=self.shard;f=self.f;store=self.store
        calls=[];drop_once=[drop];cancel=threading.Event();force_cancel=[False]
        class Handler(BaseHTTPRequestHandler):
            def answer(self,data,status=200):
                raw=json.dumps(data).encode()
                self.send_response(status);self.send_header("Content-Length",str(len(raw)))
                self.send_header("Content-Type","application/json");self.end_headers();self.wfile.write(raw)
            def payload(self):return json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            def do_POST(self):
                try:
                    p=self.payload()
                    if self.path.endswith("/chapters"):
                        calls.append("details");self.answer(shard.describe(f.lib,f.book,p))
                    elif self.path.endswith("/pool-shard-v1/catalog"):
                        calls.append("catalog");self.answer(shard.describe_catalog(f.lib,f.book,p))
                    elif self.path.endswith("/pool-shard-v1"):
                        calls.append("prepare");self.answer(store.prepare(f.lib,f.book,p))
                    else:self.answer({},404)
                except ValueError as exc:self.answer({"error":str(exc)},400)
            def do_GET(self):
                if self.path.endswith("/capabilities"):
                    calls.append("cap");self.answer(shard.capabilities());return
                token=self.path.rsplit("/",1)[-1]
                try:lease=store.lease(f.book,token,self.headers.get("Range"),self.headers.get("If-Range"))
                except shard.package.PackageExpired:self.answer({},410);return
                except shard.package.BadRange:self.answer({},416);return
                calls.append("range" if self.headers.get("Range") else "get")
                self.send_response(lease.status)
                for k,v in lease.headers.items():self.send_header(k,v)
                self.send_header("X-Pool-Shard-SHA256",lease.headers["X-Pool-Package-SHA256"])
                self.send_header("Content-Type","application/vnd.sqlite3");self.end_headers()
                try:
                    for b in lease.chunks():
                        if force_cancel[0]:
                            self.wfile.write(b[:1]);self.wfile.flush();cancel.set();self.close_connection=True
                            self.connection.shutdown(1);return
                        if drop_once[0]:
                            drop_once[0]=False
                            self.wfile.write(b[:max(1,len(b)//2)]);self.wfile.flush();self.close_connection=True
                            self.connection.shutdown(1);return
                        if corrupt:
                            b=bytes([b[0]^1])+b[1:]
                        self.wfile.write(b)
                except OSError:pass
                finally:lease.close()
            def do_DELETE(self):
                calls.append("release");self.answer(store.release(f.book,self.path.rsplit("/",1)[-1]))
            def log_message(self,*args):pass
        http=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        threading.Thread(target=http.serve_forever,daemon=True).start()
        self.addCleanup(http.server_close);self.addCleanup(http.shutdown)
        return self.transport.ShardClient(f"http://127.0.0.1:{http.server_port}",trusted_proof_key=key),calls,cancel,force_cancel

    def test_actual_http_range_resume_and_cancel_cleanup(self):
        client,calls,cancel,force_cancel=self.make_http()
        cap=client.capabilities();self.assertEqual(cap["protocol"],self.shard.FORMAT)
        reply=client.prepare(self.f.book,self.payload)
        # Full pack catalog is available before any payload bytes: caller can
        # atomically reserve missing SHA or reprepare without redundant ones.
        self.assertEqual(calls,["cap","prepare"]);self.assertEqual(reply["pack_ids"],reply["missing"])
        with client.download(self.f.book,self.payload,reply,self.spool) as downloaded:
            old=downloaded.path
            self.assertEqual(downloaded.resume_requests,1)
            self.assertEqual(downloaded.bytes,reply["bytes"])
            self.verify_shard(old,reply)
            self.assertFalse(self.store.packages,"source released immediately after successful receipt")
            moved=self.spool/"adopted.sqlite3";old.rename(moved)
        self.assertTrue(moved.is_file());self.assertFalse(old.exists())
        self.assertEqual(calls.count("range"),1)
        reply=client.prepare(self.f.book,self.payload);force_cancel[0]=True
        from reader_app.pool_download_v2 import Deferred
        with self.assertRaises(Deferred):
            client.download(self.f.book,self.payload,reply,self.spool,allowed=lambda:not cancel.is_set())
        self.assertFalse(self.store.packages)
        self.assertEqual(list(self.spool.iterdir()),[moved])
        for gate in (self.transport._SPOOLS,self.transport._NETWORK):
            self.assertEqual(gate.free,gate.limit);self.assertFalse(gate.waiters)
        print("actual HTTP: pre-GET catalog, forced disconnect, exact Range resume, source release, moved immutable file preserved, cancellation no leftovers")

    def test_actual_http_reserve_adopt_ingest_cross_scope_no_physical_duplicate(self):
        from novel_tts.services.corpus_shard_store import (
            ExperimentalShardStore,selection_contract,ReprepareRequired,ReservationBusy)
        f=self.f;client,calls,_,_=self.make_http()
        self.assertEqual(client.capabilities()["protocol"],self.shard.FORMAT)
        received=ExperimentalShardStore(f.root/"shard-registry")
        self.addCleanup(received.close)
        first=client.prepare(f.book,self.payload)
        def contract(prepared,scope,offset=0):
            plans={}
            for row in prepared["selected"]:
                ci=row["chapter"];detail=f.lib.chapter_detail(f.book,ci,f.variant)
                chunks={r["index"]:r for r in detail["chunks"]}
                plans[ci]=dict(md5=row["md5"],local_chapter=ci+offset,
                               expected={i:chunks[i] for i in row["chunks"]})
            return selection_contract(scope,f.book,self.fx.book_md5,"",f.variant,plans)
        reservation=received.reserve(contract(first,"book-a"),first["pack_ids"],source_missing=first["missing"])
        # A concurrent client's already pending missing SHA must block another
        # reservation before transfer; do not advertise uncommitted SHA known.
        concurrent=client.prepare(f.book,self.payload)
        try:
            with self.assertRaises(ReservationBusy):
                received.reserve(contract(concurrent,"book-b",2),concurrent["pack_ids"],source_missing=concurrent["missing"])
        finally:client.release(f.book,concurrent)
        self.assertEqual(calls.count("get"),0)
        with client.download(f.book,self.payload,first,self.spool) as downloaded:
            before=downloaded.path
            self.assertEqual(downloaded.resume_requests,1)
            staged=received.adopt(reservation,before,downloaded.sha256,downloaded.bytes)
            result=received.ingest(staged)
            self.assertEqual(result["missing_packs"],len(first["missing"]))
            self.assertEqual(len(result["owners"]),8);self.assertFalse(result["cleanup_pending"])
            self.assertIsNotNone(result["new_shard"])
        self.assertFalse(before.exists(),"transport removes its hardlink after adoption")
        committed=[*received.shards_dir.iterdir()];self.assertEqual(len(committed),1)
        for owner,ci,i in result["owners"]:
            manifest=received.read_owner(owner);self.assertEqual((manifest["chapter"],manifest["chunk"]),(ci,i))
            for part in manifest["pool"]["parts"]:
                blob,asset,pack=received.read_asset(part["asset_id"])
                with closing(f.corpus.get_pool()._checkpoint_connection()) as src:
                    self.assertEqual(blob,src.execute("SELECT blob FROM packs WHERE id=?",(pack["id"],)).fetchone()[0])
        # A second local book referring to exact same pack SHA gets explicit
        # reprepare request before any source BLOB transfer.
        initial=client.prepare(f.book,self.payload)
        try:
            with self.assertRaises(ReprepareRequired) as caught:
                received.reserve(contract(initial,"book-b",2),initial["pack_ids"],source_missing=initial["missing"])
            known=list(caught.exception.known)
            self.assertEqual(known,first["pack_ids"])
        finally:client.release(f.book,initial)
        payload=dict(self.payload,known_packs=known)
        second=client.prepare(f.book,payload)
        self.assertEqual(second["missing"],[])
        res2=received.reserve(contract(second,"book-b",2),second["pack_ids"],source_missing=second["missing"])
        with client.download(f.book,payload,second,self.spool) as d:
            second_result=received.ingest(received.adopt(res2,d.path,d.sha256,d.bytes))
        self.assertIsNone(second_result["new_shard"]);self.assertEqual(second_result["missing_packs"],0)
        self.assertEqual(second_result["reused_packs"],len(known));self.assertEqual(len(second_result["owners"]),8)
        self.assertEqual(list(received.shards_dir.iterdir()),committed)
        with sqlite3.connect(received.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM packs").fetchone()[0],len(known))
            self.assertEqual(db.execute("SELECT count(*) FROM refs").fetchone()[0],32)
        self.assertFalse(self.store.packages);self.assertFalse(list(self.spool.iterdir()))
        print(f"actual HTTP+shard registry: 8 blocks / 16 refs each scope, {len(known)} unique pack locators, one physical shard; exact known reprepare, zero duplicate BLOB rows")

    def test_catalog_preflight_no_blob_and_exact_prepare(self):
        client,calls,_,_=self.make_http(drop=False)
        client.capabilities()
        original=self.shard.package._rows
        def no_blobs(db,table,columns,ids):
            if columns=="id,blob":raise AssertionError("catalog cannot read compressed bytes")
            return original(db,table,columns,ids)
        with patch.object(self.shard.package,"_rows",side_effect=no_blobs):
            catalog=client.catalog(self.f.book,self.payload)
        self.assertEqual(calls,["cap","catalog"])
        self.assertFalse(self.store.packages)
        payload=dict(self.payload,chapters=catalog["selected"],known_packs=catalog["pack_ids"],
                     catalog_sha256=catalog["catalog_sha256"])
        prepared=client.prepare(self.f.book,payload)
        self.assertEqual(prepared["missing"],[])
        self.assertEqual(prepared["catalog_sha256"],catalog["catalog_sha256"])
        with client.download(self.f.book,payload,prepared,self.spool) as d:
            self.verify_shard(d.path,prepared)
        self.assertEqual(calls,["cap","catalog","prepare","get","release"])
        with self.assertRaises(self.f.transfer.TransferError):
            self.store.prepare(self.f.lib,self.f.book,dict(payload,catalog_sha256="0"*64))
        self.assertFalse(self.store.packages)

    def test_signed_source_streamed_resume_and_tampering(self):
        from novel_tts.services import corpus_shard_proof as proof
        key=secrets.token_bytes(32)
        self.store=self.shard.ShardStore(proof_key=key)
        client,calls,_,_=self.make_http(key=key)
        client.capabilities()
        reply=client.prepare(self.f.book,self.payload)
        signed=proof.verify_receipt(reply,key)
        for name,value in [("bytes",reply["bytes"]+1),("variant","tampered"),
                           ("sha256","0"*64),("selected",[]),("missing",[])]:
            altered=copy.deepcopy(reply);altered[name]=value
            with self.assertRaises(ValueError):proof.verify_receipt(altered,key)
        with self.assertRaises(ValueError):proof.verify_receipt(reply,secrets.token_bytes(32))
        altered=copy.deepcopy(reply);altered["proof"]["payload"]["manifest_sha256"]="0"*64
        with self.assertRaises(ValueError):proof.verify_receipt(altered,key)
        with client.download(self.f.book,self.payload,reply,self.spool) as d:
            self.assertEqual(d.resume_requests,1)
            self.assertEqual(d.sha256,reply["sha256"]);self.assertEqual(d.proof,reply)
            st=d.path.stat()
            self.assertEqual(d.stream_identity,(st.st_size,st.st_dev,st.st_ino,st.st_mtime_ns,st.st_ctime_ns))
            if self.transport.fcntl is not None:
                self.assertIsNotNone(d.guard_fd)
                self.assertTrue(self.transport.is_verified_download(d))
                self.assertFalse(self.transport.is_verified_download(copy.copy(d)))
                old=d.sha256;d.sha256="0"*64
                self.assertFalse(self.transport.is_verified_download(d));d.sha256=old
                d.proof["proof"]["payload"]["manifest_sha256"]="0"*64
                self.assertFalse(self.transport.is_verified_download(d))
                d.proof=copy.deepcopy(reply)
                self.assertTrue(self.transport.is_verified_download(d))
                fd=os.open(d.path,os.O_RDONLY)
                try:
                    with self.assertRaises(BlockingIOError):
                        self.transport.fcntl.flock(fd,self.transport.fcntl.LOCK_EX|self.transport.fcntl.LOCK_NB)
                finally:os.close(fd)
            with closing(sqlite3.connect(d.path.resolve().as_uri()+"?mode=ro&immutable=1",uri=True)) as db:
                raw=db.execute("SELECT doc FROM manifest").fetchone()[0]
                self.assertEqual(hashlib.sha256(raw).hexdigest(),signed["manifest_sha256"])
            self.assertFalse(self.store.packages)
        self.assertIsNone(d.guard_fd);self.assertFalse(self.transport.is_verified_download(d));self.assertFalse(list(self.spool.iterdir()))
        # Correct source proof cannot authenticate a corrupted body.
        client,_,_,_=self.make_http(key=key,drop=False,corrupt=True)
        client.capabilities()
        prepared=client.prepare(self.f.book,self.payload)
        with self.assertRaisesRegex(self.transport.ShardTransportError,"SHA256"):
            client.download(self.f.book,self.payload,prepared,self.spool)
        self.assertFalse(self.store.packages);self.assertFalse(list(self.spool.iterdir()))
        # Tampered proof is caught prior to issuing payload GET.
        client,calls,_,_=self.make_http(key=key,drop=False)
        client.capabilities();prepared=client.prepare(self.f.book,self.payload)
        prepared["proof"]["hmac_sha256"]="0"*64
        with self.assertRaises(ValueError):client.download(self.f.book,self.payload,prepared,self.spool)
        self.assertNotIn("get",calls);self.assertFalse(self.store.packages)

    @unittest.skipUnless(find_spec("fastapi"),"Reader-only Mac; exact store/lease real HTTP fixture above")
    def test_actual_fastapi_experimental_router(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from novel_tts.api.corpus_shard import router
        app=FastAPI();app.include_router(router)
        with patch.object(self.shard,"store",self.store):
            client=TestClient(app)
            path="/api/v1/reader/books/"+self.f.book+"/pool-shard-v1"
            cap=client.get("/api/v1/reader/pool-shard-v1/capabilities")
            self.assertEqual(cap.json()["protocol"],self.shard.FORMAT)
            r=client.post(path,json=self.payload);self.assertEqual(r.status_code,200,r.text[:500])
            p=r.json();url=path+"/"+p["package_id"]
            a=client.get(url,headers={"Range":"bytes=0-1023"})
            b=client.get(url,headers={"Range":"bytes=1024-","If-Range":a.headers["etag"]})
            self.assertEqual((a.status_code,b.status_code),(206,206))
            self.assertEqual(hashlib.sha256(a.content+b.content).hexdigest(),p["sha256"])
            self.assertEqual(client.delete(url).status_code,200)
            self.assertEqual(client.get(url).status_code,410)
