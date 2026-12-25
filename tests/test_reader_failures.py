"""CPU isolated reader failure continuation, persistence and API tests."""
import os
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


class ReaderFailureTests(unittest.TestCase):
    def setUp(self):
        self.tmp=self.enterContext(tempfile.TemporaryDirectory())
        self.root=Path(self.tmp)
        self.enterContext(patch.dict(os.environ, NOVEL_TTS_DATA_DIR=self.tmp,
                                     NOVEL_TTS_CACHE_DIR=self.tmp+"/cache", NOVEL_TTS_SENTENCE_VARIANTS="0"))
        self.enterContext(patch.object(sys,"path",[str(Path(__file__).resolve().parents[1]/"synthesis"/"src"),*sys.path]))
        from novel_tts.services import library,synth
        self.lib,self.synth=library,synth

    def context(self,book,rows,tasks):
        chapter={"index":0,"title":"测试第一章","sentences":rows,"hash":self.lib._hash_sentences(rows)}
        meta={"name":"测试书 "+book,"chapters":{"0":chapter},"chunk_sentences":2}
        pending=[text for _ch,c in tasks for text in rows[c*2:c*2+2]]
        count=len(pending);chars=sum(map(len,pending))
        job=dict(status="running",task_id="job-"+book,book_id=book,variant_id="variant",
                pending_chars=chars,pending_sentences=count,total_chars=sum(map(len,rows)),
                total_sentences=len(rows),total=len(tasks),done=0,synth_done=0,
                task_chars_done=0,task_sentences_done=0,auto_markup=False,
                sample_rate=24000,stop_event=threading.Event())
        return dict(book_id=book,variant="variant",meta=meta,tasks=tasks,chunk_sentences=2,
                    job=job,partial_dir=self.root/book/"partial",partial_chunks=set(),partial_stats={},
                    ready_chapters=set())

    def test_two_books_continue_resume_and_resolve(self):
        import numpy as np
        from novel_tts import engines
        synth,lib=self.synth,self.lib
        captured=[];published=[];fail=[True];fail_texts={"甲失败。"}
        def generate(jobs,**kwargs):
            captured.extend(t for t,_ in jobs)
            return [np.ones(1000,dtype=np.float32) for _ in jobs]
        engine=SimpleNamespace(name="mock",synthesize_batch=generate)
        def qc(w,sr,text):
            ok=not (fail[0] and text in fail_texts)
            return synth.quality.QualityReport(ok=ok,issues=[] if ok else ["duration_too_long"])
        def save(book,variant,meta,chapter,chunk,first,sentences,result,*args,**kw):
            published.append((book,chapter,chunk,list(sentences)))
            self.assertEqual(len(result.segments),len(sentences))
            dest=self.root/book/f"{chapter}-{chunk}.complete"
            dest.parent.mkdir(parents=True,exist_ok=True)
            import json
            recipe=result.pool_recipe
            self.assertIsNotNone(recipe)
            shared=lib.pool_corpus.prepare(result,dest,recipe["format"],recipe["bitrate"])
            dest.write_text(json.dumps(shared),encoding="utf8")
            lib.pool_corpus.release_checkpoint(shared["pending_checkpoint"])
            return {"bytes":shared["logical_bytes"]}
        for obj,key,value in [(engines,"get_engine",engine),(synth,"_engine_for",engine),
                              (lib.estimate_service,"ensure_calibration",None),(lib.estimate_service,"record_manifest",None),
                              (lib,"_previous_audio",None),(lib,"locate",self.root),(lib,"_save_job",None),
                              (lib,"_reader_window_chars",8),(lib,"_chapter_status",{"ready":False}),
                              (synth.quality,"seed_retries",0),(synth.quality,"slow_retries",0),
                              (synth.quality,"record_failed_audio",None)]:
            self.enterContext(patch.object(obj,key,return_value=value))
        self.enterContext(patch.object(lib,"settings",replace(lib.settings,reader_use_cache=True)))
        self.enterContext(patch.object(lib,"_save_chunk",side_effect=save))
        self.enterContext(patch.object(synth.quality,"check_audio",side_effect=qc))
        a=self.context("book_a",["甲失败。","乙正常。","丙后续。"],[(0,0),(0,1)])
        b=self.context("book_b",["丁正常。"],[(0,0)])
        voice=synth.VoiceAsset("test","test","preset")
        batch={"id":"batch-first","status":"running","items":[dict(book_id=c["book_id"],status="pending") for c in (a,b)]}
        lib._run_batch(batch,threading.Event(),[a,b],voice,1.0,"mock",{})
        public=lib._public_batch(batch)
        self.assertEqual(public["status"],"completed_with_failures")
        self.assertEqual(public["failure_count"],1)
        self.assertEqual(public["done_books"],1)
        self.assertEqual(public["completed_books"],2)
        self.assertLess(public["percent"],100)
        import json
        persisted=json.loads(lib._batch_file().read_text(encoding="utf8"))
        self.assertEqual(persisted["status"],"completed_with_failures")
        self.assertNotIn("failure_details",str(persisted))
        self.assertEqual(a["job"]["status"],"completed_with_failures")
        self.assertEqual(b["job"]["status"],"done")
        self.assertEqual(a["job"]["done"],1)
        self.assertNotIn("failure_details",lib._public_job(a["job"]))
        self.assertEqual([(x[0],x[2]) for x in published],[("book_a",1),("book_b",0)])
        self.assertFalse(lib.partials.part_path(a["partial_dir"],0,0).exists())
        pending=lib.pool_corpus.checkpoint_scope(a["partial_dir"])
        self.assertEqual([(p["chapter"],p["chunk"],p["refs"]) for p in pending],[(0,0,1)])
        old=lib.list_failures(task_id="batch-first")
        self.assertEqual(old["total"],1)
        row=old["items"][0]
        self.assertEqual((row["book_id"],row["book_name"],row["chapter"],row["chapter_title"],row["chunk"],row["sentence_index"],row["part_index"],row["raw_text"]),
                         ("book_a","测试书 book_a",0,"测试第一章",0,0,0,"甲失败。"))
        # Another task/context sees the persistent failure, and resumes only missing audio.
        fail[0]=False;captured.clear()
        a2=self.context("book_a",["甲失败。","乙正常。","丙后续。"],[(0,0)])
        lib._run_contexts([a2],voice,1.0,"mock",{},batch={"id":"batch-second","status":"running"})
        self.assertEqual(a2["job"]["status"],"done")
        self.assertEqual(captured,["甲失败。"])
        self.assertEqual(lib.list_failures()["total"],0)
        repaired=lib.list_failures(status="resolved",book_id="book_a")["items"][0]
        self.assertEqual(repaired["id"],row["id"])
        self.assertTrue(repaired["resolved_at"])
        self.assertFalse(lib.partials.part_path(a2["partial_dir"],0,0).is_file())
        self.assertEqual(lib.pool_corpus.checkpoint_scope(a2["partial_dir"]),[])
        # A real systemic engine exception must remain a failed/interrupted task,
        # not a skipped QC occurrence or false success.
        c=self.context("book_c",["系统故障测试。"],[(0,0)])
        bad={"id":"batch-system","status":"running","items":[dict(book_id="book_c",status="pending")]}
        with patch.object(synth,"synthesize_groups_streaming",side_effect=MemoryError("simulated engine OOM")):
            lib._run_batch(bad,threading.Event(),[c],voice,1.0,"mock",{})
        self.assertEqual(c["job"]["status"],"error")
        self.assertEqual(bad["status"],"error")
        self.assertIn("MemoryError",bad["shared_error"])
        self.assertEqual(lib.list_failures(book_id="book_c")["total"],0)
        # Exact selected-part retry leaves the other failure unsynthesized.
        fail[0]=True;fail_texts.add("乙失败。");captured.clear()
        d=self.context("book_d",["甲失败。","乙失败。"],[(0,0)])
        lib._run_contexts([d],voice,1.0,"mock",{},batch={"id":"batch-two-fails","status":"running"})
        rows=lib.list_failures(book_id="book_d")["items"]
        self.assertEqual(len(rows),2)
        lhs=next(r for r in rows if r["sentence_index"]==0)
        rhs=next(r for r in rows if r["sentence_index"]==1)
        fail[0]=False;captured.clear()
        d1=self.context("book_d",["甲失败。","乙失败。"],[(0,0)])
        d1["retry_selection"]={(0,0):[lhs]}
        lib._run_contexts([d1],voice,1.0,"mock",{},batch={"id":"batch-select-one","status":"running"})
        self.assertEqual(captured,["甲失败。"])
        self.assertEqual(d1["job"]["status"],"completed_with_failures")
        self.assertEqual(lib.list_failures(book_id="book_d")["items"][0]["id"],rhs["id"])
        self.assertFalse((self.root/"book_d"/"0-0.complete").exists())
        captured.clear()
        d2=self.context("book_d",["甲失败。","乙失败。"],[(0,0)])
        d2["retry_selection"]={(0,0):[rhs]}
        lib._run_contexts([d2],voice,1.0,"mock",{},batch={"id":"batch-select-two","status":"running"})
        self.assertEqual(captured,["乙失败。"])
        self.assertEqual(d2["job"]["status"],"done")
        self.assertEqual(lib.list_failures(book_id="book_d")["total"],0)
        self.assertTrue((self.root/"book_d"/"0-0.complete").is_file())

    def test_deferred_hard_retry_order_stop_resume_and_budget(self):
        import numpy as np
        from novel_tts import engines
        from novel_tts.services import failure_store
        synth,lib=self.synth,self.lib
        captured=[]
        fail={"bad one.":2,"bad two.":99}
        stop=threading.Event()
        stop_after_first=[True]
        def generate(jobs,**kwargs):
            for text,_ in jobs:
                captured.append(text)
            if stop_after_first[0] and any("bad one" in text for text,_ in jobs):
                stop.set()
            return [np.ones(1000,dtype=np.float32) for _ in jobs]
        engine=SimpleNamespace(name="mock",synthesize_batch=generate)
        def qc(w,sr,text):
            n=fail.get(text,0)
            if n: fail[text]=n-1
            return synth.quality.QualityReport(ok=not n,issues=["duration_too_long"] if n else [])
        def save(book,variant,meta,chapter,chunk,first,sentences,result,*args,**kw):
            dest=self.root/book/f"{chapter}-{chunk}.complete"
            dest.parent.mkdir(parents=True,exist_ok=True)
            import json
            recipe=result.pool_recipe
            shared=lib.pool_corpus.prepare(result,dest,recipe["format"],recipe["bitrate"])
            dest.write_text(json.dumps(shared),encoding="utf8")
            lib.pool_corpus.release_checkpoint(shared["pending_checkpoint"])
            return {"bytes":shared["logical_bytes"]}
        for obj,key,value in [(engines,"get_engine",engine),(synth,"_engine_for",engine),
                              (lib.estimate_service,"ensure_calibration",None),(lib.estimate_service,"record_manifest",None),
                              (lib,"_previous_audio",None),(lib,"locate",self.root),(lib,"_save_job",None),
                              (lib,"_reader_window_chars",8),(lib,"_chapter_status",{"ready":False}),
                              (synth.quality,"seed_retries",2),(synth.quality,"slow_retries",0),
                              (synth.quality,"record_failed_audio",None)]:
            self.enterContext(patch.object(obj,key,return_value=value))
        self.enterContext(patch.object(lib,"settings",replace(lib.settings,reader_use_cache=True)))
        self.enterContext(patch.object(lib,"_save_chunk",side_effect=save))
        self.enterContext(patch.object(synth.quality,"check_audio",side_effect=qc))
        def contexts():
            a=self.context("book_a",["bad one.","good one.","good later."],[(0,0),(0,1)])
            b=self.context("book_b",["bad two.","good two."],[(0,0)])
            for c in (a,b): c["job"]["sampling"]={"seed":42}
            return a,b
        voice=synth.VoiceAsset("test","test","preset")
        a,b=contexts()
        batch={"id":"deferred-stop","status":"running"}
        lib._run_contexts([a,b],voice,1.0,"mock",{},batch=batch,extra_stop_event=stop)
        actual=failure_store.RetryFailures(lib._failure_file())
        self.assertEqual(len(actual.rows),1)
        self.assertEqual(next(iter(actual.rows.values()))["seeds"],[42])
        self.assertEqual(lib.list_failures()["total"],0)
        self.assertEqual(batch["retry_pending"],1)
        first_calls=list(captured)
        stop.clear();stop_after_first[0]=False;captured.clear()
        a,b=contexts()
        batch={"id":"deferred-resume","status":"running"}
        lib._run_contexts([a,b],voice,1.0,"mock",{},batch=batch)
        # New text in both books precedes retries. Only failed occurrences
        # repeat; old successful checkpoint is never regenerated.
        self.assertEqual(sum("good one" in t for t in first_calls+captured),1)
        self.assertLess(max(i for i,t in enumerate(captured) if "good" in t),
                        min(i for i,t in enumerate(captured) if "bad one" in t))
        self.assertEqual(sum("bad one" in t for t in first_calls+captured),3)
        self.assertEqual(sum("bad two" in t for t in captured),3)
        self.assertEqual(batch["retry_attempted"],4)
        self.assertEqual(batch["retry_pending"],0)
        self.assertEqual(batch["retry_phase"],"idle")
        rows=lib.list_failures()["items"]
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["attempts"],3)
        self.assertEqual(rows[0]["retry_count"],2)
        self.assertEqual(a["job"]["status"],"done")
        self.assertEqual(b["job"]["status"],"completed_with_failures")
        self.assertEqual(len(failure_store.RetryFailures(lib._failure_file()).rows),0)

    def test_deferred_terminal_transfer_is_atomic_and_replay_safe(self):
        import sqlite3
        from contextlib import closing
        from novel_tts.services import failure_store
        path=self.root/"failures.sqlite3"
        queue=failure_store.RetryFailures(path)
        key=queue.key(self.root/"book",(0,0),"group","config",(0,0),"part")
        payload={"seeds":[42,43,44],"budget":2,"issues":["generation_cap"],"metrics":{}}
        queue.put_many({key:payload})
        row=dict(book_id="book",variant_id="voice",chapter=0,chunk=0,
                 sentence_index=0,part_index=0,raw_text="bad.",text="bad.",
                 reason="generation_cap",attempts=3,retry_count=2)
        # Simulate failure just after terminal INSERT but before pending DELETE.
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TRIGGER crash_after_terminal BEFORE DELETE ON retry_failures
                          BEGIN SELECT RAISE(ABORT,'simulated crash'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            failure_store.record(path,row,retry_identity=key)
        self.assertEqual(failure_store.query(path)["total"],0)
        self.assertIn(key,failure_store.RetryFailures(path).rows)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DROP TRIGGER crash_after_terminal")
        ident=failure_store.record(path,row,retry_identity=key)
        self.assertNotIn(key,failure_store.RetryFailures(path).rows)
        self.assertEqual(failure_store.record(path,row,retry_identity=key),ident)
        terminal=failure_store.query(path)["items"][0]
        self.assertEqual((terminal["attempts"],terminal["retry_count"],terminal["occurrences"]),(3,2,1))
        # Explicit new manual failure is still a real separate occurrence.
        self.assertEqual(failure_store.record(path,row),ident)
        self.assertEqual(failure_store.query(path)["items"][0]["occurrences"],2)

    def test_confirmed_delete_creates_new_revision_without_touching_original(self):
        lib=self.lib
        self.enterContext(patch.object(lib,"_INDEX",None))
        self.enterContext(patch.object(lib,"_BOOK_CACHE",{}))
        text="第一章 测试\n　重复句。\n　混用‘引号’和“你好？”\n　重复句。\n　保留甲。\n\n第二章 测试\n　删除乙。\n　保留乙。\n"
        old=lib.import_text_book("original.txt",text.encode("utf8"),name="测试修订")
        key=old["book_id"]
        meta=lib._read_book(key)
        self.assertEqual(meta["chapters"]["0"]["sentences"].count("重复句。"),2)
        a=meta["chapters"]["0"]["sentences"].index("重复句。")
        b=meta["chapters"]["1"]["sentences"].index("删除乙。")
        ctx=dict(book_id=key,variant="variant",meta=meta,job={"task_id":"job-edit"})
        ids=[]
        for ch,idx,part in [(0,a,0),(0,a,1),(1,b,0)]:
            chapter=meta["chapters"][str(ch)]
            lib._record_group_failure((ctx,ch,0,0,chapter["sentences"],chapter),
                                      dict(sentence_index=idx,part_index=part,text=chapter["sentences"][idx],
                                           reason="duration_too_long",attempts=2),"batch-edit")
        ids=[i["id"] for i in lib.list_failures(book_id=key)["items"]]
        preview=lib.preview_failure_delete(ids)
        self.assertEqual(len(preview["items"]),3)
        self.assertEqual(preview["books"][0]["deleted_sentences"],2)
        # External source edits invalidate the pending confirmation; no new file
        # is created and the old canonical metadata is not changed.
        source=Path(meta["source"]["path"])
        source.write_bytes(text.encode("utf8")+b"changed")
        with self.assertRaises(RuntimeError):
            lib.apply_failure_delete(ids,preview["token"])
        source.write_bytes(text.encode("utf8"))
        preview=lib.preview_failure_delete(ids)
        with self.assertRaises(RuntimeError):
            lib.apply_failure_delete(ids[:-1],preview["token"])
        preview=lib.preview_failure_delete(ids)
        calls=[]
        def done(request):
            calls.append(request)
            return dict(status="done",reader_updated=["reader"],crawler_updated=["crawl"])
        with patch.object(lib,"_request_local_revision",side_effect=done):
            result=lib.apply_failure_delete(ids,preview["token"])
        self.assertTrue(all(i["status"]=="resolved" for i in result["items"]),result)
        self.assertEqual(calls[0]["deletions"],[{"chapter":0,"sentence":a},{"chapter":1,"sentence":b}])
        self.assertEqual(calls[0]["old_book_id"],key)
        self.assertTrue(Path(calls[0]["new_file"]).is_file())
        new_id=result["books"][0]["new_book_id"]
        modified=lib._read_book(new_id)
        self.assertNotEqual(new_id,key)
        self.assertEqual(modified["chapters"]["0"]["sentences"].count("重复句。"),1)
        self.assertNotIn("删除乙。",modified["chapters"]["1"]["sentences"])
        expected={k:[s for i,s in enumerate(v["sentences"]) if i not in ({a} if k=="0" else {b})] for k,v in meta["chapters"].items()}
        self.assertEqual({k:v["sentences"] for k,v in modified["chapters"].items()},expected)
        self.assertEqual(Path(meta["source"]["path"]).read_bytes(),text.encode("utf8"))
        self.assertEqual(lib.ebook_download(new_id)["md5"],result["books"][0]["new_md5"])
        self.assertEqual(lib.list_failures(status="resolved",book_id=key)["total"],3)
        with self.assertRaises(RuntimeError):
            lib.apply_failure_delete(ids,preview["token"])

    def test_pending_revision_sync_persists_and_retries_without_old_source(self):
        lib=self.lib
        self.enterContext(patch.object(lib,"_INDEX",None))
        self.enterContext(patch.object(lib,"_BOOK_CACHE",{}))
        raw="第一章 测试\n　删除句。\n　保留句。\n"
        old=lib.import_text_book("pending.txt",raw.encode("utf8"),name="待同步")
        key=old["book_id"];meta=lib._read_book(key)
        chapter=meta["chapters"]["0"]
        ctx=dict(book_id=key,variant="variant",meta=meta,job={})
        lib._record_group_failure((ctx,0,0,0,chapter["sentences"],chapter),
                                  dict(sentence_index=0,part_index=0,text=chapter["sentences"][0],
                                       reason="duration_too_long"),"batch-pending")
        ids=[r["id"] for r in lib.list_failures(book_id=key)["items"]]
        preview=lib.preview_failure_delete(ids)
        with patch.object(lib,"_request_local_revision",return_value=dict(status="sync_pending",error="simulated loopback timeout")) as first:
            result=lib.apply_failure_delete(ids,preview["token"])
        self.assertEqual(result["status"],"sync_pending")
        row=lib.list_failures(book_id=key)["items"][0]
        self.assertEqual(row["sync_status"],"sync_pending")
        self.assertEqual(row["sync_detail"]["error"],"simulated loopback timeout")
        self.assertEqual(row["status"],"unresolved")
        self.assertTrue(row["replacement_book_id"])
        self.assertNotEqual(row["replacement_book_id"],key)
        # A normal retry on the old historical edition must not erase the
        # confirmed pending migration association.
        lib._record_group_failure((ctx,0,0,0,chapter["sentences"],chapter),
                                  dict(sentence_index=0,part_index=0,text=chapter["sentences"][0],
                                       reason="duration_too_long"),"batch-again")
        repeat=lib.list_failures(book_id=key)["items"][0]
        self.assertEqual(repeat["sync_id"],row["sync_id"])
        self.assertEqual(repeat["replacement_book_id"],row["replacement_book_id"])
        with self.assertRaises(RuntimeError):
            lib.preview_failure_delete(ids)
        # Local references may have changed before an interrupted commit. The
        # confirmed durable request, not a new editable snapshot, is retried.
        Path(meta["source"]["path"]).write_bytes(b"simulated external revision")
        lib.failure_store.resolve_chunk(lib._failure_file(),key,"variant",0,0,chapter["sentences"])
        self.assertEqual(lib.list_failures(book_id=key)["total"],1)
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from novel_tts.api.reader import router
        app=FastAPI();app.include_router(router)
        with patch.object(lib,"_request_local_revision",return_value=dict(status="done",reader_updated=["reader"],crawler_updated=[])) as retry:
            with TestClient(app) as client:
                response=client.post("/api/v1/reader/batch/failures/delete/sync",json={"ids":ids})
                self.assertEqual(response.status_code,200,response.text)
                self.assertEqual(response.json()["status"],"resolved")
        self.assertEqual(first.call_args.args[0],retry.call_args.args[0])
        self.assertEqual(lib.list_failures(book_id=key)["total"],0)
        self.assertEqual(lib.list_failures(status="resolved",book_id=key)["items"][0]["sync_status"],"done")

    def test_retry_api_builds_only_selected_chunk(self):
        lib=self.lib
        for k,v in (("_INDEX",None),("_BOOK_CACHE",{}),("_JOBS",{}),("_BATCH",None),("_BATCH_LOADED",True),("_BATCH_STOP",None)):
            self.enterContext(patch.object(lib,k,v))
        raw="第一章 测试\n　甲句。\n　乙句。\n　丙句。\n\n第二章 测试\n　丁句。\n　戊句。\n　己句。\n"
        old=lib.import_text_book("selection.txt",raw.encode("utf8"),name="选择测试")
        key=old["book_id"]
        meta=lib._read_book(key);meta["chunk_sentences"]=2;lib._write_book(key,meta)
        voice=self.synth.VoiceAsset("test","test","preset")
        lib._prepare_book_job(key,[0,1],voice,1.0,False,"mock",lib.reader_profile())
        lib._JOBS[key]["status"]="done"
        variant=lib.variant_id_for(voice.voice_id,1.0)
        ctx=dict(book_id=key,variant=variant,meta=meta,job={})
        chapter=meta["chapters"]["1"]
        lib._record_group_failure((ctx,1,1,2,[chapter["sentences"][2]],chapter),
                                  dict(sentence_index=0,part_index=0,text=chapter["sentences"][2],
                                       reason="duration_too_long",attempts=1),"batch-select")
        ids=[r["id"] for r in lib.list_failures(book_id=key)["items"]]
        launch=[]
        class FakeThread:
            def __init__(self,**kw): launch.append(kw)
            def start(self):pass
        with patch.object(lib.voice_service,"resolve",return_value=voice),patch.object(lib.threading,"Thread",FakeThread):
            try:
                out=lib.retry_failures(ids)
                self.assertEqual(out["selected_count"],1)
                self.assertEqual(out["affected_chunks"],1)
                c=launch[0]["args"][2][0]
                self.assertEqual(c["tasks"],[(1,1)])
                self.assertEqual(c["job"]["pending_sentences"],1)
                self.assertEqual(c["retry_selection"][(1,1)][0]["sentence_index"],2)
            finally:
                lib.release_generation_slot()

    def test_pagination_and_http(self):
        lib=self.lib
        rows=["待验证原句。"]*120
        ctx=self.context("book_x",rows,[(0,0)])
        for i in range(120):
            lib._record_group_failure((ctx,0,i,i,[rows[i]],ctx["meta"]["chapters"]["0"]),
                                      dict(sentence_index=0,part_index=0,text=rows[i],reason="duration_too_long",attempts=2,retry_count=1),
                                      "batch-pages")
        self.assertEqual(lib.list_failures(limit=50)["total"],120)
        tail=lib.list_failures(offset=100,limit=50,task_id="batch-pages")
        self.assertEqual(len(tail["items"]),20)
        self.assertFalse(tail["has_more"])
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from novel_tts.api.reader import router
        app=FastAPI();app.include_router(router)
        with TestClient(app) as client:
            r=client.get("/api/v1/reader/batch/failures",params={"offset":20,"limit":10,"book_id":"book_x","task_id":"batch-pages"})
            self.assertEqual(r.status_code,200)
            data=r.json()
            self.assertEqual(data["total"],120)
            self.assertEqual(len(data["items"]),10)
            self.assertTrue(data["has_more"])
            self.assertEqual(data["items"][0]["attempts"],2)
            self.assertEqual(client.get("/api/v1/reader/batch/failures?status=bad").status_code,400)

if __name__=="__main__":
    unittest.main()

