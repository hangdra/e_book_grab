"""GET progress/bookmarks remain responsive while canonical work is blocked (TEMP only)."""
import json,tempfile,threading,time,unittest
from pathlib import Path
from unittest.mock import patch
import requests
from ebook_crawler.config import Settings
from ebook_crawler.service import LibraryService
from ebook_crawler.server import AdminServer,AdminHandler
from reader_app.server import ApiError,write_json_file

class ReaderReadOnlyStateTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.svc=LibraryService(Settings(data_dir=self.root,web_dir=self.root),start_workers=False)
        self.addCleanup(self.svc.shutdown)
        snap=self.svc.canonical_import("第一章 春\n    春风来了。测试句。\n","test",source="migration");self.work=snap["work_id"];self.key="lib:"+self.work
        self.admin=AdminServer(("127.0.0.1",0),AdminHandler,self.svc,self.root)
        self.addCleanup(self.admin.server_close)
        self.shelf=self.admin.library;self.shelf.ensure_canonical_views()
        self.shelf.set_progress(dict(book_id=self.work,chapter=0,frac=.5))
        self.shelf.merge_bookmarks(dict(book_id=self.work,bookmarks=[dict(id="b1",chapter=0,sentence=0,text="春风来了。")]))

    def test_http_reads_not_blocked_by_global_canonical_lock(self):
        thread=threading.Thread(target=self.admin.serve_forever,daemon=True);thread.start()
        locked=threading.Event();release=threading.Event()
        def work():
            with self.svc._state_lock:
                locked.set();release.wait(5)
        hold=threading.Thread(target=work,daemon=True);hold.start();self.assertTrue(locked.wait(1))
        base=f"http://127.0.0.1:{self.admin.server_port}/api/library"
        try:
            t=time.monotonic();p=requests.get(base+"/progress",timeout=1);b=requests.get(base+"/bookmarks",params=dict(key=self.key),timeout=1)
            self.assertLess(time.monotonic()-t,1);self.assertEqual(p.status_code,200,p.text);self.assertEqual(b.status_code,200,b.text)
            self.assertEqual(p.json()["items"][self.key]["frac"],.5);self.assertEqual(b.json()["bookmarks"][0]["id"],"b1");self.assertFalse(release.is_set())
        finally:
            release.set();hold.join(2);self.admin.shutdown();thread.join(2)

    def test_read_entry_responsive_while_remote_availability_is_blocked(self):
        self.shelf.add_service({"name":"blocked remote","url":"http://127.0.0.1:49152","is_default":True})
        thread=threading.Thread(target=self.admin.serve_forever,daemon=True);thread.start()
        remote_enter=threading.Event();remote_release=threading.Event()
        def blocked(*args,**kwargs):
            remote_enter.set();remote_release.wait(8);return []
        base=f"http://127.0.0.1:{self.admin.server_port}"
        lock_enter=threading.Event();lock_release=threading.Event()
        def holder():
            with self.svc._state_lock:
                lock_enter.set();lock_release.wait(8)
        lock_thread=None
        try:
            with patch.object(self.shelf,"_remote_books",side_effect=blocked):
                r=requests.get(base+"/api/library/remote-availability",timeout=2);self.assertEqual(r.status_code,200,r.text);self.assertTrue(remote_enter.wait(2),"remote worker did not enter")
                lock_thread=threading.Thread(target=holder,daemon=True);lock_thread.start();self.assertTrue(lock_enter.wait(2),"remote worker held canonical lock over network")
                paths=["/ds2V2.html?book="+self.work,"/api/library/books?directory=1","/api/library/books/"+self.work+"?directory=1","/api/library/books/"+self.work+"/edition","/api/library/progress","/api/library/bookmarks?key="+self.key]
                timings=[];responses=[]
                for path in paths:
                    t=time.monotonic();r=requests.get(base+path,timeout=2);timings.append(time.monotonic()-t);responses.append(r);self.assertEqual(r.status_code,200,(path,r.text[:200]))
                self.assertTrue(all(x<2 for x in timings),timings);self.assertFalse(remote_release.is_set());self.assertFalse(lock_release.is_set())
                header=responses[2].json()["book"];edition=responses[3].json();self.assertEqual(header["id"],self.work);self.assertEqual(edition["book_id"],header["book_id"]);self.assertEqual(responses[4].json()["items"][self.key]["frac"],.5);self.assertEqual(responses[5].json()["bookmarks"][0]["id"],"b1")
                print("independent reader route seconds",[round(x,4) for x in timings])
        finally:
            lock_release.set();remote_release.set()
            if lock_thread:lock_thread.join(2)
            self.admin.shutdown();thread.join(2)

    def test_atomic_snapshots_and_unreadable_files_not_fake_empty(self):
        problems=[]
        write_json_file(self.shelf.progress_file,dict(version=1,items={"n":dict(a=0,b=0)}),backup=False)
        def writer():
            for n in range(30):
                write_json_file(self.shelf.progress_file,dict(version=1,items={"n":dict(a=n,b=n)}),backup=False)
        thread=threading.Thread(target=writer);thread.start()
        while thread.is_alive():
            item=self.shelf.list_progress()["items"]["n"]
            if item["a"]!=item["b"]:problems.append(item)
        thread.join();self.assertFalse(problems)
        for path,reader in ((self.shelf.progress_file,self.shelf.list_progress),(self.shelf.bookmarks_file,self.shelf.list_bookmarks)):
            path.write_text("{",encoding="utf8")
            with self.assertRaises(ApiError) as exc:reader()
            self.assertEqual(exc.exception.status,503);self.assertEqual(path.read_text(),"{")

    def test_alias_transition_retries_and_no_false_empty_bookmarks(self):
        with patch.object(self.shelf,"_resolve_reader_id",side_effect=["old",self.work]):
            self.assertEqual(self.shelf.list_bookmarks("lib:old")["bookmarks"][0]["id"],"b1")
        with patch.object(self.shelf,"_resolve_reader_id",return_value="old"),patch.object(self.shelf,"_canonical_refreshing",True):
            with self.assertRaises(ApiError) as exc:self.shelf.list_bookmarks("lib:old")
            self.assertEqual(exc.exception.status,503)
