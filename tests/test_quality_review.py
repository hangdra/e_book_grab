"""Manual QC acceptance and reference preview, isolated SQLite and existing fixture PCM."""
import io,json,sqlite3,unittest,uuid
from contextlib import closing
from unittest.mock import patch
import numpy as np
from tests.test_quality_issues import QualityIssueTests


class ManualQualityTests(QualityIssueTests):
    def setUp(self):
        super().setUp()
        from novel_tts.services import quality_review,synth
        from novel_tts.api.reader import router
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        self.review=quality_review;self.synth=synth
        app=FastAPI();app.include_router(router);self.client=self.enterContext(TestClient(app))
        # Replace only this test's isolated fixture candidate with actual
        # splitter-generated hash, legal variation slot, and correct geometry.
        self.cp.release()
        self.cp=self.pc.pending_chunk(self.scope,0,0,self.group_hash,"cfg",24000,"wav",0)
        self.softkey,self.softreuse,self.softtext=self.keys(self.lines[1],0)
        self.soft=self.cp.put((1,0),self.softkey,self.softreuse,0,self.tone(.44*self.quality.spoken_units(self.softtext)),
                              seed=42,soft=dict(rate=.44,budget=2))
        self.goodkey,self.goodreuse,self.goodtext=self.keys(self.lines[2],0)
        self.good=self.cp.put((2,0),self.goodkey,self.goodreuse,0,self.tone(.25*self.quality.spoken_units(self.goodtext)),seed=42)

    def tone(self,seconds):
        # Reuse existing isolated fixture PCM; never generate TTS for testing.
        return np.resize(self.pcm,max(1,round(seconds*24000))).astype(np.float32)
    
    def keys(self,raw,slot,config="cfg"):
        marked=self.synth._prepared_sentences([raw])[0][1]
        unit=self.synth._unit_from_marked_sentence(marked,split_markup=False,split_dialogue=False,legacy=False)
        self.assertEqual(len(unit.parts),1)
        part=unit.parts[0]
        base,spoken=self.synth.streaming_part_hashes(config,raw,part,0)
        return self.synth.streaming_variant_key(base,slot),self.synth.streaming_reuse_key(spoken,slot),part.text

    def row(self,kind,ident=None):
        rows=self.client.get("/api/v1/reader/batch/quality-issues",params={"kind":kind,"limit":100}).json()["items"]
        return next(x for x in rows if ident is None or x["id"]==ident)

    def approve(self,row,expected=200):
        res=self.client.post("/api/v1/reader/batch/quality-issues/"+row["id"]+"/approve",json={"token":row["approve_token"]})
        self.assertEqual(res.status_code,expected,res.text);return res.json()

    def count_audits(self):
        with closing(sqlite3.connect(self.cp.pool.db_path)) as db:
            return db.execute("SELECT count(*) FROM quality_approvals").fetchone()[0]

    def hard(self,reason="duration_too_short",*,attempt=1,newest=42,zero=False):
        from novel_tts.services.failure_audio import FailureAudioCapture
        key,reuse,text=self.keys(self.lines[0],0)
        ledger=self.fs.RetryFailures.key(self.scope,(0,0),self.group_hash,"cfg",(0,0),key)
        chain=uuid.uuid4().hex
        data=self.tone(.4)
        if zero:data[:]=0
        qc=self.quality.check_audio(data,24000,text,check_edges=False,check_repetition=False)
        seeds=[42] if newest==42 else [42,newest]
        record=dict(seeds=seeds,budget=2,issues=[reason],metrics=qc.metrics,diagnostic_chain=chain,audio_capture_status="queued",
                    approval_context=dict(checkpoint=self.cp.info,key=key,reuse_key=reuse,slot=0,text=text))
        if reason=="generation_cap_no_eos":record["engine_error"]="no EOS"
        self.hard_store.put_many({ledger:record})
        capture=FailureAudioCapture(self.lib._failure_file())
        item,status=capture.prepare(data,24000,text,reason);self.assertEqual(status,"queued")
        capture.submit(item,[(chain,attempt,seeds[attempt-1])]);capture.close(2)
        self.assertTrue(capture.items==0)
        return ledger,record,chain,key,reuse,data

    def test_soft_stop_guard_atomic_approval_and_idempotent(self):
        row=self.row("slow_pending")
        self.assertTrue(row["approve_available"])
        self.assertTrue(self.lib.try_acquire_generation_slot())
        try:
            self.assertFalse(self.row("slow_pending")["approve_available"])
            self.approve(row,409)
        finally:self.lib.release_generation_slot()
        # Simulate transaction power/fault failure exactly before audit insert.
        with self.cp.pool._tx() as db:db.execute("CREATE TRIGGER fail_manual BEFORE INSERT ON quality_approvals BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaises(sqlite3.Error):self.review.approve(self.lib,row["id"],row["approve_token"])
        self.assertTrue(self.cp.get_all()[(1,0)]["soft_pending"]);self.assertEqual(self.count_audits(),0)
        with self.cp.pool._tx() as db:db.execute("DROP TRIGGER fail_manual")
        result=self.approve(row);self.assertTrue(result["approved"])
        persisted=self.cp.get_all()[(1,0)]
        self.assertFalse(persisted["soft_pending"]);self.assertEqual(persisted["soft_attempts"],0)
        self.assertEqual(persisted["asset_id"],self.soft["asset_id"])
        self.assertTrue(self.approve(row)["already_approved"]);self.assertEqual(self.count_audits(),1)
        self.assertFalse(self.client.get("/api/v1/reader/batch/quality-issues?kind=slow_pending").json()["items"])
        with self.assertRaises(ValueError):self.cp.pool.advance_slow([dict(checkpoint=self.cp.info,ident=(1,0),meta=self.soft)],43)
        with closing(sqlite3.connect(self.cp.pool.db_path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM keys WHERE key IN (?,?)",(self.softkey,self.softreuse)).fetchone()[0],0)

    def test_soft_alias_does_not_affect_other_book(self):
        other="another"
        self.lib.register(other,"Another",[dict(index=0,title="Other",sentences=[self.lines[1]])],total=1)
        voices=self.lib._empty_voices();voices["voices"][self.variant]=self.lib._variant_meta("testvoice","Test",1.,"mock",1);voices["default"]=self.variant
        self.lib._save_voices(other,voices)
        cp2=self.pc.pending_chunk(self.lib._variant_dir(other,self.variant)/"partial",0,0,
                        self.lib._hash_sentences([self.lines[1]]),"cfg",24000,"wav",0)
        self.cp.pool.link_slow_candidate(dict(checkpoint=self.cp.info,ident=(1,0),meta=self.soft),
                [dict(checkpoint=cp2.info,ident=(0,0),key=self.softkey,reuse_key=self.softreuse,slot=0,base_seed=42)])
        self.assertEqual(cp2.get_any((0,0))["asset_id"],self.soft["asset_id"])
        row=next(x for x in self.client.get("/api/v1/reader/batch/quality-issues?kind=slow_pending").json()["items"] if x["book_id"]==self.book)
        self.approve(row)
        self.assertTrue(cp2.get_any((0,0))["soft_pending"])
        self.assertEqual(cp2.get_any((0,0))["asset_id"],self.soft["asset_id"])
        self.assertFalse(self.cp.get_any((1,0))["soft_pending"])

    def test_hard_exact_pcm_private_and_replay_after_retire_failure(self):
        ledger,record,chain,key,reuse,data=self.hard()
        ident=self.q._hard_id(ledger);row=self.row("hard_pending",ident)
        self.assertTrue(row["audio_available"]);self.assertTrue(row["approve_available"])
        with patch.object(self.review,"_retire_hard",side_effect=RuntimeError("injected after commit")):
            self.approve(row,409)
        self.assertEqual(self.count_audits(),1)
        self.assertIsNotNone(self.cp.get_any((0,0)))
        self.assertTrue(self.approve(row)["already_approved"])
        self.assertNotIn(ledger,self.fs.RetryFailures(self.lib._failure_file()).rows)
        saved=self.cp.get_any((0,0));self.assertEqual(saved["seed"],42)
        np.testing.assert_allclose(self.cp.read(saved),data,atol=.001)
        with closing(sqlite3.connect(self.cp.pool.db_path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM keys WHERE key IN (?,?)",(key,reuse)).fetchone()[0],0)
            audit=json.loads(db.execute("SELECT detail FROM quality_approvals WHERE issue_id=?",(ident,)).fetchone()[0])
            self.assertEqual(audit["diagnostic_chain"],chain);self.assertEqual(len(audit["original_wav_sha256"]),64)
        self.assertTrue(self.q._log_wav(audit["original_path"]).is_file())
        # All 3 exact rows become available; manual exclusions survive repeated
        # compose and publication, and are not reusable through global keys.
        self.approve(self.row("slow_pending"))
        recipe=[];offset=0
        for pos,m in sorted(self.cp.get_all().items()):
            recipe.append(dict(asset_id=m["asset_id"],count=m["count"],start=offset,key=m["key"],reuse_key=m["reuse_key"],variant_slot=m["variant_slot"]))
            offset+=m["count"]
        final=self.cp.compose(recipe,1.0,offset)
        self.assertEqual(final,self.cp.compose(final["parts"],1.0,offset))
        self.assertEqual([p.get("reuse_excluded") for p in final["parts"]],["manual_qc","manual_qc",None])
        self.cp.pool.publish("manual-test-publication","generation",final);self.cp.release()
        with closing(sqlite3.connect(self.cp.pool.db_path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM keys WHERE key IN (?,?)",(key,reuse)).fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM quality_approvals").fetchone()[0],2)

    def test_hard_no_eos_old_diagnostic_and_silence_denied(self):
        ledger,*_=self.hard("generation_cap_no_eos")
        row=self.row("hard_pending",self.q._hard_id(ledger))
        self.assertTrue(row["audio_available"]);self.assertFalse(row["approve_available"])
        self.approve(dict(row,approve_token="0"*64),409)
        ledger,*_=self.hard(attempt=1,newest=43)
        row=self.row("hard_pending",self.q._hard_id(ledger))
        self.assertFalse(row["approve_available"])
        self.approve(dict(row,approve_token="0"*64),409)
        ledger,*_=self.hard(zero=True)
        row=self.row("hard_pending",self.q._hard_id(ledger));self.assertTrue(row["approve_available"])
        self.approve(row,409);self.assertEqual(self.count_audits(),0);self.assertIsNone(self.cp.get_any((0,0)))

    def test_terminal_with_provenance_and_legacy_denial(self):
        ledger,record,*_=self.hard()
        old=self.row("terminal",self.final);self.assertFalse(old["approve_available"])
        t=self.terminal_row(self.lines[0],0,"")
        t["reason"]="duration_too_short";t["detail"]={"seeds":[42],"metrics":record["metrics"]}
        terminal=self.fs.record(self.lib._failure_file(),t,retry_identity=ledger)
        row=self.row("terminal",terminal)
        self.assertTrue(row["approve_available"]);self.approve(row)
        self.assertEqual(self.fs.fetch(self.lib._failure_file(),[terminal])[0]["resolution"],"manual_approved")

    def test_reference_existing_exact_and_no_write_without_click(self):
        row=self.row("slow_pending")
        response=self.client.get("/api/v1/reader/batch/quality-issues/"+row["id"]+"/reference")
        self.assertEqual(response.status_code,200,response.text)
        sample=response.json()
        self.assertTrue(sample["same_book"]);self.assertTrue(sample["exact_config"])
        self.assertEqual(sample["raw_text"],self.lines[2]);self.assertGreaterEqual(sample["spoken_units"],10)
        self.assertAlmostEqual(sample["sec_per_char"],.25,places=4)
        received=self.client.get(sample["audio_url"]);self.assertEqual(received.status_code,200,received.text[:200] if received.status_code!=200 else "")
        self.assertTrue(received.headers["content-type"].startswith("audio/"))
        import soundfile as sf
        pcm,rate=sf.read(io.BytesIO(received.content),dtype="float32")
        self.assertEqual(len(pcm),self.good["count"]);self.assertEqual(rate,24000)
        second=self.client.get("/api/v1/reader/batch/quality-issues/"+row["id"]+"/reference",params={"exclude":sample["id"]})
        self.assertEqual(second.status_code,404)
        self.assertEqual(self.client.get("/api/v1/reader/batch/quality-references/"+'f'*32+"/audio").status_code,404)
        self.assertEqual(self.count_audits(),0)

    def test_actual_stream_stop_approve_resume_publish_and_published_reference(self):
        from types import SimpleNamespace
        from dataclasses import replace
        from novel_tts.assets.model import VoiceAsset
        from novel_tts.platform import audio
        self.cp.release()
        self.hard_store.remove(self.hard_key)
        calls=[];completed=[]
        voice=VoiceAsset("testvoice","Test","preset",engine_hint="mock")
        def generate(jobs,**kw):
            calls.extend((t,kw["sampling"].seed) for t,_ in jobs)
            return [self.tone((.4 if "First" in t else (.44 if "Slow" in t else .25)*self.quality.spoken_units(t))) for t,_ in jobs]
        engine=SimpleNamespace(name="mock",version="test",synthesize_batch=generate)
        checker=self.quality.check_audio
        def actual_qc(w,sr,t):return checker(w,sr,t,check_edges=False,check_repetition=False)
        def slow(w,t,sr):return .44 if "Slow" in t else None
        def factory(*args):return self.pc.pending_chunk(*args,fmt="wav",bitrate=0)
        opts=dict(groups=[self.lines[:3]],voice=voice,partial_dir=self.scope,group_keys=[(0,0)],
                  checkpoint_factory=factory,sampling={"seed":42},auto_markup=False,on_group=lambda i,r:completed.append(r),
                  on_failed_group=lambda i,d:self.fail("first pass must defer hard failure"))
        with (patch.object(self.synth,"_engine_for",return_value=engine),
             patch.object(self.synth.quality,"check_audio",side_effect=actual_qc),
             patch.object(self.synth,"_slow_rate",side_effect=slow),
             patch.object(self.synth,"settings",replace(self.synth.settings,batch_size=32)),
             patch.dict("os.environ",NOVEL_TTS_SENTENCE_VARIANTS="1")):
            first=self.fs.RetryFailures(self.lib._failure_file())
            self.synth.synthesize_groups_streaming(**opts,retry_failures=first,retry_phase="first_pass")
            first.close_audio_capture()
            self.assertEqual(len(calls),3);self.assertFalse(completed)
            self.assertEqual(len(first.rows),1)
            key=next(iter(first.rows));self.assertIn("approval_context",first.rows[key])
            self.approve(self.row("hard_pending",self.q._hard_id(key)))
            self.approve(self.row("slow_pending"))
            calls.clear()
            resumed=self.fs.RetryFailures(self.lib._failure_file())
            self.synth.synthesize_groups_streaming(**opts,retry_failures=resumed,retry_phase="first_pass")
            resumed.close_audio_capture()
            self.assertFalse(calls);self.assertEqual(len(completed),1)
            self.assertFalse(resumed.rows)
        result=completed[0]
        self.assertEqual([p.get("reuse_excluded") for p in result.pool_recipe["parts"]],["manual_qc","manual_qc",None])
        profile=next(p for p in audio.reader_profiles() if p["format"]=="wav")
        manifest=self.lib._save_chunk(self.book,self.variant,self.meta,0,0,0,self.lines[:3],result,voice,1.,3,profile)
        self.assertTrue(self.pc.valid(manifest))
        self.assertEqual(self.pc.get_pool().stats()["pending_refs"],0)
        older=self.terminal_row(self.lines[3],0,"")
        older.update(chapter=1,chapter_title="Chapter Two",chapter_revision=self.ident.chapter_md5(self.lines[3:]))
        older_id=self.fs.record(self.lib._failure_file(),older)
        response=self.client.get("/api/v1/reader/batch/quality-issues/"+older_id+"/reference")
        self.assertEqual(response.status_code,200,response.text);reference=response.json()
        self.assertEqual(reference["source"],"published")
        self.assertEqual(reference["raw_text"],self.lines[2]);self.assertFalse(reference["exact_config"])
        self.assertEqual(self.client.get(reference["audio_url"]).status_code,200)


def load_tests(loader,tests,pattern):
    return unittest.TestSuite(ManualQualityTests(name) for name in (
        "test_soft_stop_guard_atomic_approval_and_idempotent","test_soft_alias_does_not_affect_other_book",
        "test_hard_exact_pcm_private_and_replay_after_retire_failure","test_hard_no_eos_old_diagnostic_and_silence_denied",
        "test_terminal_with_provenance_and_legacy_denial","test_reference_existing_exact_and_no_write_without_click",
        "test_actual_stream_stop_approve_resume_publish_and_published_reference"))

