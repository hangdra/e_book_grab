"""Bounded Reader download prefetch against actual isolated Opus recipes."""
from contextlib import closing
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import socket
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
        return lib,job,voice

    def run_voice(self,lib,job,voice):
        lib._download_voice("j",job,dict(name="fixture"),"http://127.0.0.1",dict(book_md5="fixture"),voice)

    def test_real_pack_overlap_single_writer_and_resume_no_repeat(self):
        lib,job,voice=self.configure()
        owner=threading.get_ident();network=[];writers=[];next_read=threading.Event()
        def fetch(base,path,**kw):
            ids=[int(i) for i in parse_qs(urlsplit(path).query)["chunks"][0].split(",")]
            network.append((threading.get_ident(),ids))
            if len(network)==2:next_read.set()
            return self.transfer.export(self.lib,self.book,0,self.variant,ids,self.md5),{}
        receive=self.transfer.receive
        def persist(*a,**kw):
            writers.append(threading.get_ident())
            if len(writers)==1:self.assertTrue(next_read.wait(2),"next package was not fetched before the first publication")
            return receive(*a,**kw)
        with patch.object(lib,"_tts_get_bytes",side_effect=fetch),patch.object(self.transfer,"receive",side_effect=persist),patch.object(self.assets.AssetPool,"_decode",side_effect=AssertionError("no decode during transfer")):
            self.run_voice(lib,job,voice)
            self.assertEqual(voice["downloaded_chunks"],12);self.assertEqual(voice["failed"] if "failed" in voice else 0,0)
            self.assertEqual(len(network),3);self.assertEqual(writers,[owner]*3)
            self.assertEqual(network[0][0],owner);self.assertTrue(all(t!=owner for t,_ in network[1:]))
            self.assertEqual(job["pool_transfer"]["prefetch_hits"],2)
            self.assertEqual(job["pool_transfer"]["committed_chunks"],12)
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
                self.assertEqual(lib._tts_get_bytes(base,"/pool-transfer?ok=1")[0],b"direct")
                with self.assertRaises(self.reader.ApiError) as exc:lib._tts_get_bytes(base,"/pool-transfer?redirect=1")
                self.assertEqual(exc.exception.extra["remote_status"],302);self.assertEqual(target_calls,[])
        finally:
            source.shutdown();target.shutdown();source.server_close();target.server_close();st.join(5);tt.join(5)
