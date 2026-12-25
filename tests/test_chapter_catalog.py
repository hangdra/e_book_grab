"""Pinned chapter directory: actual routes, isolated TEMP only, no corpus scan."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

BASE="/api/v1/reader/books/"


class ChapterCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ,NOVEL_TTS_DATA_DIR=str(self.temp/"tts"),
            NOVEL_TTS_CACHE_DIR=str(self.temp/"cache"),NOVEL_TTS_TMP=str(self.temp/"tmp"),
            EBOOK_DATA_DIR=str(self.temp/"ebook"),NOVEL_TTS_SHARED_POOL="1"))
        from novel_tts.services import library
        from novel_tts.api.reader import router
        self.lib=library
        for name,value in {"_INDEX":None,"_BOOK_CACHE":{},"_VOICES_CACHE":{},
            "_STATS_CACHE":{},"_SUMMARY_CACHE":{},"_JOBS":{}}.items():
            self.enterContext(patch.object(library,name,value))
        app=FastAPI();app.include_router(router)
        self.client=self.enterContext(TestClient(app,client=("127.0.0.1",50000)))

    def get(self,book,code=200):
        r=self.client.get(BASE+book+"/chapters")
        self.assertEqual(r.status_code,code,r.text[:500]);return r

    @contextmanager
    def no_corpus_or_parsing(self):
        with ExitStack() as stack:
            def forbid(*a,**kw):
                raise AssertionError("catalog attempted expensive or write path")
            for name in ("status","_ensure_identity","list_variants","variant_stats",
                         "_load_voices","_read_summary","_valid_chunks","job_state","_active_job",
                         "find_chunk_audio","_save_index","_write_book","_atomic_write_json"):
                stack.enter_context(patch.object(self.lib,name,side_effect=forbid))
            stack.enter_context(patch.object(self.lib.chapter_coverage,"augment",side_effect=forbid))
            for name in ("book_md5","chapter_md5","sentence_md5"):
                stack.enter_context(patch.object(self.lib.identity,name,side_effect=forbid))
            stack.enter_context(patch.object(self.lib.book_import,"parse_book",side_effect=forbid))
            stack.enter_context(patch.object(sqlite3,"connect",side_effect=forbid))
            stack.enter_context(patch.object(Path,"read_bytes",side_effect=forbid))
            yield

    def ingest(self,raw):
        lib=self.lib
        ch=lib.book_import.chapters_for_register(lib.book_import.parse_book(raw.decode("utf8")))
        digest=lib.identity.book_md5({str(x["index"]):x for x in ch})
        rev=hashlib.sha256(raw).hexdigest()
        return lib.import_canonical_text("fixture.txt",raw,name="目录测试",canonical_ref=uuid4().hex,
            expected_md5=digest,canonical_revision=rev,expected_book_id=lib.identity.book_id_from_md5(digest),
            content_sha256=rev)

    def test_real_canonical_registration_same_geometry_and_no_status(self):
        reg=self.ingest("""第一章 目录测试
第一句原文。第二句原文！

第二章 流程
测试正文。
""".encode("utf8"))
        book=reg["book_id"]
        slow=self.client.get(BASE+book+"/status?include_checkpoints=false").json()
        saved=(self.lib.locate(book)/"book.json").read_bytes()
        with self.no_corpus_or_parsing():
            new=self.get(book).json()
        self.assertTrue(new["directory_only"])
        for key in ("book_id","tts_book_id","book_md5","name","canonical_ref","canonical_revision",
                    "total_chapters","total"):
            self.assertEqual(slow[key],new[key],key)
        self.assertEqual([{k:x[k] for k in ("index","title","chars","sentences","md5")}
                          for x in slow["chapters"]],new["chapters"])
        self.assertTrue(all(set(x)=={"index","title","chars","sentences","md5"} for x in new["chapters"]))
        self.assertEqual((self.lib.locate(book)/"book.json").read_bytes(),saved)

    def test_invalid_missing_and_legacy_read_only(self):
        lib=self.lib
        book="legacycatalog"
        d=self.temp/book
        meta=dict(id=book,name="旧书",chapters={"10":dict(index=10,title="第十",chars=2,sentences=["甲乙"]),
            "2":dict(index=2,title="第二",chars=3,sentences=["甲乙丙"])},total=2)
        lib._atomic_write_json(d/"book.json",meta);lib._register_index(book,d,meta["name"])
        before=(d/"book.json").read_bytes()
        with self.no_corpus_or_parsing():
            self.get("no-such-book",404);self.get("bad!",400)
            data=self.get(book).json()
            self.assertEqual([r["index"] for r in data["chapters"]],[2,10])
            self.assertEqual(data["book_md5"],"")
            self.assertEqual([x["md5"] for x in data["chapters"]],["",""])
        self.assertEqual(before,(d/"book.json").read_bytes())

    def test_canonical_header_invalid_rejected_not_repaired(self):
        lib=self.lib
        book="bk_"+"0"*32
        d=self.temp/book
        lib._atomic_write_json(d/"book.json",dict(id=book,content_id=book,canonical_ref=uuid4().hex,
            md5="a"*32,book_id_contract=lib.identity.book_id_contract(),chapters={}))
        lib._register_index(book,d,"错配")
        with self.no_corpus_or_parsing():self.get(book,400)

    def test_three_cold_books_3000_chapters_90000_sentences(self):
        # Build registered metadata fixtures up front. Request time must not
        # perform any of this content hashing or per-sentence processing.
        lib=self.lib; books=[]; expected={}; names={}
        for n in range(3):
            chapters={}
            for i in range(1000):
                rows=[f"第{n}本测试书，第{i}章第{j}句话，模拟独立目录元数据。" for j in range(30)]
                chapters[str(i)]=dict(index=i,title=f"第{i+1}章 测试目录",chars=sum(map(len,rows)),
                    md5=lib.identity.chapter_md5(rows),sentences=rows,hash=lib._hash_sentences(rows))
            digest=lib.identity.book_md5(chapters)
            contract=lib.identity.book_id_contract()
            book=lib.identity.book_id_from_md5(digest,**contract)
            d=self.temp/book; name=f"测试书{n}"; names[book]=name
            lib._atomic_write_json(d/"book.json",dict(id=book,content_id=book,name=name,md5=digest,
                canonical_ref=uuid4().hex,canonical_revision=hashlib.sha256(book.encode()).hexdigest(),
                book_id_contract=contract,total=1000,chapters=chapters))
            lib._register_index(book,d,name);books.append(book)
            expected[book]=sum(ch["chars"] for ch in chapters.values())
        lib._INDEX=None;lib._BOOK_CACHE={}
        reads=[];read_text=Path.read_text
        def guarded(fp,*args,**kwargs):
            self.assertIn(fp.name,{"books.json","book.json"})
            reads.append(fp)
            return read_text(fp,*args,**kwargs)
        def request(book):
            tic=time.perf_counter();r=self.get(book);elapsed=time.perf_counter()-tic
            d=r.json()
            self.assertEqual(d["name"],names[book])
            self.assertEqual(d["total_chapters"],1000)
            self.assertEqual(sum(ch["sentences"] for ch in d["chapters"]),30000)
            self.assertEqual(sum(ch["chars"] for ch in d["chapters"]),expected[book])
            self.assertEqual([ch["index"] for ch in d["chapters"]],list(range(1000)))
            self.assertNotIn("done_chars",d["chapters"][0]);self.assertNotIn("voices",d)
            self.assertLess(len(r.content),200000,"directory must not contain sentences/audio")
            return elapsed,len(r.content)
        with self.no_corpus_or_parsing(),patch.object(Path,"read_text",guarded):
            tic=time.perf_counter()
            with ThreadPoolExecutor(max_workers=3) as ex:result=list(ex.map(request,books))
            total=time.perf_counter()-tic
        self.assertEqual(sum(x.name=="book.json" for x in reads),3)
        self.assertEqual(sum(x.name=="books.json" for x in reads),1)
        print("cold chapter HTTP ms per book",[round(t*1000,2) for t,_ in result],
              "concurrent wall ms",round(total*1000,2),"response bytes",[n for _,n in result])


if __name__=="__main__":unittest.main()
