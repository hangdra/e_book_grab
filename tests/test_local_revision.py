import base64
import tempfile
import threading
import unittest
import json
import http.client
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace


class LocalRevisionTest(unittest.TestCase):
    def test_local_exact_references_and_history(self):
        from ebook_crawler.config import Settings
        from ebook_crawler.service import LibraryService
        from ebook_crawler.local_revision import commit,_identity
        from reader_app.shelf import Shelf
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            service=LibraryService(Settings(data_dir=root,web_dir=root),start_workers=False)
            service.auto_translate_on_complete=False
            self.addCleanup(service.shutdown)
            shelf=Shelf(root/"reader")
            def upload(name,text):
                return service.import_txt_book(name+".txt",base64.b64encode(text.encode()).decode())["book"]["id"]
            text="第一章 正文\n\n甲句。删句。乙句。\n\n第二章 后续\n\n保留。终句。"
            key=upload("测试",text)
            other=upload("测试","第一章 其他\n\n无关。")
            self.assertNotEqual(key,other)
            original=service.download_info(key,"original")[0]
            old=_identity(original)
            r=shelf.publish("clean:"+key,"测试",original,"原文")["id"]
            old_path=shelf.resolve_user_path(shelf.get_book_raw(r)["book_path"])
            old_bytes=shelf.book_bytes(shelf.get_book_raw(r))
            self.assertFalse(old_path.exists())
            shelf.merge_bookmarks(dict(book_id=r,bookmarks=[dict(id="delete",chapter=0,sentence=1,text="删句。"),dict(id="keep",chapter=0,sentence=2,text="乙句。")]))
            new_text=original.replace("删句。","")
            new=_identity(new_text)
            tts=root/"synthesis";tts.mkdir()
            target=tts/"new.txt";target.write_text(new_text,"utf8")
            server=SimpleNamespace(service=service,library=shelf,local_speech=SimpleNamespace(directory=tts),
                                  origins_lock=threading.Lock(),origins_progress={})
            payload=dict(old_book_id="bk_"+old,old_md5=old,new_book_id="bk_"+new,new_md5=new,
                         new_file=str(target),deletions=[dict(chapter=0,sentence=1)])
            from reader_app.server import write_json_file as original_write
            def interrupted(path, data, *args,**kwargs):
                if path==shelf.books_file:
                    raise OSError("simulated reader publication failure")
                return original_write(path,data,*args,**kwargs)
            with patch("reader_app.server.write_json_file",side_effect=interrupted):
                pending=commit(server,payload)
            self.assertEqual(pending["status"],"sync_pending")
            self.assertEqual(_identity(service.download_info(key,"original")[0]),old)
            self.assertEqual(shelf.resolve_user_path(shelf.get_book_raw(r)["book_path"]),old_path)
            self.assertEqual(shelf.book_bytes(shelf.get_book_raw(r)),old_bytes)
            # Simulate reader SQLite commit failure after crawler commit.
            # Retry must reconcile the exact journal IDs without text snapshots.
            from contextlib import contextmanager
            original_connection=shelf.connection
            @contextmanager
            def failed_reader_commit():
                with original_connection() as conn:
                    yield conn
                    if conn.in_transaction:
                        raise OSError("simulated reader SQLite commit failure")
            with patch.object(shelf,"connection",failed_reader_commit):
                pending=commit(server,payload)
            self.assertEqual(pending["status"],"sync_pending")
            self.assertEqual(_identity(service.download_info(key,"original")[0]),new)
            self.assertEqual(shelf.book_bytes(shelf.get_book_raw(r)),old_bytes)
            result=commit(server,payload)
            self.assertEqual(result["status"],"done",result)
            self.assertEqual(result["reader_updated"],[r])
            self.assertEqual(result["crawler_updated"],[key])
            self.assertEqual(_identity(service.download_info(key,"original")[0]),new)
            self.assertNotEqual(_identity(service.download_info(other,"original")[0]),new)
            new_path=shelf.resolve_user_path(shelf.get_book_raw(r)["book_path"])
            self.assertEqual(new_path,old_path)
            self.assertFalse(old_path.exists())
            self.assertEqual(_identity(shelf.book_bytes(shelf.get_book_raw(r)).decode("utf8")),new)
            self.assertEqual(list(shelf.books_dir.glob("*.txt")),[])
            marks={x["id"]:x for x in shelf.list_bookmarks("lib:"+r)["bookmarks"]}
            self.assertEqual(marks["keep"]["sentence"],1)
            self.assertEqual(marks["delete"]["sentence"],1)
            self.assertTrue(marks["delete"]["revision_deleted_anchor"])
            self.assertEqual(marks["delete"]["text"],"删句。")
            self.assertEqual(commit(server,payload),result)
            history=root/"local-revisions"/f"{old}-{new}"
            self.assertEqual([p.name for p in history.iterdir()],["journal.json"])

    def test_authenticated_loopback_and_worker_token(self):
        from ebook_crawler.config import Settings
        from ebook_crawler.service import LibraryService
        from ebook_crawler.server import AdminServer,AdminHandler
        from ebook_crawler.local_revision import request_commit,_identity
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            service=LibraryService(Settings(data_dir=root,web_dir=root),start_workers=False)
            server=AdminServer(("127.0.0.1",0),AdminHandler,service,root)
            thread=threading.Thread(target=server.serve_forever,daemon=True)
            thread.start()
            try:
                old_text="第一章 正文\n\n甲。乙。"
                snap=service.canonical_import(old_text,"测试",source="migration")
                key=snap["work_id"]
                new_text=snap["text"].replace("乙。","")
                old,new=snap["book_md5"],_identity(new_text)
                server.library.ensure_canonical_views()
                server.library.merge_bookmarks(dict(book_id=key,bookmarks=[dict(id="x",chapter=0,sentence=1,text="乙。")]))
                port=server.server_address[1]
                conn=http.client.HTTPConnection("127.0.0.1",port,timeout=5)
                conn.request("POST","/api/local-revision/commit",b"{}",{"Content-Type":"application/json"})
                response=conn.getresponse();response.read()
                self.assertEqual(response.status,403)
                conn.close()
                with patch.dict("os.environ",EBOOK_LOCAL_REVISION_TOKEN=server.local_speech.revision_token,
                                EBOOK_LOCAL_REVISION_PORT=str(port)):
                    from reader_app.bookid import book_id_from_md5
                    result=request_commit(snap["book_id"],old,book_id_from_md5(new),new,None,work_id=key,
                                          deletions=[dict(chapter=0,sentence=1)])
                    again=request_commit(snap["book_id"],old,book_id_from_md5(new),new,None,work_id=key,
                                          deletions=[dict(chapter=0,sentence=1)])
                    self.assertEqual(result,again)
                self.assertEqual(result["status"],"done",result)
                self.assertEqual(service.canonical_snapshot(key)["book_md5"],new)
                self.assertEqual(server.library.book_content_identity(server.library.get_book_raw(key))["book_md5"],new)
                self.assertEqual(list(server.library.books_dir.glob("*.txt")),[])
                # Verify actual child-launch environment without spawning a model.
                fake=SimpleNamespace(poll=lambda:None)
                with patch("reader_app.worker.subprocess.Popen",return_value=fake) as spawn:
                    server.local_speech.control("start")
                    env=spawn.call_args.kwargs["env"]
                    self.assertEqual(env["EBOOK_LOCAL_REVISION_TOKEN"],server.local_speech.revision_token)
                    self.assertEqual(env["EBOOK_LOCAL_REVISION_PORT"],str(port))
                    server.local_speech.process=None
            finally:
                server.shutdown();server.server_close();thread.join(timeout=2);service.shutdown()