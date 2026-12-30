"""Actual HTTP historical cleanup on isolated migrated Reader data only."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import requests
from tests import test_local_reader_migration as fixtures
from reader_app import historical_audio_cleanup as cleanup,local_pool_migration as migration
from reader_app.server import _pool_backend,write_json_file,read_json_file


class HistoricalCleanupTests(unittest.TestCase):
    def setUp(self):
        f=fixtures.LocalReaderMigrationTest("test_aac_old_geometry_and_exact_current_refs")
        f.setUp();self.addCleanup(f.tearDown);self.f=f
        self.prefix=f.base+"/api/library/books/"+f.work+"/historical-audio/"
        self.af,self.mp,self.old=f.fixture()
        self.idx=f.root_audio/"index.json"

    def scope(self):
        r=requests.get(self.prefix+"scopes",timeout=8);self.assertEqual(r.status_code,200,r.text)
        return r.json()["scopes"][0]

    def preview(self,scope=None,status=200):
        scope=scope or self.scope()
        r=requests.get(self.prefix+"preview",params={"scope_id":scope["scope_id"]},timeout=8)
        self.assertEqual(r.status_code,status,r.text)
        return r.json()

    def delete(self,p,status=200,confirm=True):
        r=requests.post(self.prefix+"delete",json={"scope_id":p["scope_id"],"token":p["token"],"confirm":confirm},timeout=8)
        self.assertEqual(r.status_code,status,r.text);return r.json()

    def migrate(self):
        r=self.f.launch()
        self.assertEqual(r["job"]["status"],"completed",r)
        self.assertFalse(self.af.exists())
        voices=next((self.f.root_audio/"voices").iterdir())
        return voices,migration._json(voices/"index.json")

    def test_pinned_pool_with_internal_gap_and_duplicate(self):
        self.migrate()
        idx=migration._json(self.idx)
        m=migration._json(self.mp)
        ck=idx["chapters"][0]["chunks"][0]
        ck["count"]=m["count"]=4
        for s in m["segments"]:
            if s["index"]>=1:s["index"]+=1
        migration._write(self.idx,idx)
        migration._write(self.mp,m)
        self.assertEqual(self.preview()["geometry_proof"],"indexed_partial")
        m["segments"][1]["index"]=0
        migration._write(self.mp,m)
        self.preview(status=409)

    def test_after_update_reclaims_old_only_and_preserves_current_http(self):
        folder,new_index=self.migrate()
        p=self.preview()
        self.assertEqual(p["physical_files"],0);self.assertEqual(p["virtual_chunks"],1)
        self.assertEqual(p["asset_refs"],3);self.assertEqual(p["shared_assets"],2)
        self.assertEqual(p["reclaimable_assets"],1);self.assertGreater(p["reclaimable_blob_bytes"],0)
        self.delete(p,400,confirm=False)
        # Current derived manifests are never in the historical deletion plan.
        new_before={s.name:s.read_bytes() for s in folder.iterdir() if s.is_file()}
        pool,_,_=_pool_backend();refs=pool.stats()["references"]
        out=self.delete(p)
        self.assertFalse(self.idx.exists());self.assertFalse(self.mp.exists())
        self.assertEqual(out["released_refs"],3);self.assertEqual(out["reclaimed_assets"],1)
        self.assertEqual(out["preserved_shared_assets"],2)
        self.assertEqual(out["reclaimed_blob_bytes"],p["reclaimable_blob_bytes"])
        self.assertEqual(pool.stats()["references"],refs-3)
        self.assertEqual({s.name:s.read_bytes() for s in folder.iterdir() if s.is_file()},new_before)
        self.assertEqual(self.f.svc.canonical_summary(self.f.work)["book_md5"],self.f.snap["book_md5"])
        for ck in new_index["chapters"][0]["chunks"]:
            r=requests.get(self.f.base+"/api/library/books/"+self.f.work+"/readaloud/"+ck["file"],
                           params={"voice":new_index["voice_key"]},timeout=8)
            self.assertEqual(r.status_code,200);self.assertEqual(r.content[:4],b"RIFF")
        self.assertEqual(requests.get(self.prefix+"scopes",timeout=8).json()["scopes"],[])
        self.delete(p,409)

    def _make_sparse(self):
        idx=migration._json(self.idx);idx["chapters"][0]["chunks"][0]["first"]+=10
        m=migration._json(self.mp);m["first"]+=10
        for seg in m["segments"]:seg["index"]+=10
        migration._write(self.idx,idx);migration._write(self.mp,m)

    def test_partial_physical_delete_independent_indexed_binding(self):
        self._make_sparse()
        p=self.preview();self.assertTrue(p["partial_geometry"])
        self.assertEqual(p["geometry_proof"],"indexed_partial")
        self.assertEqual(p["physical_files"],1)
        r=self.delete(p)
        self.assertEqual(r["removed_files"],3);self.assertFalse(self.af.exists())
        self.assertEqual(self.f.svc.canonical_summary(self.f.work)["book_md5"],self.f.snap["book_md5"])

    def test_partial_virtual_scope_preserves_shared_current_references(self):
        folder,idx=self.migrate()
        self._make_sparse()
        p=self.preview();self.assertTrue(p["partial_geometry"])
        self.assertEqual(p["shared_assets"],2);self.assertEqual(p["reclaimable_assets"],1)
        self.delete(p)
        pool,_,_=_pool_backend();self.assertEqual(pool.stats()["references"],2)
        self.assertTrue((folder/"index.json").is_file())
        for ck in idx["chapters"][0]["chunks"]:
            response=requests.get(self.f.base+"/api/library/books/"+self.f.work+"/readaloud/"+ck["file"],
                                  params={"voice":idx["voice_key"]},timeout=8)
            self.assertEqual(response.status_code,200);self.assertEqual(response.content[:4],b"RIFF")

    def test_unexplained_corrupt_chapter_md5_is_not_partial_proof(self):
        idx=migration._json(self.idx);idx["chapters"][0]["md5"]="f"*32;migration._write(self.idx,idx)
        before=self.af.read_bytes()
        self.preview(status=409)
        self.assertEqual(self.af.read_bytes(),before);self.assertTrue(self.mp.exists())

    def test_explicit_current_or_foreign_manifest_owner_is_rejected(self):
        self._make_sparse();m=migration._json(self.mp)
        m["source_book_id"]=self.f.snap["book_id"];migration._write(self.mp,m)
        before=self.af.read_bytes()
        self.preview(status=409)
        self.assertEqual(self.af.read_bytes(),before);self.assertTrue(self.idx.exists())

    def test_before_update_physical_only_exact_scope(self):
        p=self.preview();self.assertEqual(p["physical_files"],1);self.assertEqual(p["asset_refs"],0)
        self.assertEqual(p["physical_bytes"],self.af.stat().st_size)
        # Unindexed unrelated file remains untouched.
        unrelated=self.f.root_audio/"other.txt";unrelated.write_bytes(b"unrelated")
        out=self.delete(p)
        self.assertFalse(self.af.exists());self.assertFalse(self.mp.exists());self.assertFalse(self.idx.exists())
        self.assertEqual(unrelated.read_bytes(),b"unrelated");self.assertEqual(out["removed_files"],3)
        self.assertEqual(self.f.svc.canonical_summary(self.f.work)["book_md5"],self.f.snap["book_md5"])

    def test_index_only_residual_after_files_gone(self):
        # Only synthetic temp source files, simulate old cleanup residue.
        self.af.unlink();self.mp.unlink()
        s=self.scope();self.assertTrue(s["residual_only"]);self.assertTrue(s["can_preview"])
        p=self.preview(s);self.assertTrue(p["residual_only"])
        self.assertEqual(p["physical_files"],0);self.assertEqual(p["asset_refs"],0)
        out=self.delete(p);self.assertEqual(out["removed_files"],1);self.assertFalse(self.idx.exists())

    def test_missing_manifest_with_still_owned_refs_is_rejected(self):
        folder,new_index=self.migrate()
        pool,_,_=_pool_backend();refs=pool.stats()["references"]
        self.mp.unlink() # deliberate corrupt synthetic temp scope
        s=self.scope();self.assertTrue(s["residual_only"])
        self.preview(s,409)
        self.assertTrue(self.idx.exists());self.assertEqual(pool.stats()["references"],refs)
        self.assertTrue((folder/"index.json").is_file())

    def test_stale_metadata_fails_no_removal(self):
        p=self.preview();before=self.af.read_bytes()
        idx=migration._json(self.idx);idx["test_note"]="changed after preview";migration._write(self.idx,idx)
        mp_before=self.mp.read_bytes()
        self.delete(p,409)
        self.assertEqual(self.af.read_bytes(),before);self.assertEqual(self.mp.read_bytes(),mp_before)
        self.assertEqual(migration._json(self.idx)["test_note"],"changed after preview")

    def test_active_job_blocks_confirm_and_preview(self):
        p=self.preview();before=self.af.read_bytes();s=self.f.admin.library
        with s.sync_guard:
            s.sync_jobs["fake"]={"id":"fake","status":"running","book_id":self.f.work}
            s.sync_job_ids.append("fake")
        self.delete(p,409);self.preview(status=409)
        self.assertEqual(self.af.read_bytes(),before);self.assertTrue(self.idx.exists())
        with s.sync_guard:s.sync_jobs.pop("fake",None);s.sync_job_ids.remove("fake")

    def test_ambiguous_shared_directory_blocks(self):
        doc=read_json_file(self.f.admin.library.books_file,{})
        other=dict(id="another_test",audio_dir=self.f.book["audio_dir"])
        doc["books"].append(other);write_json_file(self.f.admin.library.books_file,doc,backup=False)
        s=self.scope();self.assertFalse(s["can_preview"])
        self.preview(s,409);self.assertTrue(self.af.exists());self.assertTrue(self.idx.exists())

    def test_new_reference_after_preview_makes_token_stale(self):
        self.migrate();p=self.preview()
        pool,_,_=_pool_backend();m=migration._json(self.mp);recipe=m["pool"];part=recipe["parts"][1]
        # The previously old-only middle sentence gains a new exact reference.
        part=dict(part,start=0)
        new=dict(version=1,sample_rate=recipe["sample_rate"],count=part["count"],gain=1.0,
                 format=recipe["format"],bitrate=recipe["bitrate"],parts=[part])
        pool.publish("another-owner","new-ref",new)
        refs=pool.stats()["references"]
        self.delete(p,409)
        self.assertTrue(self.idx.exists());self.assertTrue(self.mp.exists())
        self.assertEqual(pool.stats()["references"],refs)

    def test_filesystem_stage_failure_rolls_back_files_and_sql(self):
        self.migrate();p=self.preview();pool,_,_=_pool_backend();refs=pool.stats()["references"]
        originals={x.name:x.read_bytes() for x in (self.idx,self.mp)}
        rename=cleanup.os.rename;calls=0
        def fail_second(src,dest):
            nonlocal calls
            calls+=1
            if calls==2:raise OSError("synthetic staging failure")
            return rename(src,dest)
        with patch.object(cleanup.os,"rename",side_effect=fail_second):
            self.delete(p,409)
        self.assertEqual(pool.stats()["references"],refs)
        self.assertEqual({x.name:x.read_bytes() for x in (self.idx,self.mp)},originals)
        self.assertFalse(list(self.f.root_audio.glob(".historical-delete-*")))
