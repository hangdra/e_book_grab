"""Actual unified HTTP Reader-only source, strict and original v1 compatibility."""
import hashlib
import json
from pathlib import Path
import threading
import unittest
from unittest.mock import patch
import os
from contextlib import closing
import sqlite3
from urllib.request import urlopen

from tests.test_corpus_transfer import CorpusTransferTest
from ebook_crawler.config import Settings
from ebook_crawler.service import LibraryService
from ebook_crawler.server import AdminServer,AdminHandler


class ReaderShardSourceTest(unittest.TestCase):
    def setUp(self):
        f=CorpusTransferTest("test_actual_compressed_roundtrip_no_codec_in_transfer")
        self.addCleanup(f.doCleanups);f.setUp();self.f=f
        self.enterContext(patch.dict(os.environ,EBOOK_POOL_SHARD_SOURCE="1"))
        self.service=LibraryService(Settings(data_dir=f.root/"unified",web_dir=f.root),start_workers=False)
        self.addCleanup(self.service.shutdown)
        server=AdminServer(("127.0.0.1",0),AdminHandler,self.service,f.root/"unified")
        self.server=server
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        self.enterContext(patch.object(server.local_speech,"proxy_target",return_value=None))
        # Direct-mount production rollout was canceled. Only this table-top
        # fixture mounts the retired source and planner integration explicitly.
        from ebook_crawler import server as gateway,local_books
        from reader_app import shard_source_gateway
        from urllib.parse import urlsplit
        original_proxy=gateway.proxy_tts_request
        original_catalog=local_books.tts_catalog_rows
        def fixture_proxy(handler):
            if shard_source_gateway.dispatch(handler,urlsplit(handler.path).path):return
            return original_proxy(handler)
        def fixture_catalog(server):
            return shard_source_gateway.catalog_overlay(server,original_catalog(server))
        self.enterContext(patch.object(gateway,"proxy_tts_request",side_effect=fixture_proxy))
        self.enterContext(patch.object(local_books,"tts_catalog_rows",side_effect=fixture_catalog))
        self.enterContext(patch("reader_app.mounted_corpus.open_catalog",return_value=None))
        self.enterContext(patch("reader_app.shard_reader_source._reader_pool_roots",return_value=[f.dest.root]))
        self.base=f"http://127.0.0.1:{server.server_port}"
        self.snap=self.service.canonical_import("第一章 正文\n"+"".join(f.lines)+"\n","fixture",source="migration")
        book=server.library.link_canonical(self.snap["work_id"])["book"]
        row=server.library.get_book_raw(book["id"])
        folder=server.library.resolve_audio(row);folder.mkdir(parents=True,exist_ok=True)
        self.folder=folder
        self.assertEqual(self.snap["book_md5"],f.lib._read_book(f.book)["md5"])
        rows=f.transfer.receive(f.dest,f.package(),f.book,0,f.md5,f.variant,f.expected,0,folder,f.reader.atomic_write_bytes)
        index=dict(book_id=self.snap["book_id"],book_md5=self.snap["book_md5"],voice_id=f.voice.voice_id,
                   variant_id=f.variant,voice_name="fixture",chapters=[dict(index=0,md5=f.md5,title="第一章 正文",chunks=list(rows.values()))])
        (folder/"index.json").write_text(json.dumps(index),encoding="utf8")
        self.payload=dict(book_md5=self.snap["book_md5"],revision=self.snap["revision"],voice=f.variant,
                          chapters=[dict(chapter=0,md5=f.md5,chunks=[0,1,2,3])])

    def test_unified_http_reader_source_and_original_v1(self):
        from reader_app.pool_shard_transport import ShardClient
        f=self.f;b=self.snap["book_id"];p=self.payload
        base=self.base+"/api/v1/reader/books/"+b
        client=ShardClient(self.base)
        self.assertTrue(client.capabilities()["catalog_preflight"])
        with urlopen(self.base+"/api/v1/reader/books") as r:
            self.assertTrue(next(x for x in json.load(r)["books"] if x["book_id"]==b)["reader_source_only"])
        with urlopen(base+"/chapters") as r:self.assertEqual(json.load(r)["chapters"][0]["md5"],f.md5)
        with urlopen(base+"/chapters/0?voice="+f.variant) as r:
            detail=json.load(r);self.assertEqual(detail["chunks_done"],4,detail)
        cat=client.catalog(b,p)
        payload=dict(p,chapters=cat["selected"],catalog_sha256=cat["catalog_sha256"])
        reply=client.prepare(b,payload)
        tmp=f.root/"wire";tmp.mkdir()
        with client.download(b,payload,reply,tmp) as d,closing(sqlite3.connect(d.path)) as db:
            for pk,blob in db.execute("SELECT id,blob FROM packs"):
                self.assertEqual(hashlib.sha256(blob).hexdigest(),pk)
                with closing(f.dest._checkpoint_connection()) as src:
                    self.assertEqual(blob,src.execute("SELECT blob FROM packs WHERE id=?",(pk,)).fetchone()[0])
        with urlopen(base+"/chapters/0/pool-transfer?voice="+f.variant+"&chunks=0,1,2,3&md5="+f.md5) as r:
            raw=r.read()
        manifests,assets,packs,blobs=f.transfer._load_bundle(raw,b,0,f.md5,f.variant,f.expected)
        self.assertEqual(len(manifests),4);self.assertEqual(set(blobs),set(reply["pack_ids"]))
        self.assertFalse(list(tmp.iterdir()))

    def test_actual_download_all_entry_point(self):
        import time
        from reader_app import mounted_corpus,pool_download_v2,pool_download_shard
        from reader_app.shelf import Shelf
        f=self.f
        service=LibraryService(Settings(data_dir=f.root/"entry",web_dir=f.root),start_workers=False)
        self.addCleanup(service.shutdown)
        local=Shelf(f.root/"entry"/"reader",canonical_service=service)
        pool=f.root/"entry-pool";pool.mkdir()
        provider=mounted_corpus.ProductionShardCatalog(pool,local.dir/"readaloud");self.addCleanup(provider.close)
        remote=local.add_service(dict(name="Reader source",url=self.base))["service"]
        with (patch.object(mounted_corpus,"open_catalog",side_effect=lambda create=False:provider if create else None),
              patch.object(mounted_corpus,"enabled",return_value=True),
              patch.object(pool_download_v2,"execute",side_effect=pool_download_shard.execute),
              patch.dict(os.environ,EBOOK_POOL_TRANSFER_MODE="shard")):
            started=local.download_all_from_service(remote["id"],self.snap["book_id"])
            self.assertIsNotNone(started["job"],started)
            job=started["job"];book=started["book"]
            deadline=time.monotonic()+12
            while time.monotonic()<deadline:
                job=local.get_sync_job(book["id"],job["id"])["job"]
                if job.get("status") not in ("running","queued","pausing","paused"):break
                time.sleep(.05)
            self.assertIn(job.get("status"),("done","completed"),job)
            self.assertEqual(job.get("failed"),0,job)
            self.assertEqual(len(provider._owners),4)
            self.assertFalse((pool/"pool.sqlite3").exists())
        actual=service.canonical_snapshot(book["id"])
        self.assertEqual(actual["book_md5"],self.snap["book_md5"])
        self.assertEqual(actual["book_id"],self.snap["book_id"])

    def test_pinned_origin_missing_signature_and_capability_fail_closed(self):
        import secrets
        from reader_app import shard_source_gateway,mounted_corpus,pool_download_shard
        from reader_app.pool_shard_transport import ShardClient,ShardTransportError
        from synthesis.src.novel_tts.services import corpus_shard_v1,corpus_shard_proof
        key=secrets.token_bytes(32);client=ShardClient(self.base,trusted_proof_key=key,require_proof=True)
        unsigned=corpus_shard_v1.ShardStore()
        with patch.object(shard_source_gateway,"_STORE",unsigned):
            client.capabilities()
            with self.assertRaisesRegex(ShardTransportError,"未收到认证签名"):
                client.prepare(self.snap["book_id"],self.payload)
            self.assertFalse(unsigned.packages)
        dispatch=shard_source_gateway.dispatch;calls=[]
        def old(handler,path):
            calls.append(path)
            if path=="/api/v1/reader/pool-shard-v1/capabilities":
                handler._send_json(404,{"detail":"old"});return True
            return dispatch(handler,path)
        with (patch.object(shard_source_gateway,"dispatch",side_effect=old),
              patch.object(mounted_corpus,"enabled",return_value=True),
              patch.dict(os.environ,EBOOK_POOL_SHARD_TRUST_JSON=json.dumps({self.base:key.hex()}))):
            self.assertEqual(corpus_shard_proof.trusted_key(self.base),key)
            self.assertIsNone(corpus_shard_proof.trusted_key("http://127.0.0.1:1"))
            with self.assertRaisesRegex(self.f.reader.ApiError,"拒绝旧协议降级"):
                pool_download_shard.execute(None,"test",{}, {},self.base,{},self.folder,{}, {},[],"",lambda _:None,
                    on_result=lambda *_:None,on_error=lambda *_:None)
        self.assertEqual(calls,["/api/v1/reader/pool-shard-v1/capabilities"])

    def test_actual_planner_mount_resume_and_reader_source_reexport(self):
        self._planner_roundtrip(legacy=False)

    def test_actual_capability_404_v1_wire_local_mount(self):
        self._planner_roundtrip(legacy=True)

    def _planner_roundtrip(self,legacy):
        from reader_app import mounted_corpus, pool_download_shard
        from synthesis.src.novel_tts.services import corpus_shard_v1,corpus_shard_proof
        import secrets
        from reader_app.shelf import Shelf
        from reader_app.shard_reader_source import ReaderSource
        from reader_app import shard_source_gateway
        f=self.f
        local_service=LibraryService(Settings(data_dir=f.root/"receiver",web_dir=f.root),start_workers=False)
        self.addCleanup(local_service.shutdown)
        local=Shelf(f.root/"receiver"/"reader",canonical_service=local_service)
        snap=local_service.canonical_import(self.snap["text"],self.snap["name"],source="migration")
        book=local.link_canonical(snap["work_id"])["book"];row=local.get_book_raw(book["id"])
        audio=local.resolve_audio(row);audio.mkdir(parents=True,exist_ok=True)
        pool_root=f.root/"receiver-pool";pool_root.mkdir()
        provider=mounted_corpus.ProductionShardCatalog(pool_root,local.dir/"readaloud")
        self.addCleanup(provider.close)
        job={"id":"fixture","status":"running","pinned_book_id":snap["book_id"],"pinned_book_md5":snap["book_md5"]}
        local.sync_jobs["fixture"]=job
        identity=dict(snap["identity"],book_id_candidate=snap["book_id"])
        tasks=[dict(index=0,remote_index=0,md5=f.md5,title="第一章 正文")]
        index={};chapter_map={};success=[];failed=[]
        def run():
            return pool_download_shard.execute(local,"fixture",job,row,self.base,identity,audio,index,chapter_map,
                tasks,f.variant,lambda _:self.snap["book_id"],voice_id=f.voice.voice_id,voice_name="fixture",
                on_result=lambda task,result:success.append(result),on_error=lambda task,e:failed.append(str(e)))
        key=secrets.token_bytes(32)
        dispatch=shard_source_gateway.dispatch
        calls=[]
        def gateway(handler,path):
            calls.append(path)
            if legacy and path=="/api/v1/reader/pool-shard-v1/capabilities":
                handler._send_json(404,{"detail":"old source"});return True
            return dispatch(handler,path)
        with (patch.object(shard_source_gateway,"dispatch",side_effect=gateway),
              patch.object(mounted_corpus,"open_catalog",side_effect=lambda create=False:provider if create else None),
              patch.object(mounted_corpus,"enabled",return_value=True),
              patch.object(shard_source_gateway,"_STORE",corpus_shard_v1.ShardStore(proof_key=key)),
              patch.dict(os.environ,EBOOK_POOL_SHARD_TRUST_JSON=json.dumps({} if legacy else {self.base:key.hex()}))):
            self.assertTrue(run());self.assertFalse(failed,failed)
            self.assertEqual(success[-1]["downloaded_chunks"],4)
            self.assertFalse(list(audio.glob("c*.json")))
            self.assertEqual(len(provider.list_scope(str(audio.resolve()))),4)
            before=set(provider.shards_dir.iterdir())
            self.assertTrue(run());self.assertEqual(success[-1]["downloaded_chunks"],0)
            self.assertEqual(set(provider.shards_dir.iterdir()),before)
        if legacy:
            self.assertTrue(any(path.endswith("/pool-transfer") for path in calls))
            self.assertFalse(any(path.endswith("/pool-shard-v1/catalog") for path in calls))
            self.assertEqual(job["pool_transfer_protocol"],"v1")
        else:
            self.assertTrue(any(path.endswith("/pool-shard-v1/catalog") for path in calls))
            self.assertEqual(job["pool_transfer_protocol"],"shard")
        # Mounted source (not the original central provider) returns original
        # compressed assets to old peers without copying to central or codec.
        source=ReaderSource(local,snap["book_id"],catalog=provider)
        detail=source.chapter_detail(0,f.variant)
        self.assertEqual(detail["chunks_done"],4,detail)
        blob=shard_source_gateway._v1(source,0,f.variant,f.md5,[0,1,2,3])
        _,_,_,packs=f.transfer._load_bundle(blob,snap["book_id"],0,f.md5,f.variant,f.expected)
        self.assertEqual(len(packs),len(provider._locators))
        self.assertFalse((pool_root/"pool.sqlite3").exists())
        # Same mounted authority exported as a new immutable SQLite shard. The
        # source geometry, current SQL text and raw original packs are unchanged.
        p=dict(self.payload,revision=snap["revision"])
        cat=corpus_shard_v1.describe_catalog(source,snap["book_id"],p)
        store=corpus_shard_v1.ShardStore(proof_key=key)
        prepared=store.prepare(source,snap["book_id"],dict(p,chapters=cat["selected"],catalog_sha256=cat["catalog_sha256"]))
        self.assertEqual(set(prepared["pack_ids"]),set(packs))
        corpus_shard_proof.verify_receipt(prepared,key)
        lease=store.lease(snap["book_id"],prepared["package_id"])
        raw=b"".join(lease.chunks())
        self.assertEqual(hashlib.sha256(raw).hexdigest(),prepared["sha256"])
        store.release(snap["book_id"],prepared["package_id"])

if __name__=="__main__":unittest.main()
