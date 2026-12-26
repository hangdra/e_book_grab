"""Native staging SQLite source, original real Opus; system TEMP only."""
from contextlib import closing
import hashlib
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from importlib.util import find_spec
import json
from pathlib import Path
import secrets
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch
from urllib.request import Request,urlopen

from tests.test_corpus_transfer_v2 import CorpusTransferV2Test


@unittest.skipUnless(find_spec("numpy") and find_spec("soundfile"),"optional Opus fixture")
class CentralStageSourceTest(unittest.TestCase):
    def setUp(self):
        from novel_tts.services import corpus_central_stage as stage
        f=CorpusTransferV2Test("test_exact_original_packs_deterministic_and_cross_chapter_dedupe")
        self.addCleanup(f.doCleanups);f.setUp()
        self.fx=f;self.f=f.f;self.stage=stage
        self.payload=dict(f.payload,revision="",known_packs=[])

    def test_native_source_stage_tables_exact_known_and_signature(self):
        f=self.f;s=self.stage;key=secrets.token_bytes(32)
        store=s.StageStore(proof_key=key)
        self.addCleanup(lambda:[store.release(f.book,k) for k in list(store.packages)])
        source=f.corpus.get_pool();before=source.stats()
        original=s.v2._rows
        def no_blobs(db,table,columns,ids):
            if columns=="id,blob":raise AssertionError("stage source must use native INSERT SELECT")
            return original(db,table,columns,ids)
        t=time.perf_counter()
        with patch.object(s.v2,"_rows",side_effect=no_blobs):
            cat=s.describe_catalog(f.lib,f.book,self.payload)
            payload=dict(self.payload,chapters=cat["selected"],catalog_sha256=cat["catalog_sha256"])
            preflight_ms=(time.perf_counter()-t)*1000;t=time.perf_counter()
            reply=store.prepare(f.lib,f.book,payload)
            build_ms=(time.perf_counter()-t)*1000
        proof=s.verify_receipt(reply,key)
        self.assertEqual(proof["application_id"],s.APPLICATION_ID)
        self.assertEqual(reply["pack_ids"],reply["missing"])
        self.assertEqual(reply["catalog_sha256"],cat["catalog_sha256"])
        def view(receipt,name):
            lease=store.lease(f.book,receipt["package_id"])
            path=f.root/name
            data=b"".join(lease.chunks());path.write_bytes(data)
            self.assertEqual(hashlib.sha256(data).hexdigest(),receipt["sha256"])
            return path
        path=view(reply,"native-stage.sqlite3")
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro&immutable=1",uri=True)) as db:
            self.assertEqual(db.execute("pragma application_id").fetchone()[0],s.APPLICATION_ID)
            self.assertEqual(db.execute("pragma quick_check").fetchone()[0],"ok")
            tables=set(r[0] for r in db.execute("select name from sqlite_schema where type='table'"))
            self.assertEqual(tables,{"packs","pack_meta","assets","refs","manifest"})
            raw=db.execute("select doc from manifest").fetchone()[0];doc=json.loads(raw)
            self.assertNotIn("assets",doc);self.assertNotIn("packs",doc)
            self.assertEqual(hashlib.sha256(raw).hexdigest(),proof["manifest_sha256"])
            self.assertEqual(db.execute("select count(*) from refs").fetchone()[0],16)
            self.assertEqual(sorted(r[0] for r in db.execute("select id from pack_meta")),reply["pack_ids"])
            self.assertEqual(sorted(r[0] for r in db.execute("select id from packs")),reply["missing"])
            with closing(source._checkpoint_connection()) as src:
                for r in db.execute("select * from packs"):
                    self.assertEqual(tuple(r),tuple(src.execute("select * from packs where id=?",(r[0],)).fetchone()))
            for ch in doc["chapters"]:
                for m in ch["chunks"]:
                    expected=[(n,p["asset_id"]) for n,p in enumerate(m["pool"]["parts"])]
                    self.assertEqual(list(db.execute("select position,asset from refs where chapter=? and chunk=? order by position",(ch["chapter"],m["chunk"]))),expected)
        known=reply["pack_ids"]
        second=store.prepare(f.lib,f.book,dict(payload,known_packs=known))
        self.assertEqual(second["missing"],[])
        with closing(sqlite3.connect(view(second,"known-stage.sqlite3"))) as db:
            self.assertEqual(db.execute("select count(*) from packs").fetchone()[0],0)
            self.assertEqual(db.execute("select count(*) from refS").fetchone()[0],16)
        self.assertEqual(source.stats(),before)
        bad=dict(reply,bytes=reply["bytes"]+4096)
        with self.assertRaises(ValueError):s.verify_receipt(bad,key)
        with self.assertRaises(ValueError):store.prepare(f.lib,f.book,dict(payload,catalog_sha256="0"*64))
        print(f"ESC1 native source preflight={preflight_ms:.2f}ms build={build_ms:.2f}ms bytes={reply['bytes']} missing={len(reply['missing'])} refs=16")

    def test_real_http_range_original_native_stage(self):
        s=self.stage;f=self.f;store=s.StageStore()
        self.addCleanup(lambda:[store.release(f.book,k) for k in list(store.packages)])
        receipt=store.prepare(f.lib,f.book,self.payload)
        token=receipt["package_id"]
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                lease=store.lease(f.book,token,self.headers.get("Range"),self.headers.get("If-Range"))
                self.send_response(lease.status)
                for k,v in lease.headers.items():self.send_header(k,v)
                self.end_headers()
                try:
                    for b in lease.chunks():self.wfile.write(b)
                finally:lease.close()
            def log_message(self,*_):pass
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        url=f"http://127.0.0.1:{server.server_port}/stage"
        with urlopen(Request(url,headers={"Range":"bytes=0-1023"})) as r:
            self.assertEqual(r.status,206);first=r.read();etag=r.headers["ETag"]
        with urlopen(Request(url,headers={"Range":"bytes=1024-","If-Range":etag})) as r:
            self.assertEqual(r.status,206);second=r.read()
        self.assertEqual(hashlib.sha256(first+second).hexdigest(),receipt["sha256"])
        self.assertEqual(len(first+second),receipt["bytes"])

    def test_actual_stage_client_streamed_sha_guard_and_resume(self):
        from reader_app.central_stage_transport import CentralStageClient,is_verified_stage_download
        import copy
        import os
        s=self.stage;f=self.f;key=secrets.token_bytes(32);store=s.StageStore(proof_key=key)
        self.addCleanup(lambda:[store.release(f.book,k) for k in list(store.packages)])
        calls=[];drop=[True];corrupt=[False]
        class Handler(BaseHTTPRequestHandler):
            def answer(self,doc,status=200):
                data=json.dumps(doc).encode()
                self.send_response(status);self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(data)));self.end_headers();self.wfile.write(data)
            def do_POST(self):
                p=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path.endswith("/catalog"):
                    calls.append("catalog");self.answer(s.describe_catalog(f.lib,f.book,p))
                else:calls.append("prepare");self.answer(store.prepare(f.lib,f.book,p))
            def do_GET(self):
                if self.path.endswith("/capabilities"):
                    calls.append("cap");self.answer(s.capabilities());return
                token=self.path.rsplit("/",1)[-1]
                lease=store.lease(f.book,token,self.headers.get("Range"),self.headers.get("If-Range"))
                calls.append("range" if self.headers.get("Range") else "get")
                self.send_response(lease.status)
                for k,v in lease.headers.items():self.send_header(k,v)
                self.send_header("Content-Type","application/vnd.sqlite3")
                self.send_header("X-Pool-Stage-SHA256",lease.headers["X-Pool-Package-SHA256"]);self.end_headers()
                try:
                    for block in lease.chunks():
                        if drop[0]:
                            drop[0]=False;self.wfile.write(block[:len(block)//2]);self.wfile.flush()
                            self.close_connection=True;self.connection.shutdown(1);return
                        if corrupt[0]:block=bytes([block[0]^1])+block[1:]
                        self.wfile.write(block)
                except OSError:pass
                finally:lease.close()
            def do_DELETE(self):
                calls.append("release");self.answer(store.release(f.book,self.path.rsplit("/",1)[-1]))
            def log_message(self,*_):pass
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        client=CentralStageClient(f"http://127.0.0.1:{server.server_port}",trusted_key=key)
        client.capabilities();cat=client.catalog(f.book,self.payload)
        payload=dict(self.payload,chapters=cat["selected"],catalog_sha256=cat["catalog_sha256"])
        r=client.prepare(f.book,payload);spool=f.root/"esc1-wire";spool.mkdir()
        with client.download(f.book,payload,r,spool) as d:
            self.assertEqual(d.resume_requests,1);self.assertEqual(d.sha256,r["sha256"])
            self.assertTrue(is_verified_stage_download(d));self.assertFalse(is_verified_stage_download(copy.copy(d)))
            good=d.sha256;d.sha256="f"*64
            self.assertFalse(is_verified_stage_download(d));d.sha256=good
            self.assertTrue(is_verified_stage_download(d));self.assertFalse(store.packages)
            st=d.path.stat();self.assertEqual(d.stream_identity,(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns))
        self.assertFalse(is_verified_stage_download(d));self.assertFalse(list(spool.iterdir()))
        self.assertEqual(calls,["cap","catalog","prepare","get","range","release"])
        corrupt[0]=True;r=client.prepare(f.book,payload)
        with self.assertRaisesRegex(ValueError,"whole-file SHA"):
            client.download(f.book,payload,r,spool)
        self.assertFalse(store.packages);self.assertFalse(list(spool.iterdir()))

if __name__=="__main__":unittest.main()
