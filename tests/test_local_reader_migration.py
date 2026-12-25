import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np
import requests
from ebook_crawler.config import Settings
from ebook_crawler.service import LibraryService
from ebook_crawler.server import AdminServer, AdminHandler
from ebook_crawler.canonical import reader_snapshot
from reader_app import bookid, local_pool_migration as migration
from reader_app.server import _pool_backend
from synthesis.src.novel_tts.platform import audio
from synthesis.src.novel_tts.services.book_import import chapter_sentences


class LocalReaderMigrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="local-reader-migration-")
        self.root=Path(self.tmp.name)
        self.e=patch.dict(os.environ,{"EBOOK_DATA_DIR":str(self.root),"NOVEL_TTS_DATA_DIR":str(self.root/"synthesis")})
        self.e.start()
        self.svc=LibraryService(Settings(data_dir=self.root,web_dir=self.root),start_workers=False)
        self.admin=AdminServer(("127.0.0.1",0),AdminHandler,self.svc,self.root)
        self.th=threading.Thread(target=self.admin.serve_forever,daemon=True);self.th.start()
        self.base=f"http://127.0.0.1:{self.admin.server_port}"
        self.snap=self.svc.canonical_import("第一章 测试\n    春风吹来了。\n    山间很安静。\n    秋雨已经停了。\n","语料迁移测试",source="migration")
        self.work=self.snap["work_id"]
        self.admin.library.ensure_canonical_views()
        self.book=self.admin.library.get_book_raw(self.work)
        self.root_audio=self.admin.library.resolve_audio(self.book);self.root_audio.mkdir(parents=True)
        cur=reader_snapshot(self.svc,self.work)
        self.ch=cur["parsed"]["chapters"][0]
        self.ss=chapter_sentences(self.ch)
        self.assertEqual(len(self.ss),3,self.ss)
        self.url=self.base+"/api/library/books/"+self.work+"/audio-migration"

    def tearDown(self):
        self.admin.shutdown();self.admin.server_close();self.th.join(timeout=2);self.svc.shutdown()
        self.e.stop()
        self.tmp.cleanup()

    def fixture(self,fmt="m4a",bad=None):
        ss=[self.ss[0],"这是另一段原版文字。",self.ss[2]] if fmt=="m4a" else [self.ss[0]]
        duration=[480,320,480] if fmt=="m4a" else [1280]
        t=np.arange(sum(duration)*24,dtype=np.float32)/24000
        # Synthetic test data only, actual AAC or Opus encoding and decoding.
        pcm=(.07*np.sin(2*np.pi*200*t)+.03*np.sin(2*np.pi*311*t)).astype(np.float32)
        ext=".m4a" if fmt=="m4a" else ".ogg"
        af=self.root_audio/("c0000-000"+ext)
        audio.save_encoded(af,pcm,24000,fmt,24000)
        oldmd=bookid.chapter_md5(ss)
        md=bookid.book_md5_from_chapter_texts(["\n".join(ss)])
        segs=[];start=0
        for i,(s,d) in enumerate(zip(ss,duration)):
            # Last sentence has two historical audio parts, exact text coverage.
            fragments=[s] if i!=2 else [s[:2],s[2:]]
            lengths=[d] if i!=2 else [d//2,d-d//2]
            for pi,(f,n) in enumerate(zip(fragments,lengths)):
                segs.append(dict(index=i,part_index=pi,part_count=len(fragments),text=f,n_text=f,raw_text=f,
                    sentence_text=s,md5=bookid.sentence_md5(s),start_ms=start,duration_ms=n,pause_after_ms=0,kind="narration"));start+=n
        manifest=dict(chapter=0,chunk=0,first=0,count=len(ss),segment_version=2,segment_count=len(segs),
            duration_ms=sum(duration),sample_rate=24000,format=fmt,ext=ext[1:],bitrate=24000,bytes=af.stat().st_size,
            variant_id="v_test-s0100",voice_id="v_test",voice_name="旧音色",segments=segs,pause_in_audio=True)
        if bad=="geometry":manifest["segments"][0]["duration_ms"]-=20
        if bad=="digest":oldmd="1"*32
        if bad=="decode":manifest["duration_ms"]+=20;manifest["segments"][-1]["duration_ms"]+=20
        mp=af.with_suffix(".json");migration._write(mp,manifest)
        index=dict(version=1,book_id="bk_"+md,name="旧版本",book_md5=md,variant_id=manifest["variant_id"],
            voice_id=manifest["voice_id"],voice_name="旧音色",chapters=[dict(index=0,title=self.ch["title"],md5=oldmd,
              chunks=[dict(index=0,first=0,count=len(ss),duration_ms=manifest["duration_ms"],bytes=af.stat().st_size,file=af.name,manifest=mp.name)])])
        migration._write(self.root_audio/"index.json",index)
        return af,mp,index

    def launch(self):
        r=requests.get(self.url,timeout=8);self.assertEqual(r.status_code,200,r.text)
        state=r.json();self.assertTrue(state["local_can_start"],state)
        self.assertTrue(state["has_legacy"]);self.assertFalse(state["worker_available"])
        preview=requests.get(self.url,params={"preview":"1","book_id":state["book_id"],"book_md5":state["book_md5"]},timeout=8)
        self.assertEqual(preview.status_code,200,preview.text)
        self.last_preview=preview.json()
        self.assertIn("estimated_min",self.last_preview)
        req=dict(book_id=state["target_book_id"],book_md5=state["book_md5"],current_book_id=state["book_id"],remove_originals=True)
        self.assertEqual(requests.post(self.url,json=dict(req,remove_originals=False),timeout=8).status_code,400)
        self.assertEqual(requests.post(self.url,json=dict(req,book_md5="f"*32),timeout=8).status_code,409)
        start=requests.post(self.url,json=req,timeout=8);self.assertEqual(start.status_code,200,start.text)
        end=time.monotonic()+30
        while time.monotonic()<end:
            r=requests.get(self.url,timeout=8);self.assertEqual(r.status_code,200,r.text)
            job=r.json()["job"]
            if job["status"] not in {"running","queued","stopping"}:return r.json()
            time.sleep(.05)
        self.fail("迁移未完成")

    def test_aac_old_geometry_and_exact_current_refs(self):
        af,mp,old=self.fixture()
        state=self.launch();job=state["job"]
        self.assertEqual(job["status"],"completed",job)
        self.assertEqual(job["removed_files"],1);self.assertEqual(job["matched_sentences"],2)
        self.assertEqual(job["unmatched_sentences"],1);self.assertFalse(af.exists())
        self.assertEqual(self.last_preview["matched_sentences"],2)
        self.assertEqual(self.last_preview["unmatched_sentences"],1)
        self.assertEqual(state["old_count"],0)
        assert self.snap["book_md5"]!=old["book_md5"]
        oldidx=migration._json(self.root_audio/"index.json")
        self.assertEqual(oldidx["book_md5"],old["book_md5"])
        oldm=migration._json(mp);self.assertEqual(oldm["storage_kind"],migration.KIND)
        self.assertEqual(len(oldm["pool"]["parts"]),3)
        folder=next((self.root_audio/"voices").iterdir());idx=migration._json(folder/"index.json")
        self.assertEqual(idx["book_md5"],self.snap["book_md5"])
        self.assertEqual(idx["chapters"][0]["md5"],bookid.chapter_md5(self.ss))
        rows=idx["chapters"][0]["chunks"];self.assertEqual([r["first"] for r in rows],[0,2])
        pool,_,_=_pool_backend()
        for row,source in zip(rows,(0,2)):
            m=migration._json(folder/row["manifest"])
            self.assertEqual(m["pool"]["parts"][0]["asset_id"],oldm["pool"]["parts"][source]["asset_id"])
            self.assertEqual(m["segments"][0]["index"],row["first"])
            self.assertTrue(pool.validate_manifests([m])[0])
            url=self.base+"/api/library/books/"+self.work+"/readaloud/"+row["file"]
            response=requests.get(url,params={"voice":idx["voice_key"]},timeout=8)
            self.assertEqual(response.status_code,200,response.text[:80] if response.status_code!=200 else "")
            self.assertEqual(response.content[:4],b"RIFF")
        self.assertEqual(pool.stats()["references"],5)
        with pool._checkpoint_connection() as db:
            self.assertEqual(db.execute("select count(*) from keys").fetchone()[0],0)
            self.assertEqual(db.execute("select count(*) from assets").fetchone()[0],3)
        # Reopening migration cannot remove current virtual refs or rerun old work.
        self.assertFalse(requests.get(self.url,timeout=8).json()["can_start"])
        self.assertEqual(self.svc.canonical_summary(self.work)["book_md5"],self.snap["book_md5"])
        # Exact owner release leaves matching current references playable.
        self.assertEqual(pool.release(oldm["pool_owner"],oldm["pool_generation"]),3)
        pool.gc(dry_run=False)
        self.assertEqual(pool.stats()["references"],2)
        self.assertEqual(len(pool.read(migration._json(folder/rows[0]["manifest"])["pool"])),480*24)

    def test_mismatched_geometry_retains_source(self):
        af,mp,_=self.fixture(bad="geometry")
        orig=af.read_bytes();meta=mp.read_bytes()
        state=self.launch()
        self.assertEqual(state["job"]["status"],"completed_with_errors",state)
        self.assertEqual(af.read_bytes(),orig);self.assertEqual(mp.read_bytes(),meta)
        self.assertEqual(state["job"]["removed_files"],0)
        self.assertEqual(state["old_count"],1)

    def test_interruption_after_old_publish_reuses_same_assets(self):
        af,mp,_=self.fixture()
        source=af.read_bytes()
        original=migration._map_current
        with patch.object(migration,"_map_current",side_effect=RuntimeError("模拟当前索引发布中断")):
            first=self.launch()
        self.assertEqual(first["job"]["status"],"completed_with_errors",first)
        self.assertEqual(af.read_bytes(),source)
        published=migration._json(mp)
        self.assertEqual(published["storage_kind"],migration.KIND)
        pool,_,_=_pool_backend();stats=pool.stats()
        self.assertEqual(stats["references"],3)
        second=self.launch()
        self.assertEqual(second["job"]["status"],"completed",second)
        self.assertEqual(second["job"]["converted"],0)
        self.assertFalse(af.exists());self.assertEqual(pool.stats()["references"],5)
        self.assertEqual(pool.stats()["unique_blob_bytes"],stats["unique_blob_bytes"])
        self.assertEqual(migration._json(mp)["pool_generation"],published["pool_generation"])

    def test_preexisting_current_scope_not_overwritten(self):
        af,mp,old=self.fixture()
        before=af.read_bytes()
        current=reader_snapshot(self.svc,self.work)
        folder,path,_=migration._current_scope(self.admin.library,self.root_audio,old,current)
        foreign={"book_id":self.snap["book_id"],"book_md5":self.snap["book_md5"],"chapters":[]}
        migration._write(path,foreign)
        expected=path.read_bytes()
        state=self.launch()
        self.assertEqual(state["job"]["status"],"completed_with_errors",state)
        self.assertEqual(path.read_bytes(),expected)
        self.assertEqual(af.read_bytes(),before)
        self.assertNotIn("storage_kind",migration._json(mp))
    def test_single_native_opus_remains_original_bytes(self):
        af,mp,_=self.fixture(fmt="opus")
        original=af.read_bytes()
        state=self.launch();self.assertEqual(state["job"]["status"],"completed",state)
        m=migration._json(mp);pool,_,_=_pool_backend()
        with pool._checkpoint_connection() as db:
            self.assertEqual(bytes(db.execute("select blob from packs").fetchone()[0]),original)
        self.assertEqual(state["job"]["matched_sentences"],1)
        self.assertTrue(pool.validate_manifests([m])[0])

    def test_decoded_timing_mismatch_retains_source(self):
        af,mp,_=self.fixture(bad="decode");orig=af.read_bytes()
        state=self.launch();self.assertEqual(state["job"]["status"],"completed_with_errors",state)
        self.assertEqual(af.read_bytes(),orig);self.assertEqual(state["job"]["removed_files"],0)
