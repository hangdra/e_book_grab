import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch
import requests
from ebook_crawler.config import Settings
from ebook_crawler.service import LibraryService
from ebook_crawler.server import AdminHandler,AdminServer


class FakeWorker(BaseHTTPRequestHandler):
    def log_message(self,*a):pass
    def send(self,value,status=200):
        data=json.dumps(value).encode()
        self.send_response(status);self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(data)));self.end_headers();self.wfile.write(data)
    def do_GET(self):
        path=urlsplit(self.path).path
        if path=="/api/v1/reader/pool-migration":
            return self.send({"books":list(self.server.rows.values()),"active_blocked":False})
        target=path.split("/")[5]
        row=self.server.rows[target]
        job=row.get("job")
        if job and job["status"]=="running" and not self.server.hold:
            job.update(status="completed",processed=1,converted=1,verified=1,removed_files=1,
                       removed_bytes=99,message="verified")
            row.update(legacy_chunks=0,eligible_chunks=0,has_legacy=False,can_start=False)
        self.send(row)
    def do_POST(self):
        path=urlsplit(self.path).path
        target=path.split("/")[5]
        row=self.server.rows[target]
        data=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if data["book_md5"]!=row["book_md5"]:return self.send({"detail":"mismatch"},409)
        if path.endswith("/stop"):
            row["job"].update(status="stopped")
            self.server.stops.append(target)
        else:
            if data.get("remove_originals") is not True:return self.send({"detail":"confirm"},400)
            self.server.starts.append(target)
            row.update(can_start=False,job=dict(id="job-"+target,status="running",total=1,processed=0,
                  converted=0,verified=0,removed_files=0,removed_bytes=0,errors=[]))
        self.send(row)


class GatewayTests(unittest.TestCase):
    def wait(self,pred,seconds=6):
        end=time.monotonic()+seconds
        while time.monotonic()<end:
            val=pred()
            if val:return val
            time.sleep(.05)
        self.fail("migration timeout")

    def test_authority_multiple_targets_and_stop(self):
        with tempfile.TemporaryDirectory(prefix="manage-migration-") as tmp:
            root=Path(tmp)
            svc=LibraryService(Settings(data_dir=root,web_dir=root),start_workers=False)
            admin=AdminServer(("127.0.0.1",0),AdminHandler,svc,root)
            worker=ThreadingHTTPServer(("127.0.0.1",0),FakeWorker)
            worker.rows={};worker.starts=[];worker.stops=[];worker.hold=False
            threads=[threading.Thread(target=x.serve_forever,daemon=True) for x in (admin,worker)]
            for t in threads:t.start()
            try:
                snap=svc.canonical_import("第一章 测试\n  甲句。乙句。\n","测试",source="migration")
                work=snap["work_id"];cid=snap["book_id"];digest=snap["book_md5"]
                old="bk_"+digest
                def row(rid,storage,work_id=work,md5=digest):
                    return dict(book_id=rid,book_md5=md5,work_id=work_id,storage_key=storage,
                        legacy_chunks=1,legacy_bytes=99,eligible_chunks=1,blocked_chunks=0,
                        has_legacy=True,can_start=True,active_blocked=False,blockers=[],job=None)
                worker.rows={cid:row(cid,"current"),old:row(old,"history"),
                             "bk_alias_other":row("bk_alias_other","history"),
                             "bk_wrong_work":row("bk_wrong_work","wrong",work_id="unrelated"),
                             "bk_wrong_md5":row("bk_wrong_md5","wrong2",md5="f"*32)}
                base=f"http://127.0.0.1:{admin.server_port}"
                url=base+"/api/library/books/"+work+"/audio-migration"
                with patch.object(admin.local_speech,"proxy_target",return_value=("127.0.0.1",worker.server_port)):
                    state=requests.get(base+"/api/library/audio-migration",timeout=5).json()["books"][0]
                    self.assertEqual(state["old_count"],2,state)
                    self.assertEqual(len(state["targets"]),2)
                    self.assertTrue(state["eligible"])
                    body=dict(book_id=cid,current_book_id=cid,book_md5=digest,remove_originals=True)
                    self.assertEqual(requests.post(url,json=dict(body,remove_originals=False),timeout=5).status_code,400)
                    self.assertEqual(requests.post(url,json=dict(body,current_book_id="stale"),timeout=5).status_code,409)
                    self.assertEqual(requests.post(url,json=dict(body,book_id="bk_wrong_work"),timeout=5).status_code,409)
                    self.assertEqual(requests.post(base+"/api/v1/reader/books/"+cid+"/pool-migration",
                                                  json=body,timeout=5).status_code,403)
                    r=requests.post(url,json=body,timeout=5)
                    self.assertEqual(r.status_code,200,r.text)
                    job=r.json()["job"]
                    self.assertEqual(job["target_total"],2)
                    self.assertEqual(job["total"],2)
                    result=self.wait(lambda: (lambda x:x if x["job"]["status"]=="completed" else None)(
                        requests.get(url,timeout=5).json()))
                    self.assertEqual(worker.starts,[cid,old])
                    self.assertEqual(result["job"]["target_done"],2)
                    self.assertEqual(result["job"]["removed_files"],2)
                    self.assertEqual(result["old_count"],0)
                    # New old fixture and stop entire user-confirmed chain.
                    worker.rows={cid:row(cid,"current"),old:row(old,"history")}
                    worker.hold=True;worker.starts.clear()
                    r=requests.post(url,json=body,timeout=5)
                    self.assertEqual(r.status_code,200,r.text)
                    job=r.json()["job"]
                    self.assertEqual(requests.delete(url,params={"job_id":"wrong"},timeout=5).status_code,409)
                    self.assertTrue(requests.delete(url,params={"job_id":job["id"]},timeout=5).ok)
                    result=self.wait(lambda: (lambda x:x if x["job"]["status"]=="stopped" else None)(
                        requests.get(url,timeout=5).json()))
                    self.assertEqual(worker.starts,[cid])
                    self.assertEqual(worker.stops,[cid])
                    self.assertEqual(result["old_count"],2)
                    self.assertFalse(result["job"]["removed_files"])
                    self.assertFalse(list((root/"reader"/"books").glob("*.txt")))
            finally:
                admin.shutdown();admin.server_close()
                worker.shutdown();worker.server_close()
                for t in threads:t.join(timeout=2)
                svc.shutdown()

    def test_real_worker_opus_migration_via_manage(self):
        import socket
        import uvicorn
        from fastapi import FastAPI
        from novel_tts.api.reader import router
        from tests.test_pool_migration_apply import MigrationApplyTests
        fixture=MigrationApplyTests("test_actual_opus_precise_geometry_published_before_delete")
        fixture.setUp()
        try:
            svc=LibraryService(Settings(data_dir=fixture.root/"authority",web_dir=fixture.root),start_workers=False)
            snap=svc.canonical_import("第一章 测试\n    "+"".join(fixture.sentences)+"\n","真实Opus夹具",source="migration")
            self.assertEqual(snap["book_md5"],fixture.digest)
            fixture.lib.register(fixture.key,"old fixture",[dict(index=0,title="test",sentences=fixture.sentences)],
                                 total=1,work_id=snap["work_id"])
            fixture.meta=fixture.lib._read_book(fixture.key)
            ap,mp,sp,old=fixture.make_chunk()
            app=FastAPI();app.include_router(router)
            sock=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
            sock.bind(("127.0.0.1",0));port=sock.getsockname()[1]
            config=uvicorn.Config(app,host="127.0.0.1",port=port,log_level="error",lifespan="off")
            worker=uvicorn.Server(config)
            worker_thread=threading.Thread(target=lambda:worker.run(sockets=[sock]),daemon=True)
            admin=AdminServer(("127.0.0.1",0),AdminHandler,svc,fixture.root/"authority")
            admin_thread=threading.Thread(target=admin.serve_forever,daemon=True)
            worker_thread.start();admin_thread.start()
            try:
                self.wait(lambda:worker.started)
                with patch.object(admin.local_speech,"proxy_target",return_value=("127.0.0.1",port)):
                    base=f"http://127.0.0.1:{admin.server_port}"
                    url=base+"/api/library/books/"+snap["work_id"]+"/audio-migration"
                    status=requests.get(base+"/api/library/audio-migration",timeout=8).json()["books"][0]
                    self.assertTrue(status["eligible"],status)
                    self.assertEqual(status["old_count"],1)
                    body=dict(book_id=status["target_book_id"],current_book_id=snap["book_id"],
                              book_md5=snap["book_md5"],remove_originals=True)
                    started=requests.post(url,json=body,timeout=8)
                    self.assertEqual(started.status_code,200,started.text)
                    result=self.wait(lambda:(lambda x:x if x["job"]["status"] not in ("running","stopping") else None)(
                                 requests.get(url,timeout=8).json()),seconds=15)
                    self.assertEqual(result["job"]["status"],"completed",result)
                    self.assertEqual(result["job"]["verified"],1)
                    self.assertEqual(result["job"]["removed_files"],1)
                    self.assertEqual(result["old_count"],0)
                    self.assertFalse(ap.exists())
                    manifest=json.loads(mp.read_text(encoding="utf8"))
                    self.assertTrue(fixture.pc.valid(manifest))
                    self.assertEqual(manifest["segments"],old["segments"])
                    self.assertEqual(manifest["duration_ms"],old["duration_ms"])
                    self.assertEqual(len(fixture.pool().read(manifest["pool"])),manifest["pool"]["count"])
                    self.assertEqual(svc.canonical_snapshot(snap["work_id"])["book_md5"],snap["book_md5"])
            finally:
                admin.shutdown();admin.server_close();admin_thread.join(timeout=3)
                worker.should_exit=True;worker_thread.join(timeout=5);sock.close()
                svc.shutdown()
        finally:
            fixture.doCleanups()

if __name__=="__main__":unittest.main()
