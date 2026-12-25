"""SQL-derived historical正文 retirement; actual isolated audio and HTTP only."""
import hashlib,json,os,sqlite3,unittest
from pathlib import Path
from contextlib import closing
from unittest.mock import patch
from uuid import uuid4
from tests import test_tts_canonical_snapshot as fixture
from tests import test_pool_migration_apply as afixture

class RetirementTests(unittest.TestCase):
    setUp=fixture.CanonicalSnapshotTests.setUp
    identity=fixture.CanonicalSnapshotTests.identity
    ingest=fixture.CanonicalSnapshotTests.ingest
    make_chunk=afixture.MigrationApplyTests.make_chunk

    def test_exact_historical_body_retirement_preserves_corpus_and_restore(self):
        import numpy as np
        from novel_tts.services import pool_corpus,retirement
        from novel_tts.platform import audio
        from novel_tts.api.reader import router
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        lib=self.lib;self.np=np;self.audio=audio
        first=self.ingest(self.raw);self.key=first["book_id"];self.meta=lib._read_book(self.key)
        self.sentences=self.meta["chapters"]["0"]["sentences"];self.variant="v_test"
        self.folder=lib.locate(self.key)/"voices"/self.variant/"chapters";self.folder.mkdir(parents=True)
        voices=lib._empty_voices();voices["voices"][self.variant]=lib._variant_meta("test","Test",1.,"mock",2);voices["default"]=self.variant;lib._save_voices(self.key,voices)
        ap,mp,sp,m=self.make_chunk();original_audio=ap.read_bytes();original_manifest=mp.read_bytes()
        cp=pool_corpus.pending_chunk(self.folder.parent/"partial",0,0,self.meta["chapters"]["0"]["hash"],"cfg",24000,"wav",0)
        asset=cp.put((0,0),"a"*64,"b"*64,0,np.full(1000,.1,np.float32),seed=42)
        old_geometry=self.meta["chapters"];old_path=lib.locate(self.key)/"book.json";old_bytes=old_path.read_bytes()
        second=self.ingest(self.new);current=second["book_id"]
        app=FastAPI();app.include_router(router)
        token="local-test-token";payload=dict(work_id=self.work,book_id=self.key,book_md5=first["book_md5"],protected_ids=[current])
        url="/api/v1/reader/internal/canonical-retire"
        with patch.dict(os.environ,EBOOK_LOCAL_REVISION_TOKEN=token), TestClient(app,client=("127.0.0.1",1234)) as client:
            self.assertEqual(client.post(url,json=payload).status_code,403)
            headers={"X-Local-Revision-Token":token}
            protected=client.post(url,json=dict(payload,protected_ids=[current,self.key]),headers=headers).json();self.assertFalse(protected["retired"])
            self.assertTrue(lib.try_acquire_generation_slot())
            try:self.assertEqual(client.post(url,json=payload,headers=headers).status_code,409)
            finally:lib.release_generation_slot()
            self.assertEqual(old_path.read_bytes(),old_bytes)
            bad=client.post(url,json=dict(payload,book_md5="f"*32),headers=headers);self.assertFalse(bad.json()["retired"])
            res=client.post(url,json=payload,headers=headers);self.assertEqual(res.status_code,200,res.text);self.assertEqual(len(res.json()["retired"]),1,res.text)
            compact=lib._read_book(self.key);self.assertTrue(compact["retired"])
            self.assertTrue(all("sentences" not in x for x in compact["chapters"].values()))
            self.assertTrue(all(t.encode("utf8") not in old_path.read_bytes() for t in self.sentences))
            self.assertEqual(ap.read_bytes(),original_audio);self.assertEqual(mp.read_bytes(),original_manifest)
            self.assertEqual(cp.get_all()[(0,0)]["asset_id"],asset["asset_id"])
            self.assertIn(1,cp.pool.lookup([(1,0,"a"*64)],24000,fmt="wav",bitrate=0))
            self.assertEqual(lib.status(self.key,self.variant)["chapters"][0]["chunks_done"],1)
            self.assertEqual(lib.chapter_detail(self.key,0,self.variant)["chunks_done"],1)
            self.assertEqual(lib.chunk_audio_file(self.key,0,0,self.variant)[0].read_bytes(),original_audio)
            with self.assertRaises(ValueError):lib.ebook_download(self.key)
            from novel_tts.assets.model import VoiceAsset
            with self.assertRaises(ValueError):lib._prepare_book_job(self.key,None,VoiceAsset("test","test","preset"),1.,False,"mock",lib.reader_profile())
            self.assertEqual(lib._read_book(current)["md5"],second["book_md5"])
            self.assertTrue(client.post(url,json=payload,headers=headers).json()["retired"][0]["already_retired"])
        self.assertEqual(self.ingest(self.raw)["book_id"],self.key)
        self.assertEqual(lib._read_book(self.key)["chapters"],old_geometry)
        self.assertEqual(ap.read_bytes(),original_audio)
        self.assertEqual(cp.get_all()[(0,0)]["asset_id"],asset["asset_id"])

    def test_real_gateway_authority_protects_current_and_retires_only_selected(self):
        import socket,threading,time,uvicorn,requests
        from fastapi import FastAPI
        from novel_tts.api.reader import router
        from ebook_crawler.config import Settings
        from ebook_crawler.service import LibraryService
        from ebook_crawler.server import AdminServer,AdminHandler
        authority=self.root/"authority";svc=LibraryService(Settings(data_dir=authority,web_dir=authority),start_workers=False)
        snap=svc.canonical_import(self.raw.decode("utf8"),"test",source="migration")
        self.work=snap["work_id"];old=self.ingest(snap["text"].encode("utf8"),canonical_revision=snap["revision"])
        self.assertEqual(old["book_id"],snap["book_id"])
        app=FastAPI();app.include_router(router)
        sock=socket.socket(socket.AF_INET,socket.SOCK_STREAM);sock.bind(("127.0.0.1",0));port=sock.getsockname()[1]
        worker=uvicorn.Server(uvicorn.Config(app,host="127.0.0.1",port=port,log_level="error",lifespan="off"))
        admin=AdminServer(("127.0.0.1",0),AdminHandler,svc,authority)
        wt=threading.Thread(target=lambda:worker.run(sockets=[sock]),daemon=True);at=threading.Thread(target=admin.serve_forever,daemon=True)
        wt.start();at.start()
        try:
            deadline=time.monotonic()+5
            while not worker.started and time.monotonic()<deadline:time.sleep(.02)
            self.assertTrue(worker.started)
            with patch.object(admin.local_speech,"proxy_target",return_value=("127.0.0.1",port)),patch.dict(os.environ,EBOOK_LOCAL_REVISION_TOKEN=admin.local_speech.revision_token):
                base=f"http://127.0.0.1:{admin.server_port}"
                body=dict(work_id=self.work,book_id=old["book_id"],book_md5=old["book_md5"],confirm=True)
                endpoint=base+"/api/local-books/retire"
                self.assertEqual(requests.post(endpoint,json=dict(body,confirm=False),timeout=5).status_code,400)
                self.assertEqual(requests.post(endpoint,json=body,timeout=5).status_code,409)
                self.assertEqual(requests.post(base+"/api/v1/reader/internal/canonical-retire",json=body,timeout=5).status_code,403)
                current=svc.canonical_commit(self.work,snap["revision"],snap["text"].replace("\u7b2c\u4e8c\u53e5","\u4fee\u8ba2\u53e5"))
                self.assertNotEqual(current["book_id"],old["book_id"])
                self.assertEqual(requests.post(endpoint,json=body,headers={"Origin":"https://outside.example"},timeout=5).status_code,403)
                res=requests.post(endpoint,json=body,timeout=5);self.assertEqual(res.status_code,200,res.text)
                self.assertTrue(self.lib._read_book(old["book_id"])["retired"])
                self.assertEqual(svc.canonical_snapshot(self.work)["book_id"],current["book_id"])
        finally:
            admin.shutdown();admin.server_close();worker.should_exit=True;wt.join(5);at.join(5);sock.close()

    def test_independent_old_source_and_atomic_failure_preserved(self):
        from novel_tts.services import retirement
        lib=self.lib;first=self.ingest(self.raw);book=first["book_id"]
        path=lib.locate(book)/"book.json";before=path.read_bytes()
        with patch.object(lib,"_atomic_write_json",side_effect=OSError("fault")):
            with self.assertRaises(OSError):retirement.retire(lib,self.work,[],book,first["book_md5"])
        self.assertEqual(path.read_bytes(),before)
        independent=lib.import_text_book("separate.txt",self.new,name="test");rid=independent["book_id"];meta=lib._read_book(rid)
        src=Path(independent["file"]);raw=src.read_bytes()
        result=retirement.retire(lib,lib._work_id(meta),[],rid,meta["md5"])
        self.assertFalse(result["retired"]);self.assertEqual(src.read_bytes(),raw)
        self.assertFalse(lib._read_book(rid).get("retired"))
