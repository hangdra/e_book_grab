"""Multi-chapter compressed package, byte-range resume and real HTTP fixture."""
import hashlib
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from importlib.util import find_spec
import io
import json
import os
from contextlib import closing
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.request
import zipfile

from tests import test_corpus_transfer as fixtures


@unittest.skipUnless(find_spec("numpy") and find_spec("soundfile"),"optional audio dependencies")
class CorpusTransferV2Test(unittest.TestCase):
    def setUp(self):
        from novel_tts.services import library, corpus_transfer_v2 as v2
        self.v2=v2
        self.enterContext(patch.dict(os.environ,EBOOK_POOL_TRANSFER_MODE="v2"))
        f=fixtures.CorpusTransferTest("test_actual_compressed_roundtrip_no_codec_in_transfer")
        self.addCleanup(f.doCleanups);self.f=f
        register=library.register
        # Register two chapters in the first, isolated registration. Both
        # share exact text/audio so cross-chapter pack dedup is measurable.
        def two(book,name,chapters,**kwargs):
            kwargs["total"]=2
            return register(book,name,[*chapters,dict(chapters[0],index=1,title="第二章")],**kwargs)
        with patch.object(library,"register",side_effect=two):
            f.setUp()
        meta=f.lib._read_book(f.book)
        self.book_md5=meta["md5"];self.md5s=[meta["chapters"][str(i)]["md5"] for i in (0,1)]
        groups=[f.lines[i:i+2] for i in range(0,len(f.lines),2)]
        results={}
        f.synth.synthesize_groups_streaming(groups,f.voice,auto_markup=False,
            partial_dir=f.lib._variant_dir(f.book,f.variant)/"partial",
            group_keys=[(1,i) for i in range(len(groups))],
            checkpoint_factory=lambda *args:f.corpus.pending_chunk(*args,fmt="opus",bitrate=24000),
            on_group=lambda i,r:results.update({i:r}))
        for i,group in enumerate(groups):
            f.lib._save_chunk(f.book,f.variant,meta,1,i,i*2,group,results[i],
                              f.voice,1.,2,{"format":"opus","bitrate":24000})
        self.payload=dict(voice=f.variant,book_md5=self.book_md5,
                          chapters=[dict(chapter=i,md5=self.md5s[i],chunks=[0,1,2,3]) for i in (0,1)])

    def acquire(self,store,package,header=None,etag=None,book=None):
        return store.lease(book or self.f.book,package["package_id"],header,etag)

    def all_bytes(self,store,package,header=None,etag=None):
        lease=self.acquire(store,package,header,etag)
        return lease.status,lease.headers,b"".join(lease.chunks())

    def test_exact_original_packs_deterministic_and_cross_chapter_dedupe(self):
        f=self.f;v2=self.v2;store=v2.PackageStore()
        src=f.corpus.get_pool();before=src.stats()
        with patch.object(f.assets.AssetPool,"_decode",side_effect=AssertionError("no codec during transport")),\
             patch.object(f.audio,"save_encoded",side_effect=AssertionError("no encoder during transport")):
            start=time.perf_counter()
            first=store.prepare(f.lib,f.book,self.payload)
            end=time.perf_counter()
            second=store.prepare(f.lib,f.book,self.payload)
        try:
            self.assertEqual(first["sha256"],second["sha256"])
            code,h,raw=self.all_bytes(store,first)
            self.assertEqual(code,200);self.assertEqual(len(raw),first["bytes"])
            self.assertEqual(hashlib.sha256(raw).hexdigest(),first["sha256"])
            self.assertEqual(json.loads(json.dumps(first["selected"])),self.payload["chapters"])
            with zipfile.ZipFile(io.BytesIO(raw)) as z,closing(src._checkpoint_connection()) as db:
                doc=json.loads(z.read("manifest.json"))
                self.assertEqual(doc["book_md5"],self.book_md5)
                self.assertEqual(doc["protocol"],v2.FORMAT);self.assertEqual(len(doc["chapters"]),2)
                ids=[{p["asset_id"] for m in c["chunks"] for p in m["pool"]["parts"]} for c in doc["chapters"]]
                self.assertTrue(ids[0]&ids[1],"fixture needs real reused assets")
                self.assertEqual(set(doc["assets"]),ids[0]|ids[1])
                for pid in doc["packs"]:
                    self.assertEqual(z.read("packs/"+pid+".bin"),db.execute("SELECT blob FROM packs WHERE id=?",(pid,)).fetchone()[0])
                self.assertLess(len(doc["packs"]),sum(len(x) for x in ids))
            self.assertEqual(src.stats(),before)
            print(f"v2 two chapters, eight blocks, {first['bytes']} bytes, export {(end-start)*1000:.1f} ms; exact dedup/immutable SHA")
        finally:
            for p in (first,second):store.release(f.book,p["package_id"])

    def test_range_resume_over_actual_http_and_bounded_expiry(self):
        f=self.f;v2=self.v2;clock=[0.]
        store=v2.PackageStore(slots=1,ttl=40,clock=lambda:clock[0])
        # Actual fixed-length HTTP streaming with the same lease/range contract
        # as the FastAPI adapter below; Reader-only Mac has no FastAPI package.
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                token=self.path.rsplit("/",1)[-1]
                try:lease=store.lease(f.book,token,self.headers.get("Range"),self.headers.get("If-Range"))
                except v2.BadRange as e:
                    self.send_response(416);self.send_header("Content-Range",f"bytes */{e.size}");self.end_headers();return
                except v2.PackageExpired:
                    self.send_error(410);return
                self.send_response(lease.status)
                for k,v in lease.headers.items():self.send_header(k,v)
                self.end_headers()
                try:
                    for data in lease.chunks():self.wfile.write(data)
                finally:lease.close()
            def log_message(self,*args):pass
        http=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        th=threading.Thread(target=http.serve_forever,daemon=True);th.start()
        self.addCleanup(http.server_close);self.addCleanup(http.shutdown)
        op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        package=store.prepare(f.lib,f.book,self.payload)
        uri=f"http://127.0.0.1:{http.server_port}/"+package["package_id"]
        try:
            with self.assertRaises(v2.PackageBusy):store.prepare(f.lib,f.book,self.payload)
            with self.assertRaises(v2.PackageMissing):self.acquire(store,package,book="other")
            etag='"'+package["sha256"]+'"';mid=package["bytes"]//2
            with op.open(urllib.request.Request(uri,headers={"Range":f"bytes=0-{mid-1}"}),timeout=10) as r:
                a=r.read();self.assertEqual(r.status,206);self.assertEqual(r.headers["ETag"],etag)
            clock[0]=10
            # Exact package survives an unrelated source deletion/change; no
            # source file/SQLite access during the GET phase.
            with patch.object(f.lib,"_read_book",side_effect=AssertionError("GET must not re-read SQL/book")):
                with op.open(urllib.request.Request(uri,headers={"Range":f"bytes={mid}-","If-Range":etag}),timeout=10) as r:
                    b=r.read();self.assertEqual(r.status,206)
            self.assertEqual(hashlib.sha256(a+b).hexdigest(),package["sha256"])
            code,_,whole=self.all_bytes(store,package,"bytes=4-","old-etag")
            self.assertEqual(code,200);self.assertEqual(whole,a+b)
            with self.assertRaises(v2.BadRange):self.acquire(store,package,"bytes=999999999999-")
            with self.assertRaises(v2.BadRange):self.acquire(store,package,"bytes=0-1,2-3")
            clock[0]=51
            with self.assertRaises(v2.PackageExpired):self.acquire(store,package)
            self.assertFalse(store.packages)
        finally:store.release(f.book,package["package_id"])

    def test_partial_bound_and_reject_stale_or_corrupt(self):
        f=self.f;v2=self.v2;store=v2.PackageStore()
        with patch.object(v2,"TARGET_BYTES",1):
            p=store.prepare(f.lib,f.book,self.payload)
        try:self.assertEqual(p["selected"],[dict(chapter=0,md5=self.md5s[0],chunks=[0])])
        finally:store.release(f.book,p["package_id"])
        for bad in [dict(self.payload,book_md5="0"*32),dict(self.payload,revision="bad"),
                    dict(self.payload,chapters=[dict(chapter=1,md5="0"*32,chunks=[0])]),
                    dict(self.payload,chapters=[dict(chapter=1,md5=self.md5s[1],chunks=[0,0])])]:
            with self.assertRaises(f.transfer.TransferError):store.prepare(f.lib,f.book,bad)
        self.assertFalse(store.packages);self.assertEqual(store.building,0)

    def test_disk_headroom_and_explicit_capability_only(self):
        from reader_app import pool_download_v2 as client
        f=self.f;v2=self.v2
        store=v2.PackageStore()
        with patch.object(v2.shutil,"disk_usage",return_value=SimpleNamespace(free=1)):
            with self.assertRaises(v2.PackageBusy):store.prepare(f.lib,f.book,self.payload)
        self.assertEqual(store.building,0);self.assertFalse(store.packages)
        lib=f.reader.Library(f.root/"low-space")
        self.assertTrue(client.enabled())
        with patch.dict(os.environ,EBOOK_POOL_TRANSFER_MODE="v1"):
            self.assertFalse(client.enabled())
            with patch.object(lib,"_tts_get_json",side_effect=AssertionError("default v1 must not negotiate v2")):
                self.assertFalse(client.execute(lib,"job",{},{},"http://127.0.0.1",{},f.folder,{}, {},[],"",lambda t:"",
                    on_result=lambda *a:None,on_error=lambda *a:None))
        for status in (404,405):
            with patch.object(lib,"_tts_get_json",side_effect=f.reader.ApiError(502,"old",{"remote_status":status})):
                self.assertIsNone(client.capabilities(lib,"http://127.0.0.1"))
        for status in (302,503):
            with patch.object(lib,"_tts_get_json",side_effect=f.reader.ApiError(502,"not legacy",{"remote_status":status})):
                with self.assertRaises(f.reader.ApiError):client.capabilities(lib,"http://127.0.0.1")
        with patch.object(lib,"_tts_get_json",return_value={"protocol":"bad"}):
            with self.assertRaises(f.reader.ApiError):client.capabilities(lib,"http://127.0.0.1")
        with patch.object(client.shutil,"disk_usage",return_value=SimpleNamespace(free=1)),             patch.object(lib,"_tts_post_json",side_effect=AssertionError("low space cannot request network")):
            with self.assertRaises(f.reader.ApiError):
                client._open_package(lib,"job","http://127.0.0.1",dict(book_id=f.book,book_md5=self.book_md5,revision=""),f.variant,
                    self.payload["chapters"],v2.capabilities(),lambda:True)
        for gate in (client._SLOTS,client._NETWORK,client._PARSE):
            self.assertEqual(gate.free,gate.limit);self.assertFalse(gate.waiters)

    def test_actual_multichapter_reader_transport_resume_and_no_duplicate(self):
        from reader_app import pool_download_v2 as client
        f=self.f;v2=self.v2;store=v2.PackageStore()
        counts={};events=[];drop_once=[True];old=[False];next_prepared=threading.Event();trigger=[None]
        def note(key):
            counts[key]=counts.get(key,0)+1
        class Handler(BaseHTTPRequestHandler):
            def payload(self):
                return json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            def answer(self,value,status=200):
                b=json.dumps(value).encode()
                self.send_response(status);self.send_header("Content-Type","application/json");self.send_header("Content-Length",str(len(b)))
                self.end_headers();self.wfile.write(b)
            def do_GET(self):
                try:
                    if self.path.endswith("/capabilities"):
                        note("capabilities")
                        if old[0]:self.answer({},404)
                        else:self.answer(v2.capabilities())
                        return
                    if self.path.endswith("/chapters"):
                        note("catalog");self.answer(f.lib.chapter_catalog(f.book));return
                    token=self.path.rsplit("/",1)[-1]
                    lease=store.lease(f.book,token,self.headers.get("Range"),self.headers.get("If-Range"))
                    note("range" if self.headers.get("Range") else "get")
                    self.send_response(lease.status)
                    for k,v in lease.headers.items():self.send_header(k,v)
                    self.end_headers()
                    try:
                        for data in lease.chunks():
                            if drop_once[0]:
                                drop_once[0]=False
                                self.wfile.write(data[:max(1,len(data)//2)]);self.wfile.flush();self.close_connection=True
                                self.connection.shutdown(1);return
                            self.wfile.write(data)
                    finally:lease.close()
                except (OSError,BrokenPipeError):pass
            def do_POST(self):
                try:
                    body=self.payload()
                    if self.path.endswith("/chapters"):
                        note("bulk");self.answer(v2.describe(f.lib,f.book,body))
                    elif self.path.endswith("/pool-transfer-v2"):
                        note("prepare");events.append(body["chapters"]);self.answer(store.prepare(f.lib,f.book,body))
                        if trigger[0] is not None and counts["prepare"]>=trigger[0]:next_prepared.set()
                    else:self.answer({},404)
                except ValueError as exc:self.answer({"detail":str(exc)},400)
            def do_DELETE(self):
                note("release");self.answer(store.release(f.book,self.path.rsplit("/",1)[-1]))
            def log_message(self,*args):pass
        http=ThreadingHTTPServer(("127.0.0.1",0),Handler);th=threading.Thread(target=http.serve_forever,daemon=True);th.start()
        self.addCleanup(http.server_close);self.addCleanup(http.shutdown)
        lib=f.reader.Library(f.root/"v2-reader")
        base=f"http://127.0.0.1:{http.server_port}"
        job_id="v2-job";job=dict(id=job_id,status="running");lib.sync_jobs[job_id]=job
        audio=f.folder;index={};chapter_map={};result=[];errors=[]
        tasks=[dict(index=i,remote_index=i,md5=self.md5s[i],title=f"章{i}") for i in (0,1)]
        def run():
            return client.execute(lib,job_id,job,dict(name="fixture"),base,dict(book_md5=self.book_md5),
                audio,index,chapter_map,tasks,f.variant,lambda t:f.book,
                voice_id="test",voice_name="test",voice_key="legacy",
                on_result=lambda task,row:result.append((task["index"],row)),on_error=lambda task,error:errors.append(error))
        with patch.object(client,"_pool_backend",return_value=(f.dest,f.assets.materialize_manifest,f.dest.root)),             patch.object(lib,"_pool_transfer_support",return_value=f.transfer):
            self.assertTrue(run())
            self.assertFalse(errors);self.assertEqual([x[1]["downloaded_chunks"] for x in result],[4,4])
            self.assertEqual(counts["prepare"],1);self.assertEqual(counts["bulk"],1)
            self.assertEqual(len(events[0]),2);self.assertEqual(counts["range"],1)
            self.assertEqual(counts["release"],1);self.assertFalse(store.packages)
            self.assertEqual(f.dest.stats()["references"],16)
            self.assertEqual(len(chapter_map),2)
            self.assertEqual(job["pool_transfer"]["v2_resume_requests"],1)
            result.clear()
            # second invocation verifies local occurrence geometry and performs
            # no further source BLOB requests / writes.
            self.assertTrue(run());self.assertEqual([x[1]["skipped"] for x in result],[True,True])
            self.assertEqual(counts["prepare"],1)
            old[0]=True;self.assertFalse(run());self.assertEqual(counts["prepare"],1)
            old[0]=False
            # Actual outer _download_voice route, force sender package split
            # and block first SQL admission until next HTTP package prepared.
            # This proves genuine read-ahead overlap, not merely two threads.
            job2=dict(id="outer",status="running",remote_book_id=f.book,mode="missing")
            voice=dict(voice_id="test",voice_name="test",variant_id=f.variant,tasks=list(tasks))
            job2["voices"]=[voice];lib.sync_jobs["outer"]=job2
            book2=dict(id="local2",name="fixture",audio_dir=str(f.root/"outer.readaloud"))
            real_commit=f.transfer.receive_prepared;first=[True]
            trigger[0]=counts["prepare"]+2
            def overlap(*args,**kwargs):
                if first[0]:
                    first[0]=False
                    self.assertTrue(next_prepared.wait(5),"next network package didn't overlap the held receiver")
                return real_commit(*args,**kwargs)
            with patch.object(v2,"TARGET_BYTES",1),patch.object(f.transfer,"receive_prepared",side_effect=overlap):
                lib._download_voice("outer",job2,book2,base,dict(book_md5=self.book_md5),voice)
            self.assertEqual(voice["done"],2);self.assertEqual(voice["downloaded_chunks"],8)
            self.assertEqual(voice["tasks"],[]);self.assertFalse(store.packages)
            self.assertEqual(f.dest.stats()["references"],32)
            # A new job cancels while a lookahead package is already prepared.
            # No new refs; both sender/receiver ephemeral slots are released.
            job3=dict(id="cancel",status="running",remote_book_id=f.book,mode="missing")
            voice3=dict(voice_id="test",voice_name="test",variant_id=f.variant,tasks=list(tasks))
            job3["voices"]=[voice3];lib.sync_jobs["cancel"]=job3
            book3=dict(id="local3",name="fixture",audio_dir=str(f.root/"cancel.readaloud"))
            next_prepared.clear();trigger[0]=counts["prepare"]+2
            def cancel(*args,**kwargs):
                self.assertTrue(next_prepared.wait(5),"lookahead didn't start before cancellation")
                job3["cancel_requested"]=True
                return real_commit(*args,**kwargs)
            with patch.object(v2,"TARGET_BYTES",1),patch.object(f.transfer,"receive_prepared",side_effect=cancel):
                with self.assertRaises(f.reader.SyncCancelled):
                    lib._download_voice("cancel",job3,book3,base,dict(book_md5=self.book_md5),voice3)
            self.assertEqual(f.dest.stats()["references"],32)
            self.assertFalse(store.packages)
            for gate in (client._SLOTS,client._NETWORK,client._PARSE):
                self.assertEqual(gate.free,gate.limit);self.assertFalse(gate.waiters)
        print("v2 actual Reader + LAN HTTP fixture: both chapters in one package, interrupted body resumed via Range, exact 16 refs, repeat no download, explicit 404 fallback; outer voice sync read-ahead overlap and cancel cleanup")

    @unittest.skipUnless(find_spec("fastapi"),"Mac Reader-only environment; stdlib HTTP lease fixture tested")
    def test_actual_fastapi_route(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from novel_tts.api.reader import router
        v2=self.v2;f=self.f;app=FastAPI();app.include_router(router)
        store=v2.PackageStore()
        with patch.object(v2,"store",store):
            client=TestClient(app)
            cap=client.get("/api/v1/reader/pool-transfer-v2/capabilities")
            self.assertEqual(cap.json()["protocol"],v2.FORMAT)
            path="/api/v1/reader/books/"+f.book+"/pool-transfer-v2"
            r=client.post(path,json=self.payload);self.assertEqual(r.status_code,200,r.text[:500])
            p=r.json();url=path+"/"+p["package_id"]
            a=client.get(url,headers={"Range":"bytes=0-1023"})
            b=client.get(url,headers={"Range":"bytes=1024-","If-Range":a.headers["etag"]})
            self.assertEqual((a.status_code,b.status_code),(206,206))
            self.assertEqual(hashlib.sha256(a.content+b.content).hexdigest(),p["sha256"])
            self.assertEqual(client.delete(url).status_code,200)
            self.assertEqual(client.get(url).status_code,410)
