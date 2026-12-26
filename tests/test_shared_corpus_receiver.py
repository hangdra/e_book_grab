"""Shared receive queue regression: actual Opus bytes, exact chapter identity,
bounded cross-book transactions, pause/cancel, and partial failure recovery."""
from contextlib import closing
from copy import deepcopy
import io
import json
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch
from importlib.util import find_spec
from tempfile import TemporaryFile
import zipfile

from tests import test_corpus_transfer as fixtures


@unittest.skipUnless(find_spec("numpy") and find_spec("soundfile"),"optional audio dependencies")
class SharedCorpusReceiverTest(unittest.TestCase):
    setUp=fixtures.CorpusTransferTest.setUp
    package=fixtures.CorpusTransferTest.package

    def _v1(self,session,folder,local=0,allowed=None,metrics=None):
        return self.transfer.receive(self.dest,self.package(),self.book,0,self.md5,self.variant,self.expected,
                local,folder,self.reader.atomic_write_bytes,session=session,allowed=allowed,metrics=metrics)

    def _v2(self,local_indices=(2,3)):
        with zipfile.ZipFile(io.BytesIO(self.package())) as z:
            old=json.loads(z.read("manifest.json"))
            blobs={p:z.read("packs/"+p+".bin") for p in old["packs"]}
        chap0=old["chunks"];chap1=deepcopy(chap0)
        for m in chap1:m["chapter"]=1
        document=dict(protocol="reader-pool-transfer-v2",book_id=self.book,book_md5=old["book_md5"],
                      variant=self.variant,revision="r1",chapters=[
                          dict(chapter=0,chapter_md5=self.md5,chunks=chap0),
                          dict(chapter=1,chapter_md5=self.md5,chunks=chap1)],
                      assets=old["assets"],packs=old["packs"])
        def encode(doc):
            buf=io.BytesIO()
            with zipfile.ZipFile(buf,"w",compression=zipfile.ZIP_STORED) as z:
                z.writestr("manifest.json",json.dumps(doc))
                for p,b in blobs.items():z.writestr("packs/"+p+".bin",b)
            return buf.getvalue()
        plans={i:dict(md5=self.md5,expected=self.expected,local_chapter=loc,folder=self.folder)
               for i,loc in enumerate(local_indices)}
        return document,blobs,encode,plans

    def _prepare(self,payload,plans,revision="r1"):
        return self.transfer.prepare_receive_v2(payload,self.book,self.lib._read_book(self.book)["md5"],
                            self.variant,revision,plans,write=self.reader.atomic_write_bytes,
                            expected_sha256=self.transfer.digest(payload))

    def test_two_books_one_writer_full_fk_and_exact_bodies(self):
        from novel_tts.services import corpus_receive
        package=self.package()
        barrier=threading.Barrier(4)
        folders=[self.root/("book-%d"%n) for n in range(4)]
        out=[];errors=[];owners=[];writer_threads=[]
        commit=corpus_receive._commit
        def capture(pool,prepared,writer,metrics):
            db=writer._connection(pool)
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0],"wal")
            self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0],2)
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0],1)
            self.assertEqual(db.execute("PRAGMA cache_size").fetchone()[0],-256*1024)
            writer_threads.append((threading.get_ident(),len(prepared)))
            return commit(pool,prepared,writer,metrics)
        def run(folder):
            session=self.transfer.shared_receiver(self.dest)
            try:
                folder.mkdir();owners.append((threading.get_ident(),session.coordinator))
                barrier.wait(3);m={}
                rows=self.transfer.receive(self.dest,package,self.book,0,self.md5,self.variant,self.expected,
                        0,folder,self.reader.atomic_write_bytes,session=session,metrics=m)
                out.append((rows,m))
            except BaseException as e:errors.append(e)
            finally:session.close()
        with patch.object(corpus_receive,"_commit",side_effect=capture),patch.object(self.assets.AssetPool,"_decode",side_effect=AssertionError("no transcode")):
            threads=[threading.Thread(target=run,args=(f,)) for f in folders]
            for t in threads:t.start()
            for t in threads:t.join(8)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(errors,[]);self.assertEqual(len(out),4)
        self.assertEqual(len({id(c) for _,c in owners}),1)
        self.assertEqual(len({tid for tid,_ in writer_threads}),1)
        self.assertNotIn(writer_threads[0][0],{tid for tid,_ in owners})
        self.assertTrue(any(n>1 for _,n in writer_threads),writer_threads)
        self.assertEqual(sum(n for _,n in writer_threads),4)
        self.assertFalse(owners[0][1].thread.is_alive())
        self.assertEqual(self.dest.stats()["references"],32)
        expected=self.transfer._load_bundle(package,self.book,0,self.md5,self.variant,self.expected)[3]
        with closing(sqlite3.connect(self.dest.db_path.as_uri()+"?mode=ro",uri=True)) as db:
            self.assertEqual(dict(db.execute("SELECT id,blob FROM packs")),expected)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
        for f in folders:self.assertEqual(len(list(f.glob("*.json"))),4)

    def test_v2_seekable_file_pack_dedup_and_identity_rejection(self):
        doc,blobs,encode,plans=self._v2();raw=encode(doc)
        for broken in (dict(doc,book_md5="wrong"),dict(doc,revision="wrong"),dict(doc,chapters=doc["chapters"][:1])):
            with self.assertRaises(self.transfer.TransferError):self._prepare(encode(broken),plans)
        with self.assertRaises(self.transfer.TransferError):
            self.transfer.prepare_receive_v2(raw,self.book,doc["book_md5"],self.variant,"r1",plans,
                    write=self.reader.atomic_write_bytes,expected_sha256="0"*64)
        self.assertEqual(self.dest.stats()["references"],0)
        with TemporaryFile() as f:
            f.write(raw);p=self.transfer.prepare_receive_v2(f,self.book,doc["book_md5"],self.variant,"r1",plans,
                    write=self.reader.atomic_write_bytes,expected_sha256=self.transfer.digest(raw))
            self.assertFalse(f.closed);self.assertEqual(len(p),2)
            for key,blob in p[0].blobs.items():
                self.assertIs(blob,p[1].blobs[key]) # same file-backed member
                self.assertFalse(isinstance(blob,bytes))
                self.assertEqual(len(blob),len(blobs[key]))
            session=self.transfer.shared_receiver(self.dest)
            try:
                m={};rows=self.transfer.receive_prepared(self.dest,p,session=session,metrics=m)
                self.assertEqual([k for k,_ in rows],[2,3])
                self.assertEqual(m["persist_writer_transactions"],1)
                self.assertEqual(m["persist_writer_group_members"],2)
                self.assertEqual(len(list(self.folder.glob("*.json"))),8)
                self.assertEqual(self.dest.stats()["references"],16)
                again=self.transfer.receive_prepared(self.dest,p,session=session)
                self.assertEqual(again,rows);self.assertEqual(self.dest.stats()["references"],16)
            finally:session.close()
        with closing(sqlite3.connect(self.dest.db_path.as_uri()+"?mode=ro",uri=True)) as db:
            self.assertEqual(dict(db.execute("SELECT id,blob FROM packs")),blobs)

    def test_file_corruption_after_validation_rejected_before_sql(self):
        import struct
        doc,blobs,encode,plans=self._v2();raw=encode(doc)
        with TemporaryFile() as f:
            f.write(raw);prepared=self.transfer.prepare_receive_v2(f,self.book,doc["book_md5"],self.variant,"r1",plans,
                    write=self.reader.atomic_write_bytes,expected_sha256=self.transfer.digest(raw))
            # Only mutate this test's own anonymous temp archive; the reader
            # must recheck the BLOB that is loaded for the SQL batch.
            pk=next(iter(prepared[0].blobs))
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                off=z.getinfo("packs/"+pk+".bin").header_offset
            f.seek(off+26);name_len,extra_len=struct.unpack("<HH",f.read(4))
            offset=off+30+name_len+extra_len;f.seek(offset);b=f.read(1)
            f.seek(offset);f.write(bytes([b[0]^1]));f.flush()
            session=self.transfer.shared_receiver(self.dest)
            try:
                with self.assertRaises(self.transfer.TransferError):
                    self.transfer.receive_prepared(self.dest,[prepared[0]],session=session)
            finally:session.close()
        self.assertEqual(self.dest.stats()["references"],0);self.assertEqual(list(self.folder.iterdir()),[])

    def test_deferred_pending_item_does_not_publish_or_block_other_book(self):
        from novel_tts.services import corpus_receive
        package=self.package();first_in=threading.Event();release=threading.Event()
        queued=threading.Event();paused=threading.Event();results={};errors={}
        first=self.root/"first";first.mkdir();second=self.root/"second";second.mkdir()
        original=corpus_receive._commit
        def block(pool,prepared,writer,metrics):
            if prepared[0].folder==first.resolve():first_in.set();self.assertTrue(release.wait(5))
            return original(pool,prepared,writer,metrics)
        def run(name,path,guard):
            session=self.transfer.shared_receiver(self.dest)
            try:results[name]=self.transfer.receive(self.dest,package,self.book,0,self.md5,self.variant,
                        self.expected,0,path,self.reader.atomic_write_bytes,session=session,allowed=guard)
            except BaseException as e:errors[name]=e
            finally:session.close()
        def guard():
            queued.set()
            return not paused.is_set()
        with patch.object(corpus_receive,"_commit",side_effect=block):
            t1=threading.Thread(target=run,args=("first",first,lambda:True));t1.start()
            self.assertTrue(first_in.wait(3))
            t2=threading.Thread(target=run,args=("second",second,guard));t2.start()
            self.assertTrue(queued.wait(3));paused.set();release.set()
            t1.join(8);t2.join(8)
            self.assertFalse(t1.is_alive() or t2.is_alive())
        self.assertEqual(len(results["first"]),4);self.assertIsInstance(errors["second"],self.transfer.ReceiveDeferred)
        self.assertEqual(list(second.iterdir()),[]);self.assertEqual(self.dest.stats()["references"],8)
        session=self.transfer.shared_receiver(self.dest)
        try:self.assertEqual(len(self._v1(session,second)),4)
        finally:session.close()
        self.assertEqual(self.dest.stats()["references"],16)

    def test_group_conflict_rolls_back_and_only_publishes_valid_chapter(self):
        # Build an exact preexisting destination generation at chapter 3
        # then deliberately corrupt ONLY its refs, in this isolated fixture.
        doc,blobs,encode,plans=self._v2();raw=encode(doc);prepared=self._prepare(raw,plans)
        good_target=self.folder/"c0002-000.json";bad_target=self.folder/"c0003-000.json"
        session=self.transfer.shared_receiver(self.dest)
        try:self.transfer.receive_prepared(self.dest,[prepared[1]],session=session)
        finally:session.close()
        prior=bad_target.read_bytes()
        manifest=json.loads(prior);part=manifest["pool"]["parts"][0]
        with closing(sqlite3.connect(self.dest.db_path)) as db,db:
            replacement=db.execute("SELECT id FROM assets WHERE id<>? LIMIT 1",(part["asset_id"],)).fetchone()[0]
            db.execute("UPDATE refs SET asset=? WHERE owner=? AND generation=? AND position=0",
                       (replacement,manifest["pool_owner"],manifest["pool_generation"]))
        session=self.transfer.shared_receiver(self.dest)
        try:
            with self.assertRaises(self.transfer.ReceivePartialError) as got:
                self.transfer.receive_prepared(self.dest,prepared,session=session)
            self.assertEqual([i for i,_ in got.exception.receipts],[2])
            self.assertIsInstance(got.exception.cause,self.transfer.TransferError)
            self.assertTrue(good_target.is_file());self.assertEqual(bad_target.read_bytes(),prior)
            self.assertEqual(self.dest.stats()["references"],16)
        finally:session.close()
        with closing(sqlite3.connect(self.dest.db_path)) as db,db:
            db.execute("UPDATE refs SET asset=? WHERE owner=? AND generation=? AND position=0",
                       (part["asset_id"],manifest["pool_owner"],manifest["pool_generation"]))
        session=self.transfer.shared_receiver(self.dest)
        try:self.assertEqual(len(self.transfer.receive_prepared(self.dest,prepared,session=session)),2)
        finally:session.close()
        self.assertEqual(self.dest.stats()["references"],16)
