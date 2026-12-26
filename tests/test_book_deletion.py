"""Integrated, isolated whole-book deletion through actual HTTP and Chromium."""
import json
import hashlib
import time
import subprocess
import urllib.request
from pathlib import Path
from unittest.mock import patch
import unittest

import requests

from tests import test_local_reader_migration as fixture
from reader_app.server import read_json_file,write_json_file,_pool_backend
from reader_app import book_deletion


class BookDeletionTests(unittest.TestCase):
    def setUp(self):
        f=fixture.LocalReaderMigrationTest("test_aac_old_geometry_and_exact_current_refs")
        f.setUp();self.addCleanup(f.tearDown);self.f=f
        self.shelf=f.admin.library
        self.af,self.mp,self.old=f.fixture()
        self.prefix=f.base+"/api/library/books/"+f.work+"/book-delete/"
        self.other=f.svc.canonical_import("第一章 另一版本\n    另一本书的独立正文。\n","语料迁移测试")
        self.shelf.link_canonical(self.other["work_id"])
        self.cleaning_dir=f.svc.books_dir/f.work;self.cleaning_dir.mkdir(parents=True,exist_ok=True)
        self.cleaning_file=self.cleaning_dir/"owned.txt";self.cleaning_file.write_text("仅测试目标专属正文")
        self.other_dir=f.svc.books_dir/self.other["work_id"];self.other_dir.mkdir(parents=True,exist_ok=True)
        self.other_file=self.other_dir/"owned.txt";self.other_file.write_text("另一本书保留")
        self.shelf.set_progress(dict(book_id=f.work,chapter=0,frac=.2))
        self.shelf.merge_bookmarks(dict(book_id=f.work,bookmarks=[dict(id="target-mark",chapter=0,sentence=1,text="test")]))
        self.shelf.set_progress(dict(book_id=self.other["work_id"],chapter=0,frac=.3))
        self.shelf.merge_bookmarks(dict(book_id=self.other["work_id"],bookmarks=[dict(id="other-mark",chapter=0,sentence=1,text="other")]))
        doc=read_json_file(self.shelf.books_file,{})
        target=next(b for b in doc["books"] if b["id"]==f.work)
        self.legacy="old-reader-id-"+f.work
        target.setdefault("legacy_ids",[]).append(self.legacy)
        self.old_text=self.shelf.books_dir/"old-test.txt";self.old_text.write_text("旧版仅测试")
        target.setdefault("legacy_migrations",[]).append(dict(reader_id=self.legacy,work_id=f.work,path=str(self.old_text),source_sha256=hashlib.sha256(self.old_text.read_bytes()).hexdigest()))
        doc["book_order"]=[f.work,self.other["work_id"]]
        write_json_file(self.shelf.books_file,doc,backup=False)
        with self.shelf.connection() as db:
            db.execute("INSERT INTO editions(id,signature,revision,volumes,tail) VALUES(?,?,?,?,?)",(self.legacy,"fixture","old","[]",""))
            db.execute("INSERT INTO sections(book,seq,title,volume,prefix,body) VALUES(?,?,?,?,?,?)",(self.legacy,0,"旧版",0,"","旧正文"))
            db.execute("INSERT INTO edited_positions VALUES(?,?,?)",(self.legacy,0,0))
            db.execute("INSERT INTO corrections(book,revision,chapter,position,before_text,after_text) VALUES(?,?,?,?,?,?)",(self.legacy,"old",0,0,"前","后"))

    def preview(self,status=200):
        p=requests.get(self.prefix+"preview",timeout=30)
        self.assertEqual(p.status_code,status,p.text[:1200]);return p.json()
    def delete(self,preview,status=200,confirm=True):
        r=requests.post(self.prefix+"commit",json=dict(token=preview.get("token"),confirm=confirm),timeout=30)
        self.assertEqual(r.status_code,status,r.text[:1200]);return r.json()

    def test_exact_whole_book_mixed_current_and_history_assets_removed(self):
        r=self.f.launch();self.assertEqual(r["job"]["status"],"completed",r)
        pool,_,_=_pool_backend();before=pool.stats()
        p=self.preview();self.assertEqual(p["cleaning"]["work_id"],self.f.work)
        self.assertEqual(p["identity"]["book_md5"],self.f.snap["book_md5"])
        self.assertEqual(p["audio"]["current_scopes"],1);self.assertEqual(p["audio"]["historical_scopes"],1)
        self.assertGreater(p["audio"]["asset_refs"],0);self.assertGreater(p["text_files"],1)
        self.assertTrue(self.cleaning_file.exists());self.assertTrue(self.old_text.exists())
        self.delete(p,400,False)
        # Actual previewed commit of isolated fixture only.
        result=self.delete(p);self.assertTrue(result["cleaning_deleted"]);self.assertTrue(result["ok"]);self.assertFalse(result["cleanup_pending"],result)
        self.assertIsNone(self.f.svc.db.get_book(self.f.work));self.assertIsNotNone(self.f.svc.db.get_book(self.other["work_id"]))
        self.assertFalse(self.cleaning_file.exists());self.assertFalse(self.old_text.exists());self.assertTrue(self.other_file.exists())
        self.shelf.ensure_canonical_views()
        doc=read_json_file(self.shelf.books_file,{})
        self.assertNotIn(self.f.work,{x.get("id") for x in doc["books"]})
        self.assertNotIn(self.f.work,doc.get("book_order",[]))
        self.assertIn(self.other["work_id"],{x.get("id") for x in doc["books"]})
        self.assertFalse(any(x.get("canonical_ref")==self.f.work for x in doc.get("legacy_audio_views",[])))
        self.assertNotIn("lib:"+self.f.work,self.shelf.list_progress()["items"])
        self.assertIn("lib:"+self.other["work_id"],self.shelf.list_progress()["items"])
        self.assertNotIn("lib:"+self.f.work,self.shelf.list_bookmarks()["items"])
        self.assertIn("lib:"+self.other["work_id"],self.shelf.list_bookmarks()["items"])
        with self.shelf.connection() as db:
            for table,key in (("sections","book"),("editions","id"),("corrections","book"),("edited_positions","book"),("clip_files","book"),("shelf_speech","book"),("shelf_sentence_audio","book")):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table} WHERE {key} IN (?,?)",(self.f.work,self.legacy)).fetchone()[0],0,table)
        after=pool.stats();self.assertEqual(after["references"],before["references"]-result["audio"]["released_refs"])
        self.assertFalse(any(self.f.root_audio.rglob("index.json")))
        self.delete(p,409)
        # An old browser cannot resurrect book-scoped reading state.
        for func,payload in [(self.shelf.set_progress,dict(book_id=self.f.work,chapter=1,frac=.5)),(self.shelf.merge_bookmarks,dict(book_id=self.f.work,bookmarks=[dict(id="late")]))]:
            with self.assertRaises(Exception):func(payload)
        print("Whole-book canonical, old and new assets and reader aliases deleted, same-title other work preserved",flush=True)

    def test_stale_preview_and_active_task_reject_before_files(self):
        p=self.preview()
        self.shelf.set_progress(dict(book_id=self.f.work,chapter=0,frac=.8))
        self.delete(p,409)
        self.assertTrue(self.cleaning_file.exists());self.assertTrue(self.af.exists())
        p=self.preview()
        with book_deletion.audio_access(self.shelf,self.f.work):self.delete(p,409)
        self.assertTrue(self.cleaning_file.exists());self.assertTrue(self.af.exists())
        with self.shelf.sync_guard:
            self.shelf.sync_jobs["busy"]={"id":"busy","kind":"voices","status":"running","book_id":self.f.work}
            self.shelf.sync_job_ids.append("busy")
        try:self.preview(409)
        finally:
            with self.shelf.sync_guard:self.shelf.sync_jobs.pop("busy",None);self.shelf.sync_job_ids.remove("busy")
        p=self.preview()
        fresh=self.f.svc.canonical_snapshot(self.f.work)
        self.f.svc.canonical_commit(self.f.work,fresh["revision"],fresh["text"].replace("春风","晚风"))
        self.delete(p,409)
        self.assertTrue(self.cleaning_file.exists());self.assertTrue(self.af.exists())
        self.assertIsNotNone(self.f.svc.db.get_book(self.f.work))

    def test_audio_commit_failure_keeps_body_text_and_reader_records(self):
        p=self.preview()
        from reader_app import book_audio_cleanup
        with patch.object(book_audio_cleanup,"apply",side_effect=ValueError("fixture failure")):
            r=requests.post(self.prefix+"commit",json=dict(token=p["token"],confirm=True),timeout=30)
            self.assertNotEqual(r.status_code,200)
        self.assertTrue(self.cleaning_file.exists());self.assertTrue(self.old_text.exists());self.assertTrue(self.af.exists())
        self.assertIsNotNone(self.f.svc.db.get_book(self.f.work))
        self.assertIn("lib:"+self.f.work,self.shelf.list_progress()["items"])

    def test_real_chromium_preview_cancel_and_explicit_delete(self):
        from tests.manage_cdp import chromium,connect
        from tests.test_batch_progress_layout import CDP
        browser=chromium()
        if not browser:self.skipTest("Chromium unavailable")
        profile=self.f.root/"book-delete-chrome";proc=None
        with patch.object(self.f.admin.local_speech,"proxy_target",return_value=None):
            try:
                proc=subprocess.Popen([browser,"--headless=new","--disable-gpu","--disable-background-networking","--no-first-run","--no-default-browser-check","--disable-extensions","--no-proxy-server","--mute-audio","--user-data-dir="+str(profile),"--remote-debugging-port=0","about:blank"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                port_path=profile/"DevToolsActivePort";deadline=time.monotonic()+10
                while not port_path.exists() and time.monotonic()<deadline:time.sleep(.05)
                port=port_path.read_text().splitlines()[0];op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
                tab=next(x for x in json.load(op.open("http://127.0.0.1:"+port+"/json/list",timeout=5)) if x["type"]=="page")
                with connect(tab["webSocketDebuggerUrl"],proxy=None) as ws:
                    c=CDP(ws);c.call("Runtime.enable");c.call("Page.enable");c.call("Page.navigate",url=self.f.base+"/manage")
                    card=f"Array.from(document.querySelectorAll('.book-card')).find(e=>e.textContent.includes('{self.f.snap['book_md5']}'))?.querySelector('[data-act=delete]')"
                    c.until("!!("+card+")")
                    c.js(card+".click()")
                    try:c.until("document.querySelector('#bookDeleteDialog').open&&!document.querySelector('#btnBookDeleteCommit').disabled")
                    except AssertionError:
                        print("Chrome delete modal diagnostics",c.errors,c.js("JSON.stringify({open:document.querySelector('#bookDeleteDialog').open,status:document.querySelector('#bookDeleteStatus').textContent,error:document.querySelector('#bookDeleteError').textContent,summary:document.querySelector('#bookDeleteSummary').textContent,toast:document.querySelector('#toast')?.textContent})"),flush=True);raise
                    self.assertTrue(c.js("document.querySelector('#bookDeleteSummary').textContent.includes('同时永久删除')&&document.querySelector('#bookDeleteSummary').textContent.includes('历史语料 1')"))
                    self.assertEqual(c.js("document.querySelectorAll('#bookDeleteDialog input[type=checkbox]').length"),0)
                    c.js("document.querySelector('#bookDeleteDialog [data-close]').click()")
                    c.until("!document.querySelector('#bookDeleteDialog').open");self.assertTrue(self.af.exists());self.assertIsNotNone(self.f.svc.db.get_book(self.f.work))
                    c.js(card+".click()");c.until("!document.querySelector('#btnBookDeleteCommit').disabled")
                    c.js("document.querySelector('#btnBookDeleteCommit').click()")
                    c.until("document.querySelector('#bookDeleteStatus').textContent.includes('已删除')")
                    c.until("!(" + card + ")")
                    self.assertFalse(c.errors,c.errors)
                    self.assertIsNone(self.f.svc.db.get_book(self.f.work));self.assertIsNotNone(self.f.svc.db.get_book(self.other["work_id"]))
                    print("Real Chrome actual preview default cleaning deletion, no checkbox, cancel preserved, confirm fixture removed",flush=True)
            finally:
                if proc:proc.terminate();proc.wait(10);time.sleep(.25)

    def test_retry_after_audio_committed_but_authority_transaction_failed(self):
        r=self.f.launch();self.assertEqual(r["job"]["status"],"completed",r)
        pool,_,_=_pool_backend();before=pool.stats()
        p=self.preview();refs=p["audio"]["asset_refs"]
        with patch.object(self.f.svc.db,"delete_book",side_effect=RuntimeError("fixture canonical commit failure")):
            failed=self.delete(p,409)
            self.assertTrue(failed["partial"]);self.assertTrue(failed["audio"]["ok"])
        # No attempt is made to reconstruct audio already successfully
        # deleted. Body/source and Reader metadata were rolled back.
        self.assertTrue(self.cleaning_file.exists());self.assertTrue(self.old_text.exists())
        self.assertIsNotNone(self.f.svc.db.get_book(self.f.work));self.assertIn("lib:"+self.f.work,self.shelf.list_progress()["items"])
        self.assertEqual(pool.stats()["references"],before["references"]-refs)
        self.assertFalse(any(self.f.root_audio.rglob("index.json")))
        p2=self.preview();self.assertEqual(p2["audio"]["asset_refs"],0)
        self.assertEqual(p2["audio"]["current_scopes"]+p2["audio"]["historical_scopes"],0)
        result=self.delete(p2);self.assertTrue(result["cleaning_deleted"]);self.assertFalse(result["cleanup_pending"])
        self.assertIsNone(self.f.svc.db.get_book(self.f.work));self.assertEqual(pool.stats()["references"],before["references"]-refs)
        self.assertTrue(self.other_file.exists())

    def _create_independent(self,text,name):
        rid="standalone-"+hashlib.sha256(text.encode()).hexdigest()[:16]
        local=self.shelf.books_dir/(rid+".txt");local.write_text(text)
        root=self.shelf.readaloud_dir/(rid+".readaloud")
        doc=read_json_file(self.shelf.books_file,{})
        doc["books"].append(dict(id=rid,name=name,book_path=self.shelf.store_path(local),audio_dir=self.shelf.store_path(root),
                                 canonical_conflict="isolated exact legacy test"))
        write_json_file(self.shelf.books_file,doc,backup=False)
        self.prefix=self.f.base+"/api/library/books/"+rid+"/book-delete/"
        return rid,local

    def test_unbound_legacy_unique_md5_match_and_no_match(self):
        source=self.f.svc.canonical_snapshot(self.other["work_id"])
        rid,local=self._create_independent(source["text"],"相同正文但另一个名称")
        p=self.preview();self.assertEqual(p["cleaning"]["work_id"],self.other["work_id"])
        self.assertEqual(p["cleaning"]["matched_by"],"unique_content_md5")
        self.assertEqual(p["identity"]["book_md5"],source["book_md5"])
        d=self.delete(p);self.assertTrue(d["cleaning_deleted"]);self.assertEqual(d["deleted"],rid)
        self.assertFalse(local.exists());self.assertIsNone(self.f.svc.db.get_book(self.other["work_id"]))
        self.assertIsNotNone(self.f.svc.db.get_book(self.f.work))
        text="第一章 独立旧书\n    没有精确匹配的旧阅读正文。\n"
        rid,local=self._create_independent(text,"语料迁移测试")
        p=self.preview();self.assertIsNone(p["cleaning"])
        d=self.delete(p);self.assertFalse(d["cleaning_deleted"]);self.assertFalse(local.exists())
        self.assertIsNotNone(self.f.svc.db.get_book(self.f.work));self.assertTrue(self.cleaning_file.exists())

    def test_linked_reader_file_and_other_crawler_reference_retained(self):
        spare=self.shelf.books_dir/"unrelated-orphan.txt";spare.write_text("不得从符号链接删除")
        linked=self.shelf.books_dir/"linked.txt";linked.symlink_to(spare)
        shared=self.shelf.books_dir/"shared-crawler.txt";shared.write_text("另一个清洗书目使用此文件")
        self.f.svc.db.update_book(self.other["work_id"],original_file=str(shared))
        doc=read_json_file(self.shelf.books_file,{})
        row=next(b for b in doc["books"] if b["id"]==self.f.work)
        for p in (linked,shared):
            row["legacy_migrations"].append(dict(reader_id=self.legacy,work_id=self.f.work,path=str(p),
                source_sha256=hashlib.sha256(p.read_bytes()).hexdigest()))
        write_json_file(self.shelf.books_file,doc,backup=False)
        p=self.preview();self.assertTrue(any("linked.txt" in s for s in p["retained_external_files"]))
        self.assertTrue(any("shared-crawler.txt" in s for s in p["retained_external_files"]))
        self.delete(p);self.assertTrue(spare.exists());self.assertTrue(linked.is_symlink());self.assertTrue(shared.exists())
        self.assertIsNotNone(self.f.svc.db.get_book(self.other["work_id"]))

    def test_canonical_revision_sql_cas_and_shared_state_lock(self):
        from reader_app import book_audio_cleanup
        import threading
        p=self.preview();apply=book_audio_cleanup.apply;observed=[]
        def after_audio(*args,**kw):
            def try_lock():
                got=self.f.svc._state_lock.acquire(timeout=.04);observed.append(got)
                if got:self.f.svc._state_lock.release()
            th=threading.Thread(target=try_lock);th.start();th.join(timeout=2)
            result=apply(*args,**kw)
            # External (not normal application) SQL write racing after the
            # audio commit. The primary DB transaction must refuse to
            # remove this changed identity even if it bypassed RLock.
            with self.f.svc.db._connection() as db:db.execute("UPDATE canonical_identity SET revision=? WHERE work_id=?",("f"*64,self.f.work))
            return result
        with patch.object(book_audio_cleanup,"apply",side_effect=after_audio):
            out=self.delete(p,409)
        self.assertEqual(observed,[False])
        self.assertTrue(out["partial"]);self.assertTrue(self.cleaning_file.exists());self.assertTrue(self.old_text.exists())
        self.assertIsNotNone(self.f.svc.db.get_book(self.f.work))
        with self.f.svc.db._connection() as db:
            self.assertEqual(db.execute("SELECT revision FROM canonical_identity WHERE work_id=?",(self.f.work,)).fetchone()[0],"f"*64)

    def test_lazy_identity_exact_match_not_false_absence(self):
        source=self.f.svc.canonical_snapshot(self.other["work_id"])
        rid,local=self._create_independent(source["text"],"旧独立清洗身份懒缓存")
        with self.f.svc.db._connection() as db:db.execute("DELETE FROM canonical_identity WHERE work_id=?",(self.other["work_id"],))
        p=self.preview();self.assertEqual(p["cleaning"]["work_id"],self.other["work_id"])
        self.assertEqual(p["cleaning"]["matched_by"],"unique_content_md5");self.assertTrue(local.exists())

    def test_exact_staged_text_recovery_and_post_commit_cleanup_retry(self):
        import os
        import tempfile
        plan=book_deletion._build(self.f.admin,self.f.work);c=plan["context"];files=plan["files"]
        root=self.shelf.dir/".book-deletion-staging";root.mkdir()
        stage=Path(tempfile.mkdtemp(prefix=self.f.work+"-",dir=root))
        data=dict(phase="audio_released",work_id=self.f.work,request_key=c["request_key"],
             reader_ids=c["reader_ids"],cleaning_deleted=True,identity={k:v for k,v in c["identity"].items() if k!="chapters"},
             state_proof=book_deletion._state_proof(c),files=files,dirs=plan["dirs"])
        (stage/"journal.json").write_text(json.dumps(data))
        src=Path(files[0]["path"]);os.rename(src,stage/"0");self.assertFalse(src.exists())
        url=self.f.base+"/api/library/book-deletion/"
        p=requests.get(url+"pending",timeout=8).json()["pending"][0]
        self.assertTrue(p["can_restore"],p);self.assertFalse(p["can_finalize"])
        r=requests.post(url+"finalize",json=dict(cleanup_id=p["cleanup_id"],stamp=p["stamp"],confirm=True,action="restore"),timeout=8)
        self.assertEqual(r.status_code,200,r.text);self.assertTrue(r.json()["restored"]);self.assertTrue(src.exists());self.assertFalse(stage.exists())
        # Now simulate filesystem unlink failure ONLY on committed body
        # staging. The actual authority/reader commit must stay successful,
        # not restore legally deleted audio/text registrations.
        p=self.preview();original_unlink=Path.unlink;failed=[]
        def fail_once(path,*args,**kwargs):
            if ".book-deletion-staging" in path.parts and path.name.isdigit() and not failed:
                failed.append(path);raise OSError("fixture stage cleanup failed")
            return original_unlink(path,*args,**kwargs)
        with patch.object(Path,"unlink",fail_once):
            result=self.delete(p)
        self.assertTrue(result["cleanup_pending"]);self.assertIsNone(self.f.svc.db.get_book(self.f.work));self.assertTrue(failed[0].exists())
        p=requests.get(url+"pending",timeout=8).json()["pending"][0]
        self.assertTrue(p["can_finalize"],p);self.assertFalse(p.get("can_restore",False))
        r=requests.post(url+"finalize",json=dict(cleanup_id=p["cleanup_id"],stamp=p["stamp"],confirm=True,action="finalize"),timeout=8)
        self.assertEqual(r.status_code,200,r.text);self.assertFalse(r.json()["cleanup_pending"]);self.assertFalse(failed[0].exists())
        self.assertIsNone(self.f.svc.db.get_book(self.f.work));self.assertTrue(self.other_file.exists())

    def test_new_crawler_task_cas_and_migration_history_removed_on_retry(self):
        from reader_app import book_audio_cleanup
        journal=self.shelf.dir/"pool-migration-jobs.json"
        write_json_file(journal,{"jobs":{self.f.work:{"work_id":self.f.work,"status":"completed"},
                                       self.other["work_id"]:{"work_id":self.other["work_id"],"status":"completed"}}},backup=False)
        p=self.preview();self.assertEqual(p["reader_state"]["completed_migration_jobs"],1)
        original=book_audio_cleanup.apply;inserted=[]
        def raced(*a,**kw):
            r=original(*a,**kw)
            # Simulate an external task writer bypassing normal shared RLock.
            inserted.append(self.f.svc.db.create_task("crawl",book_id=self.f.work))
            return r
        with patch.object(book_audio_cleanup,"apply",side_effect=raced):
            failure=self.delete(p,409)
        self.assertTrue(failure["partial"]);self.assertTrue(self.cleaning_file.exists())
        self.assertIsNotNone(self.f.svc.db.get_book(self.f.work));self.assertEqual(len(self.f.svc.db.active_tasks_for_book(self.f.work)),1)
        self.f.svc.db.finish_task(inserted[0]["id"],status="cancelled",message="fixture")
        p=self.preview();out=self.delete(p);self.assertTrue(out["cleaning_deleted"])
        jobs=read_json_file(journal,{})["jobs"]
        self.assertNotIn(self.f.work,jobs);self.assertIn(self.other["work_id"],jobs)
