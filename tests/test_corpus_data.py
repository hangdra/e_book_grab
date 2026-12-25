"""Corpus data actual worker + authority in isolated temp; no production writes."""
import json,os,socket,threading,time,unittest
from unittest.mock import patch
from tests.test_tts_canonical_snapshot import CanonicalSnapshotTests

class CorpusDataTests(unittest.TestCase):
    setUp=CanonicalSnapshotTests.setUp
    identity=CanonicalSnapshotTests.identity
    ingest=CanonicalSnapshotTests.ingest

    def test_standalone_confirmation_and_source_guard(self):
        from novel_tts.services import retirement_purge as purge, corpus_data,asset_pool
        lib=self.lib
        # Real local upload, exact source and book metadata.
        r=lib.import_text_book("standalone.txt",self.raw,name="standalone")
        book=r["book_id"];meta=lib._read_book(book);digest=meta["md5"]
        self.assertFalse(meta.get("canonical_ref"));source=lib.resolve_novel(meta["source"]["novel_id"])
        pool=asset_pool.AssetPool(lib.pool_corpus.root());root=lib.locate(book)
        plan=purge.preview(lib,"",book,digest,[]);self.assertEqual(plan["source_bytes"],len(self.raw));self.assertEqual(plan["unique_assets"],0)
        rows=corpus_data.inventory(lib,[],[],[],1,50)["books"]
        self.assertEqual(rows[0]["book_id"],book);self.assertTrue(rows[0]["default_selected"]);self.assertEqual(rows[0]["associated_parts"],0)
        protected=corpus_data.inventory(lib,[],[digest],[],1,50)["books"][0];self.assertFalse(protected["default_selected"])
        with self.assertRaises(ValueError):purge.apply(lib,"",book,digest,[],"bad")
        self.assertTrue(source.exists());self.assertTrue(root.exists())
        result=purge.apply(lib,"",book,digest,[],plan["token"]);self.assertTrue(result["completed"]);self.assertFalse(source.exists());self.assertIsNone(lib.locate(book))
        self.assertTrue(purge.apply(lib,"",book,digest,[],plan["token"])["completed"])

    def test_real_gateway_batch_preview_and_confirmation(self):
        import requests,uvicorn
        from fastapi import FastAPI
        from novel_tts.api.reader import router
        from ebook_crawler.config import Settings
        from ebook_crawler.service import LibraryService
        from ebook_crawler.server import AdminServer,AdminHandler
        lib=self.lib
        orphan=lib.import_text_book("standalone.txt",self.raw,name="standalone");oid=orphan["book_id"]
        src=lib.resolve_novel(lib._read_book(oid)["source"]["novel_id"])
        authority=self.root/"authority";svc=LibraryService(Settings(data_dir=authority,web_dir=authority),start_workers=False)
        current=svc.canonical_import(self.new.decode("utf8"),"current",source="migration")
        # Historical geometry-only ID, same canonical prose but physically independent sibling.
        legfile=self.root/"novels"/"legacy.txt";legfile.write_bytes(self.new)
        chapters=lib.book_import.chapters_for_register(lib.book_import.parse_book(self.new.decode("utf8")))
        legid="bk_"+self.identity(self.new)[0]
        lib.register(legid,"legacy",chapters,total=len(chapters),source_novel_id=lib._novel_id(legfile))
        protected=self.ingest(self.new,canonical_ref=current["work_id"])["book_id"]
        # Same current raw TXT but malformed historical splitting lost a punctuation mark.
        badfile=self.root/"novels"/"old-split.txt";badfile.write_bytes(current["text"].encode("utf8"))
        badchapters=json.loads(json.dumps(chapters));badchapters[0]["sentences"][0]=badchapters[0]["sentences"][0][:-1]
        badid="bk_"+lib.identity.book_md5({str(c["index"]):c for c in badchapters})
        lib.register(badid,"old split",badchapters,total=len(badchapters),source_novel_id=lib._novel_id(badfile))
        # Actual shared durable pool asset (old and current scope). The old
        # scope's unique clip should be removed, the current ref/key must survive.
        import numpy as np,sqlite3
        from contextlib import closing
        from novel_tts.services import pool_corpus
        variant="v_test";old_sent=lib._read_book(badid)["chapters"]["0"]["sentences"];new_sent=lib._read_book(protected)["chapters"]["0"]["sentences"]
        for bid in (badid,protected):
            voices=lib._empty_voices();voices["voices"][variant]=lib._variant_meta("test","Test",1.,"mock",1);voices["default"]=variant;lib._save_voices(bid,voices)
        def cp(bid,chunk,text):return pool_corpus.pending_chunk(lib.locate(bid)/"voices"/variant/"partial",0,chunk,lib._hash_sentences([text]),"cfg",24000,"wav",0)
        old_cp=cp(badid,0,old_sent[0]);other_cp=cp(protected,0,new_sent[0]);unique_cp=cp(badid,1,old_sent[1]);wave=np.full(1000,.12,np.float32)
        shared=old_cp.put((0,0),"a"*64,"b"*64,0,wave,seed=42)["asset_id"]
        other_cp.put((0,0),"a"*64,"b"*64,0,wave,seed=42,asset_id=shared)
        unique=unique_cp.put((0,0),"c"*64,"d"*64,0,np.full(1000,.3,np.float32),seed=42)["asset_id"]

        app=FastAPI();app.include_router(router)
        sock=socket.socket(socket.AF_INET,socket.SOCK_STREAM);sock.bind(("127.0.0.1",0));port=sock.getsockname()[1]
        worker=uvicorn.Server(uvicorn.Config(app,host="127.0.0.1",port=port,log_level="error",lifespan="off"))
        admin=AdminServer(("127.0.0.1",0),AdminHandler,svc,authority)
        wt=threading.Thread(target=lambda:worker.run(sockets=[sock]),daemon=True);at=threading.Thread(target=admin.serve_forever,daemon=True);wt.start();at.start()
        try:
            end=time.monotonic()+5
            while not worker.started and time.monotonic()<end:time.sleep(.02)
            self.assertTrue(worker.started)
            with patch.object(admin.local_speech,"proxy_target",return_value=("127.0.0.1",port)),patch.object(admin.local_speech,"directory",self.root),patch.dict(os.environ,EBOOK_LOCAL_REVISION_TOKEN=admin.local_speech.revision_token):
                base=f"http://127.0.0.1:{admin.server_port}/api/local-books/corpus-data"
                resp=requests.get(base,timeout=10);self.assertEqual(resp.status_code,200,resp.text);rows={r["book_id"]:r for r in resp.json()["books"]}
                self.assertFalse(rows[oid]["default_selected"],rows);self.assertTrue(rows[oid]["verification_pending"]);self.assertFalse(rows[protected]["eligible"]);self.assertTrue(rows[protected]["cleaning_reference"])
                self.assertFalse(rows[legid]["eligible"]);self.assertTrue(rows[legid]["verification_pending"])
                for key in (oid,legid,protected,badid):
                    v=requests.get(base,params={"book_id":key,"verify":1},timeout=10);self.assertEqual(v.status_code,200,v.text);rows[key]=v.json()["books"][0]
                self.assertTrue(rows[oid]["default_selected"],rows[oid]);self.assertTrue(rows[legid]["eligible"],rows[legid]);self.assertFalse(rows[legid]["default_selected"]);self.assertEqual(rows[legid]["reference_status"],"same_content");self.assertFalse(rows[legid]["cleaning_reference"]);self.assertEqual(rows[legid]["cleaning_relation"],"same_content");self.assertFalse(rows[protected]["eligible"]);self.assertTrue(rows[protected]["cleaning_reference"]);self.assertEqual(rows[protected]["cleaning_relation"],"direct");self.assertTrue(rows[badid]["eligible"],rows[badid]);self.assertEqual(rows[badid]["reference_status"],"same_source");self.assertFalse(rows[badid]["default_selected"]);self.assertFalse(rows[badid]["cleaning_reference"]);self.assertEqual(rows[badid]["cleaning_relation"],"same_source");self.assertEqual(rows[badid]["protected_assets"],1)
                filtered=requests.get(base,params={"book_id":oid},timeout=10).json();self.assertEqual(filtered["total"],1);self.assertEqual(filtered["books"][0]["book_id"],oid)
                # A slow worker count cannot block another fast directory request.
                from novel_tts.services import corpus_data as worker_inventory
                started=threading.Event();release=threading.Event();out=[];real_counts=worker_inventory._counts
                def delayed(*args,**kwargs):
                    started.set()
                    if not release.wait(5):raise RuntimeError("fixture timeout")
                    return real_counts(*args,**kwargs)
                with patch.object(worker_inventory,"_counts",side_effect=delayed):
                    thread=threading.Thread(target=lambda:out.append(requests.get(base,params={"book_id":protected,"verify":1},timeout=10)),daemon=True);thread.start()
                    try:
                        self.assertTrue(started.wait(2));t=time.monotonic();fast=requests.get(base,timeout=2);self.assertEqual(fast.status_code,200);self.assertLess(time.monotonic()-t,1.0);self.assertFalse(release.is_set())
                    finally:release.set();thread.join(5)
                    self.assertEqual(out[0].status_code,200)

                response=requests.post(base+"/preview",json={"book_ids":[oid,protected,legid,badid]},timeout=10);self.assertEqual(response.status_code,200,response.text);items={r["book_id"]:r for r in response.json()["items"]};self.assertFalse(items[protected]["eligible"]);self.assertTrue(items[badid]["eligible"],items[badid]);self.assertTrue(items[badid]["reader_token"].startswith("source-v1:"));self.assertTrue(items[oid]["eligible"],items);self.assertTrue(items[legid]["eligible"],items)
                # Changed source bytes with stale fingerprint, external path, and direct SQL alias all fail closed.
                original=badfile.read_bytes();badfile.write_bytes(original+b"\n")
                refused=requests.post(base+"/delete",json={"confirm":True,"items":[items[badid]]},timeout=10).json();self.assertFalse(refused["completed"]);self.assertTrue(badfile.exists());badfile.write_bytes(original)
                external=self.root/"external.txt";external.write_bytes(original);meta=lib._read_book(badid);original_source=meta["source"].copy();changed=dict(meta,source=dict(original_source,path=str(external),novel_id=lib._novel_id(external)));lib._write_book(badid,changed)
                denied=requests.get(base,params={"book_id":badid,"verify":1},timeout=10).json()["books"][0];self.assertFalse(denied["eligible"]);self.assertTrue(external.exists());lib._write_book(badid,dict(meta,source=original_source))
                svc.canonical_bind_alias("tts:"+badid,current["work_id"],source="tts")
                denied=requests.post(base+"/delete",json={"confirm":True,"items":[items[badid]]},timeout=10).json();self.assertFalse(denied["completed"]);self.assertTrue(badfile.exists())
                with svc.db._connection() as db:db.execute("DELETE FROM canonical_aliases WHERE alias=?",("tts:"+badid,))
                # An authoritative revision change invalidates the bound confirmation.
                svc.canonical_rename_title(current["work_id"],current["revision"],"renamed")
                denied=requests.post(base+"/delete",json={"confirm":True,"items":[items[badid]]},timeout=10).json();self.assertFalse(denied["completed"]);self.assertTrue(badfile.exists())
                fresh=requests.post(base+"/preview",json={"book_ids":[badid]},timeout=10).json()["items"][0];self.assertTrue(fresh["eligible"],fresh)
                result=requests.post(base+"/delete",json={"confirm":True,"items":[fresh]},timeout=10);self.assertTrue(result.json()["completed"],result.text);self.assertFalse(badfile.exists());self.assertTrue(external.exists());self.assertEqual(result.json()["items"][0]["removed_assets"],1);self.assertEqual(result.json()["items"][0]["retained_assets"],1)
                repeated=requests.post(base+"/delete",json={"confirm":True,"items":[fresh]},timeout=10).json();self.assertTrue(repeated["completed"],repeated);self.assertEqual(repeated["items"][0]["removed_assets"],1)
                self.assertTrue(other_cp.get_all())
                with closing(sqlite3.connect(other_cp.pool.db_path)) as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM assets WHERE id=?",(shared,)).fetchone()[0],1);self.assertEqual(db.execute("SELECT count(*) FROM assets WHERE id=?",(unique,)).fetchone()[0],0)
                # The current SQL chapter text remains byte-for-byte the original authoritative render.
                self.assertEqual(svc.canonical_snapshot(current["work_id"])["text"],current["text"])
                result=requests.post(base+"/delete",json={"confirm":True,"items":[items[oid],items[legid]]},timeout=10);self.assertEqual(result.status_code,200,result.text);self.assertTrue(result.json()["completed"],result.text);self.assertFalse(src.exists());self.assertFalse(legfile.exists());self.assertFalse(badfile.exists());self.assertIsNotNone(lib.locate(protected))
                self.assertEqual(svc.canonical_snapshot(current["work_id"])["book_id"],protected)
        finally:
            admin.shutdown();admin.server_close();worker.should_exit=True;wt.join(5);at.join(5);sock.close()
