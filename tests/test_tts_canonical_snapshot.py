"""Canonical SQL -> immutable content-id TTS snapshot contracts (CPU/TEMP only)."""
import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4
from unittest.mock import patch


class CanonicalSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ,NOVEL_TTS_DATA_DIR=str(self.root),
            NOVEL_TTS_CACHE_DIR=str(self.root/"cache"),NOVEL_TTS_SHARED_POOL="1"))
        self.enterContext(patch.object(sys,"path",[str(Path(__file__).resolve().parents[1]/"synthesis"/"src"),*sys.path]))
        from novel_tts.services import library as lib
        self.lib=lib
        self.enterContext(patch.object(lib,"_INDEX",None))
        self.enterContext(patch.object(lib,"_BOOK_CACHE",{}))
        self.enterContext(patch.object(lib,"_JOBS",{}))
        self.work=uuid4().hex
        self.raw="\u7b2c\u4e00\u7ae0 \u6d4b\u8bd5\n\u3000\u4f60\u597d\u3002\u8fd9\u662f\u7b2c\u4e8c\u53e5\u3002\n".encode("utf8")
        self.new=self.raw.replace("\u7b2c\u4e8c\u53e5".encode("utf8"),"\u4fee\u8ba2\u53e5".encode("utf8"))

    def identity(self,raw):
        rows=self.lib.book_import.chapters_for_register(self.lib.book_import.parse_book(raw.decode("utf8")))
        return self.lib.identity.book_md5({str(r["index"]):r for r in rows}),hashlib.sha256(raw).hexdigest()

    def ingest(self,raw,**kwargs):
        md5,rev=self.identity(raw)
        params=dict(name="test",canonical_ref=self.work,expected_md5=md5,canonical_revision=rev,
                    expected_book_id=self.lib.identity.book_id_from_md5(md5),content_sha256=hashlib.sha256(raw).hexdigest())
        params.update(kwargs)
        return self.lib.import_canonical_text("test.txt",raw,**params)

    def test_two_content_ids_same_work_no_txt_and_job_snapshot(self):
        from novel_tts.assets.model import VoiceAsset
        lib=self.lib
        first=self.ingest(self.raw)
        one=first["book_id"]
        self.assertEqual(first["work_id"],self.work)
        self.assertEqual(first["book_id"],first["tts_book_id"])
        self.assertEqual(first["book_id"],lib.identity.book_id_from_md5(first["book_md5"]))
        self.assertEqual(first["source"]["kind"],"canonical_sql")
        self.assertFalse((self.root/"novels").exists())
        voice=VoiceAsset("v_test","test","preset",engine_hint="mock")
        job,ctx=lib._prepare_book_job(one,None,voice,1.,False,"mock",lib.reader_profile())
        self.assertEqual(job["book_md5"],first["book_md5"])
        self.assertEqual(job["work_id"],self.work)
        old_geometry=ctx["meta"]["chapters"]
        marker=lib.locate(one)/"old-asset.marker"
        marker.write_bytes(b"old")
        second=self.ingest(self.new)
        two=second["book_id"];self.assertNotEqual(one,two)
        self.assertEqual(second["work_id"],self.work)
        self.assertNotEqual(lib.locate(one),lib.locate(two))
        self.assertEqual(lib._read_book(one)["chapters"],old_geometry)
        self.assertEqual(marker.read_bytes(),b"old")
        self.assertEqual(ctx["job"]["book_id"],one)
        self.assertEqual(lib.status(one)["book_md5"],first["book_md5"])
        self.assertFalse((self.root/"novels").exists())
        # A delayed old snapshot request cannot merge or delete new content.
        self.assertEqual(self.ingest(self.raw)["book_id"],one)
        self.assertEqual(lib.status(two)["book_md5"],second["book_md5"])
        items=lib.list_books()
        self.assertEqual({x["book_id"] for x in items},{one,two})
        self.assertEqual({x["canonical_ref"] for x in items},{self.work})

    def test_wrong_identity_and_revision_rejected_without_writes(self):
        with self.assertRaises(ValueError):self.ingest(self.raw,expected_md5="0"*32)
        with self.assertRaises(ValueError):self.ingest(self.raw,canonical_revision="bad")
        with self.assertRaises(ValueError):self.ingest(self.raw,content_sha256="0"*64)
        with self.assertRaises(ValueError):self.ingest(self.raw,expected_book_id="bk_"+"0"*32)
        self.assertEqual(self.lib.list_books(),[])
        self.assertFalse((self.root/"novels").exists())

    def test_legacy_same_content_adopts_refs_and_mutation_rejected(self):
        lib=self.lib
        old=lib.import_text_book("old.txt",self.raw,name="test")
        key=old["book_id"];directory=lib.locate(key)
        oldfile=Path(old["file"]);original=oldfile.read_bytes()
        marker=directory/"old-asset.marker";marker.write_bytes(b"asset")
        frozen=self.ingest(self.raw)
        self.assertEqual(frozen["book_id"],key)
        self.assertEqual(lib.locate(key),directory)
        self.assertEqual(marker.read_bytes(),b"asset")
        self.assertEqual(oldfile.read_bytes(),original)
        rows=lib.book_import.chapters_for_register(lib.book_import.parse_book(self.new.decode("utf8")))
        with self.assertRaises(ValueError):lib.register(key,"test",rows,total=len(rows))
        self.assertEqual(lib.status(key)["book_md5"],frozen["book_md5"])
        self.assertEqual(marker.read_bytes(),b"asset")
        self.assertEqual(len(list((self.root/"novels").glob("*.txt"))),1)

    def test_status_old_parser_version_never_reparses_or_purges(self):
        lib=self.lib
        old=lib.import_text_book("legacy.txt",self.raw,name="legacy")
        key=old["book_id"];meta=lib._read_book(key);meta["md5_version"]=0
        old_geometry=meta["chapters"];lib._write_book(key,meta)
        # Mutable legacy source changed after the original timed geometry.
        Path(old["file"]).write_bytes(self.new)
        with patch.object(lib,"_resync_chapters_from_source",side_effect=AssertionError("must not reparse")),\
             patch.object(lib,"_purge_chapter_files",side_effect=AssertionError("must not purge")):
            self.assertEqual(lib.status(key)["book_md5"],old["md5"])
        self.assertEqual(lib._read_book(key)["chapters"],old_geometry)
        self.assertEqual(lib._read_book(key)["file_md5"],hashlib.md5(self.raw).hexdigest())
        downloaded=lib.ebook_download(key)
        self.assertNotEqual(downloaded["data"],self.new)
        recovered,_=self.identity(downloaded["data"])
        self.assertEqual(recovered,old["md5"])

    def test_canonical_failure_delete_calls_sql_cas_without_txt(self):
        lib=self.lib
        first=self.ingest(self.raw);key=first["book_id"];meta=lib._read_book(key)
        chapter=meta["chapters"]["0"];sentences=chapter["sentences"]
        self.assertGreaterEqual(len(sentences),2)
        context=dict(book_id=key,variant="variant",meta=meta,job={"task_id":"job-canonical-edit"})
        lib._record_group_failure((context,0,0,0,sentences,chapter),
            dict(sentence_index=0,part_index=0,text=sentences[0],reason="duration_too_long"),
            "batch-canonical-edit")
        ids=[r["id"] for r in lib.list_failures(book_id=key)["items"]]
        preview=lib.preview_failure_delete(ids)
        with patch.object(lib,"_request_local_revision",return_value={"status":"sync_pending","error":"timeout"}) as sync:
            result=lib.apply_failure_delete(ids,preview["token"])
        self.assertEqual(result["status"],"sync_pending")
        request=sync.call_args.args[0]
        self.assertEqual(request["work_id"],self.work)
        self.assertEqual(request["old_book_id"],key)
        self.assertEqual(request["old_md5"],first["book_md5"])
        self.assertEqual(request["deletions"],[{"chapter":0,"sentence":0}])
        self.assertIsNone(request["new_file"])
        self.assertFalse((self.root/"novels").exists())
        self.assertEqual(lib._read_book(key)["chapters"]["0"]["sentences"],sentences)
        # Durable retry must send the exact CAS request; no local re-import.
        with patch.object(lib,"_request_local_revision",return_value={"status":"done"}) as retry:
            result=lib.retry_failure_sync(ids)
        self.assertEqual(result["status"],"resolved")
        self.assertEqual(retry.call_args.args[0],request)
        self.assertFalse((self.root/"novels").exists())

    def test_same_content_title_revision_preserves_audio_and_job(self):
        from novel_tts.assets.model import VoiceAsset
        lib=self.lib
        first=self.ingest(self.raw);key=first["book_id"]
        marker=lib.locate(key)/"old-asset.marker";marker.write_bytes(b"asset")
        voice=VoiceAsset("v_test","test","preset",engine_hint="mock")
        job,ctx=lib._prepare_book_job(key,None,voice,1.,False,"mock",lib.reader_profile())
        title_change=self.raw.replace("\u6d4b\u8bd5".encode("utf8"),"\u65b0\u6807\u9898".encode("utf8"))
        # Fixture contains escaped Chinese in Python source, not at runtime.
        self.assertNotEqual(title_change,self.raw)
        refreshed=self.ingest(title_change,canonical_revision=hashlib.sha256(b"SQL-revision+title").hexdigest())
        self.assertEqual(refreshed["book_id"],key)
        self.assertNotEqual(refreshed["canonical_revision"],first["canonical_revision"])
        self.assertEqual(job["canonical_revision"],first["canonical_revision"])
        self.assertEqual(ctx["meta"]["canonical_revision"],first["canonical_revision"])
        self.assertEqual(marker.read_bytes(),b"asset")
        self.assertFalse((self.root/"novels").exists())

    def test_rule_signature_changes_id_without_retagging_legacy_or_pinned_assets(self):
        lib=self.lib
        from novel_tts.frontend import segment
        digest,_=self.identity(self.raw)
        oldid="bk_"+digest
        rows=lib.book_import.chapters_for_register(lib.book_import.parse_book(self.raw.decode("utf8")))
        lib.register(oldid,"legacy",rows,total=len(rows))
        olddir=lib.locate(oldid)
        marker=olddir/"historic-asset.marker";marker.write_bytes(b"legacy")
        current=self.ingest(self.raw)
        self.assertNotEqual(current["book_id"],oldid)
        self.assertNotEqual(lib.locate(current["book_id"]),olddir)
        self.assertEqual(lib._read_book(oldid)["id"],oldid)
        self.assertEqual(marker.read_bytes(),b"legacy")
        first_id=current["book_id"];first_dir=lib.locate(first_id)
        first_marker=first_dir/"v2-asset.marker";first_marker.write_bytes(b"v2")
        first_contract=current["book_id_contract"]
        # Same actual short text and geometry; different rule/config identity
        # still changes the public content id and preserves old work/geometry.
        with patch.object(segment,"SPLITTER_VERSION",segment.SPLITTER_VERSION+1):
            next_snapshot=self.ingest(self.raw)
            self.assertEqual(next_snapshot["book_md5"],digest)
            self.assertNotEqual(next_snapshot["book_id"],first_id)
            self.assertEqual(lib.status(first_id)["book_id_contract"],first_contract)
            self.assertEqual(lib.status(first_id)["book_id"],first_id)
        self.assertEqual(first_marker.read_bytes(),b"v2")
        self.assertNotEqual(lib.locate(next_snapshot["book_id"]),first_dir)
        self.assertNotEqual(lib.identity.book_id_from_md5(digest,max_segment_chars=159),
                            lib.identity.book_id_from_md5(digest,max_segment_chars=160))
        self.assertEqual(marker.read_bytes(),b"legacy")
        self.assertEqual({x["book_id"] for x in lib.list_books()},{oldid,first_id,next_snapshot["book_id"]})
        self.assertFalse((self.root/"novels").exists())

    def test_internal_http_contract_and_remote_rejection(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from novel_tts.api import reader
        app=FastAPI();app.include_router(reader.router)
        digest,revision=self.identity(self.raw)
        params=dict(filename="test.txt",name="test",canonical_ref=self.work,
                    expected_md5=digest,canonical_revision=revision,expected_book_id=self.lib.identity.book_id_from_md5(digest),
                    content_sha256=hashlib.sha256(self.raw).hexdigest(),origin="clean")
        remote=TestClient(app,client=("192.0.2.1",50000))
        self.assertEqual(remote.post("/api/v1/reader/import",params=params,content=self.raw).status_code,403)
        local=TestClient(app,client=("127.0.0.1",50000))
        bad=local.post("/api/v1/reader/import",params={**params,"expected_md5":"0"*32},content=self.raw)
        self.assertEqual(bad.status_code,400,bad.text)
        res=local.post("/api/v1/reader/import",params=params,content=self.raw)
        self.assertEqual(res.status_code,200,res.text)
        self.assertEqual(res.json()["work_id"],self.work)
        self.assertEqual(res.json()["book_id"],self.lib.identity.book_id_from_md5(digest))
        self.assertEqual(res.json()["canonical_revision"],revision)
        self.assertFalse((self.root/"novels").exists())


if __name__=="__main__":
    unittest.main()