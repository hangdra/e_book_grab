"""Unified quality listing and on-demand existing audio: isolated TEMP only."""
import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import numpy as np


class QualityIssueTests(unittest.TestCase):
    def setUp(self):
        self.temp=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ,NOVEL_TTS_DATA_DIR=str(self.temp/"tts"),
            NOVEL_TTS_CACHE_DIR=str(self.temp/"cache"),EBOOK_DATA_DIR=str(self.temp/"ebook"),NOVEL_TTS_TMP=str(self.temp),
            NOVEL_TTS_SHARED_POOL="1"))
        from novel_tts.services import library,quality_issues,pool_corpus,failure_store,identity,quality
        self.lib,self.q,self.pc,self.fs,self.ident,self.quality=library,quality_issues,pool_corpus,failure_store,identity,quality
        self.enterContext(patch.object(library,"_INDEX",None))
        for name in ("_STATS_CACHE","_SUMMARY_CACHE","_BOOK_CACHE","_VOICES_CACHE"):
            self.enterContext(patch.object(library,name,{}))
        self.variant=library.variant_id_for("testvoice",1.)
        self.lines=["First pending sentence.","Slow candidate sentence.","Final failed sentence.","Other chapter entry."]
        self.book="qualitybook"
        self.lib.register(self.book,"Quality Book",[dict(index=0,title="Chapter One",sentences=self.lines[:3]),
                          dict(index=1,title="Chapter Two",sentences=self.lines[3:])],total=2)
        voices=self.lib._empty_voices();voices["voices"][self.variant]=self.lib._variant_meta("testvoice","Test",1.,"mock",3);voices["default"]=self.variant
        self.lib._save_voices(self.book,voices)
        self.scope=self.lib._variant_dir(self.book,self.variant)/"partial"
        self.meta=self.lib._read_book(self.book)
        self.pcm=np.linspace(-.1,.1,960,dtype=np.float32)
        self.group_hash=self.lib._hash_sentences(self.lines[:3]);self.cp=self.pc.pending_chunk(self.scope,0,0,self.group_hash,"cfg",24000,"wav",0)
        self.soft=self.cp.put((1,0),"slow-key","reuse",0,self.pcm,seed=42,soft=dict(rate=1.3,budget=2))
        self.hard_store=self.fs.RetryFailures(self.lib._failure_file())
        self.hard_key=self.fs.RetryFailures.key(self.scope,(0,0),self.group_hash,"cfg",(0,0),"hard-key")
        self.log=self.quality.record_failed_audio(self.pcm,24000,"synthetic",reason="duration_too_long")
        self.hard_store.put_many({self.hard_key:dict(seeds=[42],budget=2,issues=["duration_too_long"],metrics={},failed_path=str(self.log))})
        self.final=self.fs.record(self.lib._failure_file(),self.terminal_row(self.lines[2],2,str(self.log)))
        self.batch=dict(id="batch-quality",items=[dict(book_id=self.book,variant_id=self.variant,chapters=[0])])
        self.enterContext(patch.object(self.lib,"_batch_record",return_value=self.batch))

    def terminal_row(self,text,index,failed_path):
        return dict(book_id=self.book,book_name="Quality Book",variant_id=self.variant,chapter=0,chapter_title="Chapter One",chunk=0,
          sentence_index=index,part_index=0,raw_text=text,text=text,reason="duration_too_long",message="actual failure",attempts=3,
          retry_count=2,failed_path=failed_path,task_id="job-quality",batch_id="batch-quality",detail={},
          book_revision=self.ident.book_md5(self.meta["chapters"]),chapter_revision=self.ident.chapter_md5(self.lines[:3]),
          sentence_md5=self.ident.sentence_md5(text))

    def test_unified_page_no_blob_counts_and_old_actions(self):
        original=self.q._db
        def guarded(*args,**kw):
            db=original(*args,**kw)
            if db is not None:
                db.set_authorizer(lambda action,table,column,*other:sqlite3.SQLITE_DENY if action==sqlite3.SQLITE_READ and column=="blob" else sqlite3.SQLITE_OK)
            return db
        with patch.object(self.q,"_db",side_effect=guarded):
            page=self.q.list_issues(self.lib,limit=2,task_id="batch-quality")
            self.assertEqual((page["total"],page["has_more"]),(3,True));self.assertEqual(page["counts"],dict(manual_approved=0,hard_pending=1,slow_pending=1,terminal=1))
            self.assertEqual([x["kind"] for x in page["items"]],["slow_pending","hard_pending"])
            for item,text,status in zip(page["items"],[self.lines[1],self.lines[0]],["pending_selection","pending_retry"]):
                self.assertEqual(item["raw_text"],text);self.assertEqual(item["status"],status)
                self.assertEqual(item["book_id"],self.book);self.assertEqual(item["chapter_title"],"Chapter One")
                self.assertFalse(item["actionable"]);self.assertTrue(item["audio_available"])
                self.assertNotIn("failed_path",item)
            tail=self.q.list_issues(self.lib,offset=2,limit=2,task_id="batch-quality")
            self.assertEqual([x["id"] for x in tail["items"]],[self.final]);self.assertTrue(tail["items"][0]["actionable"])
            only=self.q.list_issues(self.lib,kind="slow_pending",book_id=self.book);self.assertEqual(only["total"],1)
            self.assertEqual(self.q.list_issues(self.lib,status="resolved")["total"],0)
        self.assertEqual(self.lib.list_failures()["total"],1)
        for item in page["items"]:
            with self.assertRaises(ValueError):self.fs.fetch(self.lib._failure_file(),[item["id"]])

    def test_slow_threshold_history_and_exact_candidate_assessment(self):
        from novel_tts.services import synth
        with patch.dict(os.environ,NOVEL_TTS_QC_SLOW_SEC_PER_CHAR="0.4"):
            old=self.q.list_issues(self.lib,kind="slow_pending")["items"][0]
            self.assertEqual(old["detail"]["threshold_source"],"current_rule_reference")
            self.assertIn("历史阈值未记录",old["message"])
            text="春风吹过山川，林间云影流动，远处江水缓缓向东流去。"
            units=self.quality.spoken_units(text);piece=np.full(round(units*.44*24000),.1,np.float32)
            measured=synth._slow_rate(piece,text,24000);self.assertAlmostEqual(float(measured),.44,places=5)
            report=self.quality.check_audio(piece,24000,text,check_repetition=False,check_edges=False)
            assessment=synth._slow_assessment(measured,report)
            self.assertAlmostEqual(assessment["threshold_sec_per_char"],.4);self.assertAlmostEqual(assessment["delta_percent"],10.)
            cp=self.pc.pending_chunk(self.scope,1,0,self.lib._hash_sentences(self.lines[3:]),"recorded-cfg",24000,"wav",0)
            saved=cp.put((0,0),"rate-key","rate-reuse",0,piece,seed=42,soft=dict(rate=measured,budget=2,assessment=assessment))
            self.assertEqual(saved["soft_assessment"],assessment)
        # The subsequently changed runtime setting must not be presented as
        # the candidate's historical actual decision threshold.
        with patch.dict(os.environ,NOVEL_TTS_QC_SLOW_SEC_PER_CHAR="0.55"):
            row=next(x for x in self.q.list_issues(self.lib,kind="slow_pending")["items"] if x["chapter"]==1)
            self.assertEqual(row["detail"]["threshold_source"],"recorded")
            self.assertIn("≤ 0.400 秒/字",row["message"]);self.assertIn("0.040 秒/字（10.0%）",row["message"])
            self.assertIn("硬质检总时长",row["message"])
            # A better candidate updates actual assessment atomically; failed
            # or worse retries retain the old selected candidate and evidence.
            newer=dict(assessment,actual_sec_per_char=.42,delta_sec_per_char=.02,delta_percent=5.)
            rows,changed=cp.pool.advance_slow([dict(checkpoint=cp.info,ident=(0,0),meta=saved)],43,
                pcm=piece[:int(.42*units*24000)],rate=.42,assessment=newer)
            self.assertTrue(changed);self.assertEqual(rows[0]["soft_assessment"],newer)
            cp.pool.advance_slow([dict(checkpoint=cp.info,ident=(0,0),meta=rows[0])],44)
            self.assertEqual(cp.get_all()[(0,0)]["soft_assessment"],newer)
            cp.release()
            with closing(sqlite3.connect(cp.pool.db_path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM pending_slow_quality WHERE owner=?",(cp.info["owner"],)).fetchone()[0],0)

    def test_scope_filter_and_stale_location(self):
        other=self.pc.pending_chunk(self.scope,1,0,self.lib._hash_sentences(self.lines[3:]),"cfg",24000,"wav",0)
        other.put((0,0),"other-key","other",0,self.pcm,seed=42,soft=dict(rate=1.,budget=2))
        stale=self.pc.pending_chunk(self.scope,0,0,"old-group-hash","old-cfg",24000,"wav",0)
        stale.put((0,0),"stale-key","stale",0,self.pcm,seed=42,soft=dict(rate=1.,budget=2))
        task=self.q.list_issues(self.lib,kind="slow_pending",task_id="batch-quality")
        self.assertEqual(task["total"],2);self.assertFalse(any(x["chapter"]==1 for x in task["items"]))
        old=next(x for x in task["items"] if x["stale"]);self.assertEqual(old["raw_text"],"");self.assertIsNone(old["sentence_index"])
        all_scope=self.q.list_issues(self.lib,kind="slow_pending",book_id=self.book)
        self.assertEqual(all_scope["total"],3)
        self.assertEqual(self.q.list_issues(self.lib,kind="slow_pending",task_id="other-task")["total"],0)
        self.assertEqual(self.q.list_issues(self.lib,kind="slow_pending",book_id="foreignbook")["total"],0)

    def test_stale_hard_and_old_terminal_cannot_supersede_committed_soft_candidate(self):
        # Simulate a crash after accepted candidate commit but before the old
        # hard-failure row was removed. The unified view must not show both.
        stale_key=self.fs.RetryFailures.key(self.scope,(0,0),self.group_hash,"cfg",(1,0),"slow-key")
        self.hard_store.put_many({stale_key:dict(seeds=[42],budget=2,issues=["duration_too_long"],metrics={},failed_path="")})
        old=self.fs.record(self.lib._failure_file(),self.terminal_row(self.lines[1],1,""))
        page=self.q.list_issues(self.lib)
        self.assertEqual(page["counts"],dict(manual_approved=0,hard_pending=1,slow_pending=1,terminal=2))
        old_row=next(x for x in page["items"] if x["id"]==old)
        self.assertFalse(old_row["actionable"])
        with self.assertRaisesRegex(RuntimeError,"有效候选"):self.lib.preview_failure_delete([old])
        with self.assertRaisesRegex(RuntimeError,"有效候选"):self.lib.retry_failures([old])
        self.assertTrue(self.cp.get_all()[(1,0)]["soft_pending"])

    def test_async_capture_capacity_and_late_terminal_association(self):
        import threading,time
        from novel_tts.services.failure_audio import FailureAudioCapture
        capture=FailureAudioCapture(self.lib._failure_file());capture.max_items=1
        self.addCleanup(capture.close,2)
        gate=threading.Event();entered=threading.Event();real=capture._write
        def delayed(item):
            entered.set();self.assertTrue(gate.wait(3));real(item)
        self.addCleanup(gate.set)
        self.enterContext(patch.object(capture,"_write",side_effect=delayed))
        chain="a"*32;other="b"*32
        pending=self.fs.RetryFailures.key(self.scope,(0,0),self.group_hash,"cfg",(2,0),"new-failure")
        self.hard_store.put_many({pending:dict(seeds=[42],budget=0,issues=["duration_too_long"],metrics={},failed_path="",
                                             diagnostic_chain=chain,audio_capture_status="queued")})
        item,status=capture.prepare(self.pcm,24000,"actual rejected test PCM","duration_too_long")
        self.assertEqual(status,"queued");capture.submit(item,[(chain,1,42),(other,1,42)])
        self.assertTrue(entered.wait(2))
        tick=time.perf_counter();extra,reason=capture.prepare(self.pcm,24000,"other","duration_too_long")
        self.assertIsNone(extra);self.assertEqual(reason,"queue_skipped");self.assertLess(time.perf_counter()-tick,.1)
        # Actual hard failure is finalized while the nonblocking diagnostic
        # worker is delayed. The chain follows it, no duplicate PCM writes.
        terminal=self.fs.record(self.lib._failure_file(),self.terminal_row(self.lines[2],2,""),retry_identity=pending)
        before=next(x for x in self.q.list_issues(self.lib,kind="terminal")["items"] if x["id"]==terminal)
        self.assertFalse(before["audio_available"]);self.assertIn("待后台保存",before["audio_note"])
        gate.set();capture.close(2)
        after=next(x for x in self.q.list_issues(self.lib,kind="terminal")["items"] if x["id"]==terminal)
        self.assertTrue(after["audio_available"]);self.assertEqual(after["audio_attempt"],1)
        with closing(sqlite3.connect(self.lib._failure_file())) as db:
            saved=db.execute("SELECT chain,path,status FROM quality_audio ORDER BY chain").fetchall()
        self.assertEqual(len(saved),2);self.assertEqual(len({x[1] for x in saved}),1)
        self.assertEqual(capture.items,0);self.assertEqual(capture.bytes,0)
        blob,mime=self.q.preview_issue(self.lib,terminal);self.assertEqual(mime,"audio/wav");self.assertEqual(blob[:4],b"RIFF")
        # A later independent retry of just one alias must not replace the
        # other's actual earlier audio. No repeated PCM copy for the first pair.
        another=FailureAudioCapture(self.lib._failure_file());self.addCleanup(another.close,2)
        extra,why=another.prepare(self.pcm,24000,"huge fanout","test",link_count=10**6)
        self.assertIsNone(extra);self.assertEqual(why,"queue_skipped")
        next_item,why=another.prepare(self.pcm*.5,24000,"independent retry","duration_too_long")
        self.assertEqual(why,"queued");another.submit(next_item,[(chain,2,43)]);another.close(2)
        with closing(sqlite3.connect(self.lib._failure_file())) as db:
            current={r[0]:(r[1],r[2]) for r in db.execute("SELECT chain,attempt,path FROM quality_audio")}
        self.assertEqual(current[chain][0],2);self.assertEqual(current[other][0],1)
        self.assertNotEqual(current[chain][1],current[other][1]);self.assertEqual(current[other][1],saved[1][1])

    def test_preview_existing_only_and_http(self):
        import soundfile as sf
        from fastapi.testclient import TestClient
        from fastapi import FastAPI
        from novel_tts.api.reader import router
        app=FastAPI();app.include_router(router);client=self.enterContext(TestClient(app))
        response=client.get("/api/v1/reader/batch/quality-issues?limit=10")
        self.assertEqual(response.status_code,200,response.text)
        rows=response.json()["items"]
        self.assertEqual(len(rows),3)
        for row in rows:
            result=client.get(row["audio_url"])
            self.assertEqual(result.status_code,200,result.text[:100] if result.status_code!=200 else "")
            self.assertTrue(result.headers["content-type"].startswith("audio/"));self.assertEqual(result.headers["cache-control"],"no-store")
            pcm,rate=sf.read(io.BytesIO(result.content),dtype="float32")
            self.assertEqual((len(pcm),rate),(960,24000));self.assertTrue(np.max(np.abs(pcm-self.pcm))<.001)
        soft=next(x for x in rows if x["kind"]=="slow_pending")
        self.assertEqual(client.post("/api/v1/reader/batch/failures/delete/preview",json={"ids":[soft["id"]]}).status_code,409)
        self.assertEqual(client.post("/api/v1/reader/batch/failures/retry",json={"ids":[soft["id"]]}).status_code,409)
        self.assertEqual(client.get("/api/v1/reader/batch/quality-issues/fake/audio").status_code,404)
        # Explicit outside-root log reference cannot expose an arbitrary file.
        outside=self.temp/"outside.wav";outside.write_bytes(self.log.read_bytes())
        malicious=self.fs.record(self.lib._failure_file(),self.terminal_row(self.lines[0],0,str(outside)))
        entry=next(x for x in self.q.list_issues(self.lib,kind="terminal")["items"] if x["id"]==malicious)
        self.assertFalse(entry["audio_available"]);self.assertIsNone(entry["audio_url"])
        self.assertEqual(client.get(f"/api/v1/reader/batch/quality-issues/{malicious}/audio").status_code,404)
        self.cp.pool.advance_slow([dict(checkpoint=self.cp.info,ident=(1,0),meta=self.soft)],43)
        updated=self.cp.get_all()[(1,0)]
        self.cp.pool.advance_slow([dict(checkpoint=self.cp.info,ident=(1,0),meta=updated)],44)
        self.assertEqual(client.get(soft["audio_url"]).status_code,404)
        self.assertEqual(self.q.list_issues(self.lib,kind="slow_pending")["total"],0)


from tests import test_tail_retry_markup_config_review as formal_fixtures


class FormalCaptureTests(formal_fixtures.Review):
    def test_actual_hard_pcm_alias_captured_once_and_no_extra_inference(self):
        import threading
        stop=threading.Event();calls=[];interrupt=[True]
        def generate(jobs,**kw):
            calls.extend((kw["sampling"].seed,t) for t,_ in jobs)
            if interrupt[0]:stop.set()
            return [np.full(960,.1,np.float32) for _ in jobs]
        self.setup_suite(generate,lambda w,sr,t:self.report(not("bad shared" in t and interrupt[0])))
        self.enterContext(patch.dict(os.environ,NOVEL_TTS_SENTENCE_VARIANTS="1"))
        a=["bad shared sentence.","good A."];b=["bad shared sentence.","good B."]
        def ctxs():return [self.context_seed("aliasA",a,[(0,0)]),self.context_seed("aliasB",b,[(0,0)])]
        batch=self.run_batch(ctxs(),stop,ident="hard-capture-stop")
        self.assertEqual(batch["status"],"stopped",batch)
        self.assertEqual(sum(t==a[0] for _,t in calls),1)
        rows=self.rows();self.assertEqual(len(rows),2)
        chains={r["diagnostic_chain"] for r in rows.values()};self.assertEqual(len(chains),2)
        with closing(sqlite3.connect(self.lib._failure_file())) as db:
            captured=db.execute("SELECT chain,attempt,path,status FROM quality_audio").fetchall()
        self.assertEqual(len(captured),2);self.assertEqual({r[0] for r in captured},chains)
        self.assertEqual(len({r[2] for r in captured}),1);self.assertTrue(all(r[1]==1 and r[3]=="saved" for r in captured));self.assertTrue(Path(captured[0][2]).is_file())
        from novel_tts.services import quality_issues
        entries=quality_issues.list_issues(self.lib,kind="hard_pending")["items"]
        self.assertEqual(len(entries),2);self.assertTrue(all(x["audio_available"] for x in entries))
        self.assertEqual(quality_issues.preview_issue(self.lib,entries[0]["id"])[0],quality_issues.preview_issue(self.lib,entries[1]["id"])[0])
        stop.clear();interrupt[0]=False;calls.clear()
        batch=self.run_batch(ctxs(),stop,ident="hard-capture-resume")
        self.assertEqual(batch["status"],"done",batch);self.assertEqual(calls,[(43,a[0])]);self.assertFalse(self.rows())


def load_tests(loader,tests,pattern):
    a=QualityIssueTests
    suite=unittest.defaultTestLoader.loadTestsFromTestCase(a)
    suite.addTest(FormalCaptureTests("test_actual_hard_pcm_alias_captured_once_and_no_extra_inference"))
    return suite


if __name__=="__main__":unittest.main()
