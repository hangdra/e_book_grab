"""Strict catalog-only old-format identity proof; temp metadata, no real SQL/audio writes."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock,patch

from ebook_crawler import local_books as lb


class LegacyCatalogIdentityTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="legacy-catalog-proof-")
        self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name)
        self.old_path=root/"old.json";self.current_path=root/"current.json"
        from synthesis.src.novel_tts.services import identity
        self.md5=identity.md5_text("甲。\n乙。\n\n丙？");self.old_id="bk_"+self.md5;self.current_id=identity.book_id_from_md5(self.md5)
        self.work="work-current";self.revision="revision-current"
        self.snapshot=dict(book_id=self.current_id,tts_book_id=self.current_id,book_md5=self.md5,work_id=self.work,revision=self.revision,complete=True,file_md5="3"*32,text_md5="4"*32,splitter_signature=identity.splitter_signature())
        common=dict(md5=self.md5,md5_version=4,file_md5="3"*32,text_md5="4"*32,chapters={
            "0":dict(index=0,title="第1章",sentences=["甲。","乙。"]),"1":dict(index=1,title="第2章",sentences=["丙？"])
        })
        self.old=dict(common,id=self.old_id)
        self.current=dict(common,id=self.current_id,content_id=self.current_id,id_version=2,book_id_contract=dict(md5_version=4,splitter_version=5,max_segment_chars=160),canonical_ref=self.work,canonical_revision=self.revision)
        self.write(self.old_path,self.old);self.write(self.current_path,self.current)
        lb._tts_ordered_identity_proof.cache_clear()
        self.addCleanup(lb._tts_ordered_identity_proof.cache_clear)
    def write(self,path,meta):
        old_ns=path.stat().st_mtime_ns if path.exists() else 0
        path.write_text(json.dumps(meta,ensure_ascii=False),encoding="utf8")
        stamp=path.stat();ns=max(stamp.st_mtime_ns,old_ns+1000000);os.utime(path,ns=(stamp.st_atime_ns,ns))
    def verify(self,snapshot=None):return lb._verified_legacy_identity(self.old_path,self.current_path,self.old_id,snapshot or self.snapshot)
    def rows(self):
        return [dict(id="clean:"+self.work,book_id=self.current_id,book_md5=self.md5,work_id=self.work,historical=False),
                dict(id="tts:"+self.old_id,book_id=self.old_id,book_md5=self.md5,work_id=None,historical=True,retired=False)]
    def annotate(self,rows=None,canonical=None,paths=None):
        rows=rows or self.rows();lb._annotate_verified_legacy_identity(rows,canonical or {self.work:self.snapshot},paths or {self.old_id:self.old_path,self.current_id:self.current_path});return rows
    def test_exact_old_id_geometry_proof_and_cache(self):
        self.assertTrue(self.verify());self.assertTrue(self.verify())
        ci=lb._tts_ordered_identity_proof.cache_info();self.assertEqual((ci.misses,ci.hits),(2,2))
        rows=self.annotate();old=rows[1]
        self.assertEqual((old["book_id"],old["historical"],old["work_id"]),(self.old_id,True,None))
        self.assertEqual((old["same_current_book_id"],old["same_current_work_id"],old["same_content_evidence"]),(self.current_id,self.work,"legacy_id_geometry_v1"))
    def test_same_md5_changed_order_title_or_missing_sentence_proof_never_merges(self):
        for kind,chapters in [("order",{"0":dict(index=0,title="第1章",sentences=["乙。","甲。"]),"1":self.old["chapters"]["1"]}),
            ("title",{"0":dict(index=0,title="错章名",sentences=["甲。","乙。"]),"1":self.old["chapters"]["1"]}),
            ("missing",{"0":dict(index=0,title="第1章",sentences=None),"1":self.old["chapters"]["1"]})]:
            with self.subTest(kind=kind):
                self.write(self.old_path,{**self.old,"chapters":chapters});self.assertFalse(self.verify());self.assertNotIn("same_current_book_id",self.annotate()[1])
    def test_stale_current_wrong_work_and_different_format_refused(self):
        self.assertFalse(self.verify({**self.snapshot,"revision":"different"}))
        self.assertFalse(self.verify({**self.snapshot,"text_md5":"6"*32}))
        self.assertFalse(self.verify({**self.snapshot,"splitter_signature":"different"}))
        self.write(self.old_path,{**self.old,"canonical_ref":"other-work"});self.assertFalse(self.verify())
        self.write(self.old_path,{**self.old,"id_version":2});self.assertFalse(self.verify())
        self.write(self.old_path,{**self.old,"file_md5":"5"*32});self.assertFalse(self.verify())
        self.write(self.old_path,{**self.old,"retired":True});self.assertFalse(self.verify())
    def test_ambiguous_current_and_missing_current_registration_no_annotation(self):
        current2={**self.snapshot,"work_id":"work2","book_id":"bk_"+"6"*32}
        rows=self.rows()+[dict(id="clean:work2",book_id=current2["book_id"],book_md5=self.md5,historical=False)]
        self.assertNotIn("same_current_book_id",self.annotate(rows, {self.work:self.snapshot,"work2":current2})[1])
        self.assertNotIn("same_current_book_id",self.annotate(paths={self.old_id:self.old_path})[1])
    def test_real_catalog_rows_response_preserves_original_id(self):
        server=Mock();server.service.canonical_list.return_value=[self.snapshot];server.library.get_book_raw.return_value={"work_id":self.work}
        with patch.object(lb,"origins_progress",return_value={"book_md5s":{},"remaining":0}),patch.object(lb,"_reader_entries",return_value=[]),patch.object(lb,"catalog",return_value=[("clean:"+self.work,"Current",None),("tts:"+self.current_id,"Current",self.current_path),("tts:"+self.old_id,"Legacy",self.old_path)]):
            result=lb.catalog_rows(server)
        old=next(row for row in result["books"] if row["book_id"]==self.old_id)
        self.assertTrue(old["historical"]);self.assertEqual(old["same_current_book_id"],self.current_id)
        self.assertIsNone(old["work_id"]);self.assertEqual(len(result["books"]),3)

if __name__=="__main__":unittest.main()
