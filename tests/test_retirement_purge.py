"""Explicit targeted old-scope purge: real isolated Opus/SQLite references, no GPU."""
import json,sqlite3,unittest
from contextlib import closing
from unittest.mock import patch
from tests import test_tts_canonical_snapshot as fixture
from tests import test_pool_migration_apply as afixture

class PurgeTests(unittest.TestCase):
    setUp=fixture.CanonicalSnapshotTests.setUp
    identity=fixture.CanonicalSnapshotTests.identity
    ingest=fixture.CanonicalSnapshotTests.ingest
    make_chunk=afixture.MigrationApplyTests.make_chunk

    def prepare(self):
        import numpy as np
        from novel_tts.services import pool_corpus,failure_store,retirement_purge
        from novel_tts.platform import audio
        self.np=np;self.audio=audio;self.purge=retirement_purge;lib=self.lib
        old=self.ingest(self.raw);self.key=old["book_id"];self.digest=old["book_md5"];self.meta=lib._read_book(self.key)
        self.sentences=self.meta["chapters"]["0"]["sentences"];self.variant="v_test"
        self.folder=lib.locate(self.key)/"voices"/self.variant/"chapters";self.folder.mkdir(parents=True)
        voices=lib._empty_voices();voices["voices"][self.variant]=lib._variant_meta("test","Test",1.,"mock",1);voices["default"]=self.variant;lib._save_voices(self.key,voices)
        self.ap,self.mp,self.sp,self.m=self.make_chunk(first=0,count=1)
        ap,mp,sp,m=self.make_chunk(chunk=1,first=1,count=1)
        def checkpoint(folder,chunk,raw):return pool_corpus.pending_chunk(folder,0,chunk,lib._hash_sentences([raw]),"cfg",24000,"wav",0)
        scope=self.folder.parent/"partial";self.cp=checkpoint(scope,0,self.sentences[0]);self.cp2=checkpoint(scope,1,self.sentences[1]);self.pool=self.cp.pool
        wave=np.full(1000,.12,np.float32);self.unique=self.cp.put((0,0),"a"*64,"b"*64,0,wave,seed=42)["asset_id"]
        wave2=np.full(1000,.2,np.float32);self.shared=self.cp2.put((0,0),"c"*64,"d"*64,0,wave2,seed=42)["asset_id"]
        self.other=checkpoint(self.root/"another"/"partial",0,self.sentences[1]);self.other.put((0,0),"c"*64,"d"*64,0,wave2,seed=42,asset_id=self.shared)
        # A distinct published virtual old asset. It has no current playback
        # reference, but a manual quality audit still explicitly refers to it.
        recipe=self.pool.prepare(np.full(1000,.3,np.float32),24000,[dict(start=0,count=1000,key="e"*64,reuse_key="f"*64,variant_slot=0)],fmt="wav",bitrate=0)
        owner=pool_corpus.owner(mp);gen="a"*64;self.pool.publish(owner,gen,recipe)
        self.approved=recipe["parts"][0]["asset_id"];recipe.pop("stage",None)
        m.update(storage_kind="pool_manifest_v1",pool_owner=owner,pool_generation=gen,pool=recipe,format="wav",ext="wav")
        mp.write_text(json.dumps(m),encoding="utf8");ap.unlink() # only this fixture's temporary Ogg
        with self.pool._tx() as db:
            db.execute("INSERT INTO quality_approvals VALUES(?,?,?,?,?,?,?,?,?)",("issue","token",owner,gen,0,0,self.approved,"t","{}"))
        orphan=self.pool.prepare(np.full(1000,.4,np.float32),24000,[dict(start=0,count=1000,key="1"*64)],fmt="wav",bitrate=0)
        self.orphan=orphan["parts"][0]["asset_id"];self.pool.discard(orphan)
        # Preserve a real diagnostic WAV referenced by old QC history.
        self.log=self.root/"diagnostic.wav";audio.save_wav(self.log,wave,24000)
        self.failure=failure_store.record(lib._failure_file(),dict(book_id=self.key,book_name="test",variant_id=self.variant,chapter=0,chapter_title="test",chunk=0,sentence_index=0,part_index=0,raw_text=self.sentences[0],text=self.sentences[0],reason="duration_too_long",message="x",attempts=1,retry_count=0,failed_path=str(self.log),task_id="t",batch_id="b"))
        current=self.ingest(self.new);self.current=current["book_id"]
        return self.purge.preview(lib,self.work,self.key,self.digest,[self.current])

    def present(self,asset):
        with closing(sqlite3.connect(self.pool.db_path)) as db:return bool(db.execute("SELECT 1 FROM assets WHERE id=?",(asset,)).fetchone())

    def test_scoped_cleanup_preserves_other_refs_and_quality_and_unrelated_orphan(self):
        plan=self.prepare();self.assertEqual((plan["unique_assets"],plan["protected_assets"],plan["unreferenced_assets"]),(3,2,1),plan)
        with self.assertRaises(ValueError):self.purge.apply(self.lib,self.work,self.key,self.digest,[self.current],"wrong")
        self.assertTrue(self.ap.is_file());self.assertTrue(self.present(self.unique))
        result=self.purge.apply(self.lib,self.work,self.key,self.digest,[self.current],plan["token"])
        self.assertEqual(result["removed_assets"],1);self.assertFalse(self.present(self.unique));self.assertTrue(self.present(self.shared));self.assertTrue(self.present(self.approved));self.assertTrue(self.present(self.orphan))
        self.assertTrue(self.log.is_file());self.assertFalse(self.ap.exists());self.assertIsNone(self.lib.locate(self.key));self.assertIsNotNone(self.lib.locate(self.current));self.assertTrue(self.other.get_all())
        with closing(sqlite3.connect(self.pool.db_path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM keys WHERE asset=?",(self.unique,)).fetchone()[0],0)
            self.assertGreater(db.execute("SELECT count(*) FROM keys WHERE asset=?",(self.shared,)).fetchone()[0],0)
        with closing(sqlite3.connect(self.lib._failure_file())) as db:self.assertEqual(db.execute("SELECT status,resolution,failed_path FROM failures WHERE id=?",(self.failure,)).fetchone(),("resolved","retired_source",str(self.log)))
        self.assertEqual(self.purge.apply(self.lib,self.work,self.key,self.digest,[self.current],plan["token"]),result)
        self.assertEqual(self.purge.preview(self.lib,self.work,self.key,self.digest,[self.current]),result)

    def test_sql_rollback_and_journal_resume(self):
        plan=self.prepare()
        with self.pool._tx() as db:db.execute("CREATE TRIGGER injected BEFORE DELETE ON assets BEGIN SELECT RAISE(ABORT,'failure'); END")
        with self.assertRaises(sqlite3.Error):self.purge.apply(self.lib,self.work,self.key,self.digest,[self.current],plan["token"])
        self.assertTrue(self.present(self.unique));self.assertTrue(self.cp.get_all());self.assertTrue(self.other.get_all())
        self.assertEqual(self.purge.preview(self.lib,self.work,self.key,self.digest,[self.current])["token"],plan["token"])
        with self.pool._tx() as db:db.execute("DROP TRIGGER injected")
        result=self.purge.apply(self.lib,self.work,self.key,self.digest,[self.current],plan["token"])
        self.assertEqual(result["removed_assets"],1);self.assertTrue(self.present(self.shared));self.assertTrue(self.present(self.approved));self.assertTrue(self.present(self.orphan))

    def test_real_main_worker_http_empty_reader_index_and_confirmation(self):
        import os,socket,threading,time,requests,uvicorn
        from fastapi import FastAPI
        from novel_tts.api.reader import router
        from ebook_crawler.config import Settings
        from ebook_crawler.service import LibraryService
        from ebook_crawler.server import AdminServer,AdminHandler
        from reader_app.server import read_json_file,write_json_file
        self.prepare()
        authority=self.root/"authority";svc=LibraryService(Settings(data_dir=authority,web_dir=authority),start_workers=False)
        current=svc.canonical_import(self.new.decode("utf8"),"test",source="migration")
        self.assertEqual(current["book_id"],self.current)
        app=FastAPI();app.include_router(router)
        sock=socket.socket(socket.AF_INET,socket.SOCK_STREAM);sock.bind(("127.0.0.1",0));port=sock.getsockname()[1]
        worker=uvicorn.Server(uvicorn.Config(app,host="127.0.0.1",port=port,log_level="error",lifespan="off"))
        admin=AdminServer(("127.0.0.1",0),AdminHandler,svc,authority)
        doc=read_json_file(admin.library.books_file,{"books":[]});view=dict(id="legacy-audio:"+self.work,work_id=self.work,canonical_ref=self.work,book_id=self.key,tts_book_id=self.key,book_md5=self.digest,book_path="books/absent.txt",audio_dir="readaloud/absent.readaloud")
        doc["legacy_audio_views"]=[view];write_json_file(admin.library.books_file,doc,backup=False)
        wt=threading.Thread(target=lambda:worker.run(sockets=[sock]),daemon=True);at=threading.Thread(target=admin.serve_forever,daemon=True);wt.start();at.start()
        try:
            end=time.monotonic()+5
            while not worker.started and time.monotonic()<end:time.sleep(.02)
            self.assertTrue(worker.started)
            with patch.object(admin.local_speech,"proxy_target",return_value=("127.0.0.1",port)),patch.dict(os.environ,EBOOK_LOCAL_REVISION_TOKEN=admin.local_speech.revision_token):
                base=f"http://127.0.0.1:{admin.server_port}";url=base+"/api/local-books/purge";body=dict(work_id=self.work,book_id=self.key,book_md5=self.digest)
                res=requests.post(url+"/preview",json=body,timeout=5);self.assertEqual(res.status_code,200,res.text);plan=res.json();self.assertEqual(plan["reader_empty_views"],1)
                self.assertEqual(requests.post(url,json=dict(body,confirm=True,token="bad",reader_token=plan["reader_token"]),timeout=5).status_code,409)
                self.assertEqual(read_json_file(admin.library.books_file,{})["legacy_audio_views"],[view]);self.assertTrue(self.ap.exists())
                self.assertEqual(requests.post(base+"/api/v1/reader/internal/canonical-purge",json=body,timeout=5).status_code,403)
                res=requests.post(url,json=dict(body,confirm=True,token=plan["token"],reader_token=plan["reader_token"]),timeout=5);self.assertEqual(res.status_code,200,res.text)
                self.assertEqual(res.json()["removed_assets"],1);self.assertFalse(read_json_file(admin.library.books_file,{})["legacy_audio_views"]);self.assertIsNone(self.lib.locate(self.key));self.assertTrue(self.present(self.shared))
                self.assertEqual(svc.canonical_snapshot(current["work_id"])["book_id"],current["book_id"])
        finally:
            admin.shutdown();admin.server_close();worker.should_exit=True;wt.join(5);at.join(5);sock.close()
