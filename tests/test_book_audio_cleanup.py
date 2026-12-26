"""Whole-book audio-only deletion, synthetic isolated Reader and pool."""
import json
import os
import shutil
from pathlib import Path
import unittest
from unittest.mock import patch

import numpy as np
from tests import test_local_reader_migration as fixtures
from reader_app import book_audio_cleanup as cleanup,local_pool_migration as migration
from reader_app.server import _pool_backend,ApiError,read_json_file,write_json_file
from synthesis.src.novel_tts.services.pool_corpus import checkpoint_ids


class BookAudioCleanupTest(unittest.TestCase):
    def setUp(self):
        f=fixtures.LocalReaderMigrationTest("test_aac_old_geometry_and_exact_current_refs")
        f.setUp();self.addCleanup(f.tearDown);self.f=f;self.shelf=f.admin.library
        self.af,self.mp,self.old=f.fixture()
        self.ident={k:f.snap[k] for k in ("work_id","book_id","book_md5","revision")}

    def plan(self):
        return cleanup.plan(self.shelf,self.f.book,self.ident,reader_ids={self.f.work})

    def migrate(self):
        result=self.f.launch();self.assertEqual(result["job"]["status"],"completed",result)
        return migration._json(self.mp)

    def add_clip(self,book,filename):
        with self.shelf.connection() as db:
            f=db.execute("INSERT INTO clip_files(book,corpus,filename,stamp) VALUES(?,?,?,?)",(book,"legacy",filename,"tmp")).lastrowid
            db.execute("INSERT INTO clips(file_id,asset,start_ms,end_ms) VALUES(?,?,?,?)",(f,"test",0,100))
        return f

    def add_pending(self,pool,scope,pcm,asset_id=None):
        scope=os.path.normcase(str(scope.resolve()))
        owner,generation=checkpoint_ids(scope,0,0,"group","config",24000,"opus",24000)
        ck=dict(owner=owner,generation=generation,scope=scope,chapter=0,chunk=0,group_hash="group",
                config_key="config",rate=24000,format="opus",bitrate=24000)
        meta=pool.checkpoint_put(ck,(0,0),"key","",0,pcm,asset_id=asset_id)
        return owner,generation,meta

    def test_physical_old_only_and_exact_clip_rows(self):
        self.add_clip(self.f.work,self.af.name);self.add_clip("other","other.wav")
        p=self.plan();self.assertEqual(p["summary"]["historical_scopes"],1)
        self.assertEqual(p["summary"]["physical_files"],1);self.assertEqual(p["summary"]["clip_files"],1)
        r=cleanup.apply(p);self.assertTrue(r["ok"],r)
        self.assertFalse(self.f.root_audio.exists())
        self.assertEqual(r["deleted_clip_rows"],1)
        with self.shelf.connection() as db:
            self.assertEqual([x[0] for x in db.execute("SELECT book FROM clip_files")],["other"])
        self.assertEqual(self.f.svc.canonical_summary(self.f.work)["book_md5"],self.ident["book_md5"])

    def test_migrated_internal_refs_released_elsewhere_shared_pending_stays(self):
        old=self.migrate()
        pool,_,_=_pool_backend();r=old["pool"];p0=r["parts"][0];p1=r["parts"][1]
        other=dict(r,count=p0["count"],parts=[dict(p0,start=0)])
        pool.publish("external-other-book","g",other)
        # target checkpoint shares a new asset with an independent pending
        # checkpoint; ensure only exact target checkpoint is removed.
        pcm=(.06*np.sin(np.arange(9600)*.07)).astype(np.float32)
        o,g,meta=self.add_pending(pool,self.f.root_audio/"partial",pcm)
        self.add_pending(pool,self.f.root/"unrelated"/"partial",pcm,asset_id=meta["asset_id"])
        # A staged pin to the otherwise target-only middle asset must survive.
        one=dict(r,count=p1["count"],parts=[dict(p1,start=0)])
        staged=pool.prepare(pool.read(one),24000,[dict(start=0,count=p1["count"],key="")],1,"opus",24000)
        self.assertEqual(staged["parts"][0]["asset_id"],p1["asset_id"])
        self.add_clip(self.f.work,"c0000-000.m4a")
        self.add_clip("other","other.m4a")
        with self.shelf.connection() as db:
            db.execute("INSERT INTO shelf_speech VALUES(?,?)",(self.f.work,"speech-key"))
            db.execute("INSERT INTO shelf_speech VALUES(?,?)",("other","speech-key"))
            db.execute("INSERT INTO shelf_sentence_audio VALUES(?,?,?,?,?,?)",(self.f.work,self.ident["revision"],0,0,"old","speech-key"))
        plan=self.plan();s=plan["summary"]
        self.assertEqual(s["current_scopes"],1);self.assertEqual(s["historical_scopes"],1);self.assertEqual(s["asset_refs"],5)
        self.assertEqual(s["pending_chunks"],1);self.assertEqual(s["pending_refs"],1)
        self.assertEqual(s["reclaimable_assets"],1);self.assertEqual(s["shared_assets"],3)
        self.assertGreater(s["reclaimable_blob_bytes"],0);self.assertEqual(s["speech_refs"],1)
        result=cleanup.apply(plan);self.assertTrue(result["ok"],result)
        self.assertEqual(result["released_refs"],5);self.assertEqual(result["released_pending_refs"],1)
        self.assertFalse(self.f.root_audio.exists())
        self.assertEqual(pool.stats()["references"],1);self.assertEqual(pool.stats()["pending_refs"],1)
        self.assertEqual(pool.stats()["staged"],1);self.assertEqual(pool.stats()["assets"],3)
        self.assertEqual(len(pool.read(other)),p0["count"])
        with self.shelf.connection() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT book FROM shelf_speech")],["other"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM shelf_sentence_audio").fetchone()[0],0)
            self.assertEqual([r[0] for r in db.execute("SELECT book FROM clip_files")],["other"])

    def test_stale_io_and_unrelated_file_block_without_deletion(self):
        p=self.plan()
        new=self.f.root_audio/"unexpected.txt";new.write_bytes(b"user file")
        with self.assertRaises(ApiError):cleanup.apply(p)
        self.assertTrue(self.af.exists());self.assertTrue(new.exists())
        with self.assertRaises(ApiError):self.plan()

    def test_clip_race_rejects_old_plan(self):
        p=self.plan();self.add_clip(self.f.work,self.af.name)
        with self.assertRaises(ApiError):cleanup.apply(p)
        self.assertTrue(self.af.exists());self.assertTrue(self.mp.exists())

    def test_other_book_directory_ref_rejects_plan(self):
        doc=read_json_file(self.shelf.books_file,{})
        doc["books"].append(dict(id="other-work",audio_dir=self.f.book["audio_dir"]))
        write_json_file(self.shelf.books_file,doc,backup=False)
        with self.assertRaises(ApiError):self.plan()
        self.assertTrue(self.af.exists())

    def test_stage_failure_rolls_back_files_pool_and_reader(self):
        self.migrate();self.add_clip(self.f.work,"c0000-000.m4a")
        p=self.plan();pool,_,_=_pool_backend();refs=pool.stats()["references"]
        rename=cleanup.os.rename;calls=0
        def fail_second(src,dest):
            nonlocal calls
            calls+=1
            if calls==2:raise OSError("isolated staging failure")
            return rename(src,dest)
        with patch.object(cleanup.os,"rename",side_effect=fail_second):
            with self.assertRaises(OSError):cleanup.apply(p)
        self.assertEqual(pool.stats()["references"],refs);self.assertTrue(self.mp.exists())
        with self.shelf.connection() as db:self.assertEqual(db.execute("SELECT COUNT(*) FROM clip_files").fetchone()[0],1)
        self.assertFalse(list(self.shelf.dir.glob(".book-audio-delete-*")))

    def test_committed_stage_cleanup_retried_without_restoring_old_audio(self):
        self.migrate();pool,_,_=_pool_backend();p=self.plan()
        original=Path.unlink;failed=False
        def fail_once(path,*args,**kwargs):
            nonlocal failed
            if path.parent.name.startswith(".book-audio-delete-") and path.name=="00000000" and not failed:
                failed=True;raise OSError("simulated physical removal failure after SQL commit")
            return original(path,*args,**kwargs)
        with patch.object(Path,"unlink",fail_once):
            r=cleanup.apply(p)
        self.assertTrue(r["cleanup_pending"],r)
        self.assertEqual(pool.stats()["references"],0)
        self.assertFalse(self.mp.exists())
        retry=self.plan()
        self.assertEqual(retry["summary"]["prior_cleanup_files"],1)
        self.assertEqual(retry["summary"]["asset_refs"],0)
        second=cleanup.apply(retry)
        self.assertTrue(second["ok"],second);self.assertFalse(list(self.shelf.dir.glob(".book-audio-delete-*")))
        self.assertFalse(self.f.root_audio.exists())

    def test_explicit_matched_independent_reader_only(self):
        second=self.shelf.readaloud_dir/"old-independent.readaloud"
        shutil.copytree(self.f.root_audio,second)
        doc=read_json_file(self.shelf.books_file,{})
        row=dict(id="legacy-independent",book_md5=self.ident["book_md5"],audio_dir=self.shelf.store_path(second))
        doc["books"].append(row);write_json_file(self.shelf.books_file,doc,backup=False)
        p=cleanup.plan(self.shelf,self.f.book,self.ident,matched_reader_ids={"legacy-independent"})
        self.assertEqual(p["summary"]["audio_roots"],2)
        self.assertEqual(p["summary"]["historical_scopes"],2)
        # A different authoritative crosslink is never a permitted match.
        doc["books"][-1]["canonical_ref"]="foreign";write_json_file(self.shelf.books_file,doc,backup=False)
        with self.assertRaises(ApiError):cleanup.plan(self.shelf,self.f.book,self.ident,matched_reader_ids={"legacy-independent"})
        self.assertTrue(second.exists())

    def test_qc_skipped_current_chunk_has_valid_deletion_ownership(self):
        self.migrate()
        folder=next((self.f.root_audio/"voices").iterdir());index=migration._json(folder/"index.json")
        ck=index["chapters"][0]["chunks"][0];mp=folder/ck["manifest"];m=migration._json(mp)
        # source_book_id / source_chapter_md5 are pinned by migration;
        # the published chunk covers 2 positions but position 1 failed QC.
        ck["count"]=2;m["count"]=2;migration._write(mp,m);migration._write(folder/"index.json",index)
        p=self.plan();self.assertEqual(p["summary"]["current_scopes"],1)
        r=cleanup.apply(p);self.assertTrue(r["ok"],r)
        self.assertFalse(folder.exists())

    def test_active_clip_guard_rejects(self):
        p=self.plan()
        with self.shelf.clips.guard:
            with self.assertRaises(ApiError):cleanup.apply(p)
        self.assertTrue(self.af.exists())
