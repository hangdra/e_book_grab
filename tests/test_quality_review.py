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

    def test_verified_qc_part_display_and_preview_scope(self):
        # Separate narration/dialogue parts, only the first is durably ready.
        raw="\u5979\u4f4e\u5934\u8bf4\u9053\uff0c\u201c\u4eca\u5929\u4f60\u8981\u53bb\u54ea\u91cc\uff1f\u201d"
        book="qualitymultipart";variant=self.variant
        self.lib.register(book,"Multi part",[dict(index=0,title="Chapter",sentences=[raw])],total=1)
        voices=self.lib._empty_voices();voices["voices"][variant]=self.lib._variant_meta("testvoice","Test",1.,"mock",3);voices["default"]=variant
        self.lib._save_voices(book,voices)
        config="0123456789abcdef";gh=self.lib._hash_sentences([raw]);scope=self.lib._variant_dir(book,variant)/"partial"
        cp=self.pc.pending_chunk(scope,0,0,gh,config,24000,"wav",0)
        text=self.synth._prepared_sentences([raw])[0][1]
        unit=self.synth._unit_from_marked_sentence(text,split_markup=False,split_dialogue=True)
        self.assertEqual(len(unit.parts),2);part=unit.parts[0]
        base,spoken=self.synth.streaming_part_hashes(config,raw,part,0)
        key=self.synth.streaming_variant_key(base,0);reuse=self.synth.streaming_reuse_key(spoken,0)
        data=self.tone(1.6);cp.put((0,0),key,reuse,0,data,seed=43,soft=dict(rate=.44,budget=2))
        page=self.client.get("/api/v1/reader/batch/quality-issues",params={"kind":"slow_pending","book_id":book}).json()
        row=page["items"][0]
        self.assertEqual(row["raw_text"],raw)
        self.assertEqual((row["part_text"],row["part_index"],row["part_count"],row["preview_scope"],row["part_text_verified"]),(part.text,0,2,"part",True))
        audio=self.client.get(row["audio_url"]);self.assertEqual(audio.status_code,200)
        import wave
        with wave.open(io.BytesIO(audio.content)) as w:self.assertEqual(w.getnframes(),len(data))
        self.assertNotIn((0,1),cp.get_all())
        old=self.row("terminal");self.assertEqual(old["preview_scope"],"unknown");self.assertFalse(old["part_text_verified"])
        self.assertIsNone(old["part_text"]);self.assertIsNone(old["part_count"])
        # The real one-part and hard-ledger plans also report precise scope.
        one=next(r for r in self.client.get("/api/v1/reader/batch/quality-issues",params={"kind":"slow_pending","book_id":self.book}).json()["items"])
        self.assertEqual((one["preview_scope"],one["part_count"],one["part_text"]),("sentence",1,self.softtext))
        ledger,record,chain,_,_,_=self.hard();hard=self.row("hard_pending")
        self.assertTrue(hard["part_text_verified"]);self.assertEqual(hard["preview_scope"],"sentence")
        final=self.terminal_row(self.lines[0],0,str(self.log));final["detail"]={**record,"approval_identity":ledger};final["diagnostic_chain"]=chain
        final_id=self.fs.record(self.lib._failure_file(),final)
        terminal=self.row("terminal",final_id)
        self.assertTrue(terminal["part_text_verified"]);self.assertEqual(terminal["preview_scope"],"sentence")
        self.approve(one)
        history=self.client.get("/api/v1/reader/batch/quality-issues",params={"kind":"manual_approved","status":"all","book_id":self.book}).json()["items"][0]
        self.assertTrue(history["part_text_verified"]);self.assertEqual(history["preview_scope"],"sentence")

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
        after,improved=self.cp.pool.advance_slow([dict(checkpoint=self.cp.info,ident=(1,0),meta=self.soft)],43)
        self.assertFalse(improved);self.assertEqual(after[0]["asset_id"],self.soft["asset_id"])
        self.assertEqual(after[0]["soft_attempts"],0)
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

    def test_active_hard_and_soft_approval_during_real_tail_gpu_call(self):
        import threading
        from types import SimpleNamespace
        from dataclasses import replace
        from novel_tts.assets.model import VoiceAsset
        from novel_tts.services import review_coord
        self.cp.release();self.hard_store.remove(self.hard_key)
        calls=[];completed=[];units=[];gate=threading.Event();entered=threading.Event();tail=[False];errors=[]
        self.addCleanup(gate.set)
        voice=VoiceAsset("testvoice","Test","preset",engine_hint="mock")
        def generate(jobs,**kw):
            calls.extend((t,kw["sampling"].seed) for t,_ in jobs)
            if tail[0]:
                entered.set()
                if not gate.wait(5):raise RuntimeError("test gate timeout")
            return [self.tone(.4 if "First" in t else (.44 if "Slow" in t else .25)*self.quality.spoken_units(t)) for t,_ in jobs]
        engine=SimpleNamespace(name="mock",version="active",synthesize_batch=generate)
        checker=self.quality.check_audio
        def qc(w,sr,t):return checker(w,sr,t,check_edges=False,check_repetition=False)
        def slow(w,t,sr):return .44 if "Slow" in t else None
        opts=dict(groups=[self.lines[:3]],voice=voice,partial_dir=self.scope,group_keys=[(0,0)],
            checkpoint_factory=lambda *args:self.pc.pending_chunk(*args,fmt="wav",bitrate=0),
            sampling={"seed":42},auto_markup=False,on_group=lambda i,r:completed.append(r),on_units=lambda rows:units.extend(rows),
            on_failed_group=lambda i,d:self.fail("approval must prevent terminal"))
        with (patch.object(self.synth,"_engine_for",return_value=engine),
              patch.object(self.synth.quality,"check_audio",side_effect=qc),
              patch.object(self.synth,"_slow_rate",side_effect=slow),
              patch.object(self.synth,"settings",replace(self.synth.settings,batch_size=32)),
              patch.dict("os.environ",NOVEL_TTS_SENTENCE_VARIANTS="1")):
            first=self.fs.RetryFailures(self.lib._failure_file())
            self.synth.synthesize_groups_streaming(**opts,retry_failures=first,retry_phase="first_pass")
            first.close_audio_capture()
            self.assertEqual(len(calls),3);self.assertFalse(completed)
            hard_key=next(iter(first.rows));hard=self.row("hard_pending",self.q._hard_id(hard_key));soft=self.row("slow_pending")
            self.assertTrue(self.lib.try_acquire_generation_slot())
            review_coord.set_active(first)
            tail[0]=True
            def job():
                try:self.synth.synthesize_groups_streaming(**opts,retry_failures=first,retry_phase="retry")
                except BaseException as exc:errors.append(exc)
            thread=threading.Thread(target=job);thread.start()
            try:
                self.assertTrue(entered.wait(4))
                self.assertTrue(self.row("hard_pending",hard["id"])["approve_available"])
                self.assertTrue(self.row("slow_pending",soft["id"])["approve_available"])
                self.approve(hard);self.approve(soft)
                history=self.client.get("/api/v1/reader/batch/quality-issues?status=active_review&kind=manual_approved").json()
                self.assertEqual(history["total"],2)
                for r in history["items"]:
                    self.assertEqual(r["status"],"manual_approved");self.assertFalse(r["approve_available"])
                    self.assertTrue(r["regenerate_available"]);self.assertEqual(self.client.get(r["audio_url"]).status_code,200)
            finally:
                gate.set();thread.join(10);review_coord.clear_active(first);self.lib.release_generation_slot()
            self.assertFalse(thread.is_alive());self.assertEqual(errors,[])
            self.assertEqual(len(calls),4);self.assertEqual(len(completed),1)
            self.assertEqual(len(units),3);self.assertFalse(first.rows);self.assertFalse(first.soft_pending_ids)
            self.assertEqual([p.get("reuse_excluded") for p in completed[0].pool_recipe["parts"]],["manual_qc","manual_qc",None])

    def test_inflight_soft_alias_independent_manual_winner(self):
        import threading
        from types import SimpleNamespace
        from dataclasses import replace
        from novel_tts.assets.model import VoiceAsset
        from novel_tts.services import review_coord
        text="Shared soft candidate for both books."
        scopes=[]
        for book in ("softaliasone","softaliastwo"):
            self.lib.register(book,book,[dict(index=0,title="Chapter",sentences=[text])],total=1)
            voices=self.lib._empty_voices();voices["voices"][self.variant]=self.lib._variant_meta("testvoice","Test",1.,"mock",1);voices["default"]=self.variant
            self.lib._save_voices(book,voices);scopes.append(self.lib._variant_dir(book,self.variant)/"partial")
        calls=[];completed=[];gate=threading.Event();entered=threading.Event();tail=[False];errors=[]
        self.addCleanup(gate.set)
        voice=VoiceAsset("testvoice","Test","preset",engine_hint="mock")
        def generate(jobs,**kw):
            calls.extend((t,kw["sampling"].seed) for t,_ in jobs)
            if tail[0]:
                entered.set()
                if not gate.wait(5):raise RuntimeError("test gate timeout")
            return [self.tone((.25 if tail[0] else .44)*self.quality.spoken_units(t)) for t,_ in jobs]
        engine=SimpleNamespace(name="mock",version="soft-race",synthesize_batch=generate)
        checker=self.quality.check_audio
        def qc(w,sr,t):return checker(w,sr,t,check_edges=False,check_repetition=False)
        opts=dict(groups=[[text],[text]],voice=voice,partial_dirs=scopes,group_keys=[(0,0),(0,0)],
                  checkpoint_factory=lambda *args:self.pc.pending_chunk(*args,fmt="wav",bitrate=0),
                  sampling={"seed":42},auto_markup=False,on_group=lambda i,r:completed.append((i,r)))
        with (patch.object(self.synth,"_engine_for",return_value=engine),
              patch.object(self.synth.quality,"check_audio",side_effect=qc),
              patch.object(self.synth,"_slow_rate",side_effect=lambda *a:None if tail[0] else .44),
              patch.object(self.synth,"settings",replace(self.synth.settings,batch_size=32)),
              patch.dict("os.environ",NOVEL_TTS_SENTENCE_VARIANTS="1")):
            first=self.fs.RetryFailures(self.lib._failure_file())
            self.synth.synthesize_groups_streaming(**opts,retry_failures=first,retry_phase="first_pass")
            self.assertEqual(len(calls),1);self.assertFalse(completed)
            row=next(x for x in self.client.get("/api/v1/reader/batch/quality-issues?kind=slow_pending").json()["items"] if x["book_id"]=="softaliasone")
            self.assertTrue(self.lib.try_acquire_generation_slot());review_coord.set_active(first);tail[0]=True
            def job():
                try:self.synth.synthesize_groups_streaming(**opts,retry_failures=first,retry_phase="retry")
                except BaseException as exc:errors.append(exc)
            th=threading.Thread(target=job);th.start()
            try:
                self.assertTrue(entered.wait(4));self.approve(row)
            finally:
                gate.set();th.join(10);review_coord.clear_active(first);self.lib.release_generation_slot()
            self.assertFalse(th.is_alive());self.assertEqual(errors,[])
            self.assertEqual(len(calls),2);self.assertEqual(len(completed),2)
            result=dict(completed)
            a=result[0].pool_recipe["parts"][0];b=result[1].pool_recipe["parts"][0]
            self.assertEqual(a.get("reuse_excluded"),"manual_qc");self.assertNotEqual(a["asset_id"],b["asset_id"])
            self.assertEqual(first.soft_attempted,1)
            self.assertEqual(first.soft_finalized,1)


    def test_regenerate_queue_failed_then_success_crash_replay_replaces_only_selected(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from novel_tts.assets import store
        from novel_tts.assets.model import VoiceAsset
        from novel_tts.platform import audio
        from novel_tts.services import review_coord,quality_regen
        self.cp.release();self.hard_store.remove(self.hard_key)
        voice=VoiceAsset("testvoice","Test","preset",engine_hint="mock");store.save(voice);voice=store.load(voice.voice_id)
        calls=[];completed=[];stage=["initial"]
        def generate(jobs,**kw):
            calls.extend((t,kw["sampling"].seed) for t,_ in jobs)
            return [self.tone(.15 if stage[0]=="bad" else (.44 if stage[0]=="initial" and "Slow" in t else .25)*self.quality.spoken_units(t))
                    *(.6 if stage[0]=="good" else 1) for t,_ in jobs]
        engine=SimpleNamespace(name="mock",version="regen-test",synthesize_batch=generate)
        checker=self.quality.check_audio
        def qc(w,sr,t,*args,**kw):return checker(w,sr,t,check_edges=False,check_repetition=False)
        opts=dict(groups=[self.lines[:3]],voice=voice,partial_dir=self.scope,group_keys=[(0,0)],
             checkpoint_factory=lambda *args:self.pc.pending_chunk(*args,fmt="wav",bitrate=0),
             sampling={"seed":42},auto_markup=False,on_group=lambda i,r:completed.append(r))
        with (patch.object(self.synth,"_engine_for",return_value=engine),
              patch.object(self.synth.quality,"check_audio",side_effect=qc),
              patch.object(self.synth,"_slow_rate",side_effect=lambda w,t,sr:.44 if stage[0]=="initial" and "Slow" in t else None),
              patch.object(self.synth,"settings",replace(self.synth.settings,batch_size=32)),
              patch.object(self.lib,"_load_job_file",return_value=dict(voice_id=voice.voice_id,sampling={"seed":42},auto_markup=False,engine="mock")),
              patch.dict("os.environ",NOVEL_TTS_SENTENCE_VARIANTS="1")):
            ledger=self.fs.RetryFailures(self.lib._failure_file())
            self.synth.synthesize_groups_streaming(**opts,retry_failures=ledger,retry_phase="first_pass")
            self.approve(self.row("slow_pending"))
            # Current selected manual candidate is durable; next scan should
            # publish entire group using original asset and unchanged others.
            calls.clear()
            self.synth.synthesize_groups_streaming(**opts,retry_failures=self.fs.RetryFailures(self.lib._failure_file()),retry_phase="first_pass")
            self.assertFalse(calls);self.assertEqual(len(completed),1)
            profile=next(p for p in audio.reader_profiles() if p["format"]=="wav")
            result=completed[0]
            old=self.lib._save_chunk(self.book,self.variant,self.meta,0,0,0,self.lines[:3],result,voice,1.,3,profile)
            pool=self.pc.get_pool();old_parts=[p["asset_id"] for p in old["pool"]["parts"]]
            history=lambda:self.client.get("/api/v1/reader/batch/quality-issues?status=manual_approved").json()["items"][0]
            self.assertTrue(self.lib.try_acquire_generation_slot());review_coord.set_active(ledger)
            def enqueue():
                row=history()
                res=self.client.post("/api/v1/reader/batch/quality-issues/regenerate",json={"items":[dict(id=row["id"],token=row["regenerate_token"])]})
                self.assertEqual(res.status_code,200,res.text);self.assertEqual(history()["regenerate_status"],"queued")
                self.assertFalse(history()["regenerate_available"])
                return row
            try:
                original=enqueue()
                self.assertFalse(calls)
                dup=self.client.post("/api/v1/reader/batch/quality-issues/regenerate",json={"items":[dict(id=original["id"],token=original["regenerate_token"])]})
                self.assertEqual(dup.status_code,200,dup.text);self.assertEqual(dup.json()["queued_count"],0)
                stage[0]="bad"
                quality_regen.run_pending(self.lib,nonces=ledger.regen_requests[-1][1])
                self.assertEqual(history()["regenerate_status"],"failed")
                self.assertTrue(calls);self.assertTrue(all("Slow" in text for text,seed in calls))
                current=self.pc.read_manifest(self.lib.chunk_manifest_path(self.book,self.variant,0,0))
                self.assertEqual(current["pool_generation"],old["pool_generation"])
                self.assertEqual([p["asset_id"] for p in current["pool"]["parts"]],old_parts)
                enqueue();stage[0]="good";calls.clear()
                with patch.object(self.lib,"_write_summary",side_effect=OSError("injected publication crash")):
                    quality_regen.run_pending(self.lib,nonces=ledger.regen_requests[-1][1])
                self.assertEqual(len(calls),1);self.assertEqual(history()["regenerate_status"],"running")
                now=self.pc.read_manifest(self.lib.chunk_manifest_path(self.book,self.variant,0,0))
                self.assertNotEqual(now["pool_generation"],old["pool_generation"])
                new_parts=[p["asset_id"] for p in now["pool"]["parts"]]
                self.assertEqual(new_parts[0],old_parts[0]);self.assertEqual(new_parts[2],old_parts[2]);self.assertNotEqual(new_parts[1],old_parts[1])
                self.assertTrue(pool.has_owner(old["pool_owner"],old["pool_generation"]))
                calls.clear()
                quality_regen.run_pending(self.lib,nonces=ledger.regen_requests[-1][1])
                self.assertFalse(calls);self.assertEqual(history()["regenerate_status"],"succeeded")
                self.assertFalse(pool.has_owner(old["pool_owner"],old["pool_generation"]))
                self.assertTrue(pool.has_owner(now["pool_owner"],now["pool_generation"]))
                self.assertEqual(self.client.get(history()["audio_url"]).status_code,200)
                self.assertEqual(self.client.get("/api/v1/reader/batch/quality-issues/"+history()["id"]+"/reference").status_code,200)
                self.assertEqual(len(self.lib._valid_chunks(self.meta["chapters"]["0"],self.lib._read_summary(self.book,self.variant,0))),1)
                with closing(sqlite3.connect(pool.db_path)) as db:
                    self.assertEqual(db.execute("SELECT asset FROM quality_approvals").fetchone()[0],new_parts[1])
                    self.assertFalse(db.execute("SELECT 1 FROM keys WHERE asset=?",(new_parts[1],)).fetchone())
            finally:
                review_coord.clear_active(ledger);self.lib.release_generation_slot()


    def test_sense_ignore_all_pages(self):
        api="/api/v1/reader/sense"
        asset=self.good["asset_id"]
        ids=[format(i,"064x")[::-1] for i in range(1563)]
        with self.cp.pool._tx() as db:
            db.execute("INSERT INTO refs VALUES('fixture','g',0,?)",(asset,))
            db.executemany("""INSERT INTO sense_checks VALUES(?,?,?,?,0,0,0,?,'cp','g','fixture',0,
                               'suspect','wrong','{"text":"correct"}')""",
                           [(token,self.book,self.variant,i,asset) for i,token in enumerate(ids)])
        rows=self.client.get(api+"?selection=true&include_unavailable=true").json()
        self.assertEqual(set(dict(rows)),set(ids))
        scope=dict(targets=[[self.book,"other"],["other",self.variant]],selection=True)
        self.assertEqual(self.client.post(api+"/page",json=scope).json(),[])
        scope["targets"].append([self.book,self.variant])
        self.assertEqual(set(self.client.post(api+"/page",json=scope).json()),set(ids))
        page=self.client.post(api+"/page",json=dict(scope,selection=False,offset=1550)).json()
        self.assertEqual(len(page["items"]),13)
        result=self.client.post(api,json={"action":"ignore","tokens":list(dict(rows))})
        self.assertEqual(result.json(),{"count":1563})
        page=self.client.get(api).json()
        self.assertEqual(page["counts"],{"ignored":1563})
        self.assertEqual(page["items"],[])
        self.assertEqual(self.client.get(api+"?selection=true").json(),[])

    def test_sense_single_reading_homophones(self):
        from novel_tts.services.sense_check import matches
        for i,c in enumerate("零一二三四五六七八九"):
            self.assertTrue(matches(c,str(i)))
            self.assertTrue(matches(str(i),c))
        self.assertFalse(matches("六个","7个"))
        self.assertFalse(matches("一二","12"))
        self.assertTrue(matches("“大宋朝啊，三百年典章文物便要葬送在这帮软骨头文人手里了……”",
                                "大宋朝啊300年典章文物便要葬送在这帮软骨头文人手里了。"))
        for a,b in [("十","10"),("十二","12"),("两百","200"),("一百零五","１０５"),
                    ("三千一百一十","3110"),("三万零六","30006"),("二〇二六年","2026年"),
                    ("三点一四","3.14"),("一亿零三万零四","100030004")]:
            self.assertTrue(matches(a,b) and matches(b,a),(a,b))
        self.assertTrue(matches("梁萧心道：","良霄心道。"))
        self.assertTrue(matches("六个壮汉在二人身边站成一个半圆，将人群隔开。",
                                "6个壮汉在二人身边站成一个半圆，将人群隔开。"))
        for expected,heard in [("在，十！","再时"),("行在","行再"),("故","顾"),
                               ("她说他来了。","他说她来了"),("它们","他们"),("颜","言"),("是","事")]:
            self.assertTrue(matches(expected,heard))
        for expected,heard in [("型","行"),("行","型"),("和","河"),("她行","他型"),
                               ("良霄","梁萧"),("一会儿去那儿。","一会去那"),("这儿行吗","这型吗"),
                               ("花儿开了","花开了"),("玩兒","玩"),("行","衡")]:
            self.assertTrue(matches(expected,heard),(expected,heard))
        for expected,heard in [("妈","马"),("儿童","童"),("我儿子","我子"),("女儿","女"),
                               ("一会儿来","一会去"),("她","塔"),("她说","他"),
                               ("在妈","再马"),("在","再再"),("三百年","30年"),("三百年","301年"),
                               ("三百","3.00"),("甲A","甲B"),("!","")]:
            self.assertFalse(matches(expected,heard))

    def test_sense_candidate_adoption(self):
        self.test_sense_published_review_and_replace(manual=True)

    def test_sense_published_review_and_replace(self,manual=False):
        from types import SimpleNamespace
        from novel_tts.assets import store
        from novel_tts.assets.model import VoiceAsset
        from novel_tts.platform import audio
        from novel_tts.services import sense_check as sc, quality_regen, review_coord
        import time
        schedule=sc.schedule
        self.cp.release()
        self.hard_store.remove(self.hard_key)
        store.save(VoiceAsset("testvoice","Test","preset",engine_hint="mock"))
        voice=store.load("testvoice")
        out=[]
        def generate(jobs,**kw):
            return [self.tone(.25*self.quality.spoken_units(t))*(1 if not out else .6) for t,_ in jobs]
        engine=SimpleNamespace(name="mock",version="sense-test",synthesize_batch=generate)
        api="/api/v1/reader/sense"
        ledger=self.fs.RetryFailures(self.lib._failure_file())
        with (patch.object(self.synth,"_engine_for",return_value=engine),
              patch.object(self.synth.quality,"check_audio",return_value=SimpleNamespace(ok=True)),
              patch.object(self.lib,"_load_job_file",return_value=dict(voice_id=voice.voice_id,sampling={"seed":42},auto_markup=False,engine="mock")),
              patch.object(sc,"unavailable",return_value=""),
              patch.object(sc,"schedule") as scheduled,
              patch.dict("os.environ",NOVEL_TTS_SENTENCE_VARIANTS="1")):
            self.synth.synthesize_groups_streaming(groups=[self.lines[:3]],voice=voice,partial_dir=self.scope,
                group_keys=[(0,0)],checkpoint_factory=lambda *args:self.pc.pending_chunk(*args,fmt="wav",bitrate=0),
                sampling={"seed":42},auto_markup=False,on_group=lambda i,r:out.append(r))
            profile=next(p for p in audio.reader_profiles() if p["format"]=="wav")
            old=self.lib._save_chunk(self.book,self.variant,self.meta,0,0,0,self.lines[:3],out[0],voice,1.,3,profile)
            scheduled.assert_called_once_with([(self.book,self.variant,0,0)])
            self.assertTrue(old["sense_config"])
            # Existing books predate the optional config hint.
            old.pop("sense_config")
            self.lib._atomic_write_json(self.lib.chunk_manifest_path(self.book,self.variant,0,0),old)
            self.assertTrue(self.client.get(api+"/books").json())
            self.assertFalse(self.client.post(api,json=dict(action="disable")).json()["auto"])
            sc.on_publish(self.book,self.variant,0,0)
            scheduled.assert_called_once()
            self.assertTrue(self.client.post(api,json=dict(action="enable")).json()["auto"])
            scheduled.side_effect=schedule
            import threading
            entered,finish=threading.Event(),threading.Event()
            responses=iter([self.lines[0],"wrong",self.lines[2].upper()])
            def recognize(*args):
                entered.set()
                if not finish.wait(5):
                    raise AssertionError("recognizer fixture timed out")
                return next(responses)
            def wait_done():
                deadline=time.monotonic()+10
                while sc.status()["running"] and time.monotonic()<deadline:
                    time.sleep(.02)
                self.assertFalse(sc.status()["running"])
                self.assertEqual(sc.status()["errors"],0,sc.status()["error"])
            with (patch.object(sc,"_ASR_BATCH",1),patch.object(sc,"recognize",side_effect=recognize) as asr,
                  patch.object(self.synth.quality,"check_audio",side_effect=[
                      SimpleNamespace(ok=False,issues=["broadband_noise"]),
                      SimpleNamespace(ok=True),SimpleNamespace(ok=True)])):
                response=self.client.post(api,json=dict(action="scan",targets=[[self.book,self.variant]]))
                self.assertEqual(response.status_code,200,response.text)
                try:
                    self.assertTrue(entered.wait(5))
                    self.assertTrue(self.client.post(api,json=dict(action="pause")).json()["paused"])
                    finish.set()
                    deadline=time.monotonic()+3
                    while not sc.status()["done"] and time.monotonic()<deadline:
                        time.sleep(.01)
                    progress=self.client.get(api+"/progress").json()
                    self.assertEqual((progress["done"],progress["total"],progress["percent"]),(1,3,33.3))
                    self.assertGreater(progress["eta_seconds"],0)
                    time.sleep(.05)
                    self.assertEqual(asr.call_count,1)
                    self.assertEqual(progress["seconds"],sc.status()["seconds"])
                finally:
                    finish.set()
                    self.client.post(api,json=dict(action="resume"))
                wait_done()
                self.assertEqual(asr.call_count,3)
                self.assertEqual(sc.status()["percent"],100)
                self.assertEqual(sc.status()["eta_seconds"],0)
            page=self.client.get(api).json()
            self.assertEqual(page["counts"],{"pass":1,"suspect":2})
            self.assertTrue(page["items"][0]["speech_ok"])
            self.assertEqual(page["items"][0]["qc_issue"],"噪声过大")
            a,b=[r["token"] for r in page["items"]]
            # A pre-upgrade flag should disappear even before another ASR scan.
            with self.pc.get_pool()._tx() as db:
                cached=db.execute("SELECT token FROM sense_checks WHERE status='pass'").fetchone()[0]
                db.execute("UPDATE sense_checks SET status='suspect',detail=?,heard=? WHERE token=?",
                           (json.dumps({"text":"她说"}),"他说",cached))
            self.assertEqual(self.client.get(api).json()["counts"],{"pass":1,"suspect":2})
            self.assertNotIn(cached,self.client.get(api+"?selection=true").json())
            self.assertEqual(self.client.post(api,json=dict(action="regenerate",tokens=[cached])).status_code,409)
            self.assertEqual(self.client.get(api+"/"+b+"/audio").content[:4],b"RIFF")
            def act(action,tokens):
                return self.client.post(api,json=dict(action=action,tokens=tokens))
            self.assertEqual(act("ignore",[a,cached]).status_code,409)
            self.assertEqual(act("approve",[a]).status_code,200)
            with self.pc.get_pool()._tx() as db:
                db.execute("UPDATE sense_checks SET owner=NULL,heard='错' WHERE token=?",(cached,))
            all_rows=self.client.get(api+"?selection=true&include_unavailable=true").json()
            self.assertEqual(dict(all_rows),{b:True,cached:False})
            with patch.object(sc,"unavailable",return_value="无模型"),patch.object(self.lib,"try_acquire_generation_slot",side_effect=AssertionError):
                self.assertEqual(act("ignore",[cached,cached]).json(),{"count":1})
            self.assertEqual(act("regenerate",[cached]).status_code,409)
            self.assertEqual(old,self.pc.read_manifest(self.lib.chunk_manifest_path(self.book,self.variant,0,0)))
            self.assertEqual(self.client.get(api+"?selection=true").json(),[b])
            self.assertEqual(act("regenerate",[a,b]).status_code,409)
            self.assertTrue(self.lib.try_acquire_generation_slot())
            review_coord.set_active(ledger)
            try:
                for heard,want in [("wrong","failed"),(self.lines[1],"succeeded")]:
                    request=dict(action="regenerate",tokens=[b],max_attempts=2)
                    self.assertEqual(self.client.post(api,json=dict(request,max_attempts=0)).status_code,422)
                    submission=self.client.post(api,json=request)
                    self.assertEqual(submission.status_code,200,submission.text)
                    url_run=api+"?failed_only=true&run_id="+submission.json()["run_id"]
                    self.assertEqual(self.client.get(url_run).json()["regen"]["done"],0)
                    with patch.object(sc,"recognize",return_value=heard) as detector:
                        quality_regen.run_pending(self.lib,nonces=ledger.regen_requests[-1][1])
                    self.assertEqual(detector.call_count,2 if want=="failed" else 1)
                    finished=self.client.get(url_run).json()
                    self.assertEqual(finished["regen"]["done"],1)
                    self.assertEqual(len(finished["items"]),int(want=="failed"))
                    with closing(self.pc.get_pool()._checkpoint_connection()) as db:
                        reg=quality_regen._regen(db,b)
                        self.assertEqual(reg["state"],want,reg["error"])
                        events=list(map(tuple,db.execute("SELECT chapter,chunk,position,generation FROM audio_changes")))
                    now=self.pc.read_manifest(self.lib.chunk_manifest_path(self.book,self.variant,0,0))
                    self.assertEqual(events,[] if want=="failed" else [(0,0,1,now["pool_generation"])])
                    if want=="failed":
                        candidate=self.client.get(api).json()["items"][0]
                        self.assertEqual(candidate["candidate_heard"],"wrong")
                        url=api+"/"+b+"/audio?candidate="+candidate["candidate"]
                        self.assertTrue(self.client.get(url).content.startswith(b"RIFF"))
                        if manual:
                            self.lib.release_generation_slot()
                            try:
                                body=dict(action="adopt",tokens=[b],candidate=candidate["candidate"])
                                adopted=self.client.post(api,json=body)
                                self.assertEqual(adopted.status_code,200,adopted.text)
                                self.assertNotEqual(self.client.post(api,json=body).status_code,200)
                                with closing(self.pc.get_pool()._checkpoint_connection()) as db:
                                    self.assertEqual(db.execute("SELECT position FROM audio_changes").fetchall()[0][0],1)
                            finally:
                                self.assertTrue(self.lib.try_acquire_generation_slot())
                            break
                    else:
                        self.assertEqual(self.client.get(url).status_code,404)
                    self.assertEqual([i for i,(p,q) in enumerate(zip(old["pool"]["parts"],now["pool"]["parts"]))
                                      if p["asset_id"]!=q["asset_id"]],[] if want=="failed" else [1])
            finally:
                review_coord.clear_active(ledger)
                self.lib.release_generation_slot()
            with patch.object(sc,"recognize",side_effect=AssertionError("unchanged assets must be cached")):
                sc.after_batch([dict(book_id=self.book,variant_id=self.variant,chapters=[0])],
                               threading.Event(),lambda progress:None)
                wait_done()
                self.assertEqual(sc.status()["cached"],3)
                self.assertEqual(sc.status()["percent"],100)
            self.assertEqual(self.client.get(api).json()["counts"],{"ignored":1,"approved":1,"replaced":1})
            self.assertEqual(self.client.get(api).json()["items"],[])
            self.assertTrue(sc.matches("你，好！Ａ", "你好a"))
            self.assertFalse(sc.matches("你好","你"))

    def test_real_batch_approves_and_regenerates_only_at_task_tail(self):
        import threading
        from dataclasses import replace
        from types import SimpleNamespace
        from novel_tts.assets import store
        from novel_tts.assets.model import VoiceAsset
        from novel_tts.platform import audio
        self.cp.release();self.hard_store.remove(self.hard_key)
        voice=VoiceAsset("testvoice","Test","preset",engine_hint="mock");store.save(voice);voice=store.load(voice.voice_id)
        gate=threading.Event();entered=threading.Event();self.addCleanup(gate.set)
        calls=[];stage=["normal"];errors=[]
        def generate(jobs,**kw):
            calls.extend((stage[0],t,kw["sampling"].seed) for t,_ in jobs)
            if stage[0]=="normal" and any("Other" in t for t,_ in jobs):
                entered.set()
                if not gate.wait(6):raise RuntimeError("test gate timeout")
            return [self.tone((.44 if stage[0]=="normal" and "Slow" in t else .25)*self.quality.spoken_units(t))
                     *(.6 if stage[0]=="regen" else 1) for t,_ in jobs]
        engine=SimpleNamespace(name="mock",version="batch-tail",synthesize_batch=generate)
        checker=self.quality.check_audio
        def qc(w,sr,t,*args,**kw):return checker(w,sr,t,check_edges=False,check_repetition=False)
        profile=next(p for p in audio.reader_profiles() if p["format"]=="wav")
        from novel_tts.services import quality_regen
        original_run=quality_regen.run_pending
        def regen(*args,**kw):
            self.assertEqual(batch["status"],"done")
            self.assertIsNot(threading.current_thread(),th)
            stage[0]="regen";return original_run(*args,**kw)
        with (patch.object(self.synth,"_engine_for",return_value=engine),
              patch.object(self.synth.quality,"check_audio",side_effect=qc),
              patch.object(self.synth,"_slow_rate",side_effect=lambda w,t,sr:.44 if stage[0]=="normal" and "Slow" in t else None),
              patch.object(self.synth,"settings",replace(self.synth.settings,batch_size=32)),
              patch.object(self.lib,"_reader_window_chars",return_value=1),
              patch.object(self.lib.estimate_service,"ensure_calibration",return_value=None),
              patch.object(self.lib.estimate_service,"record_manifest",return_value=None),
              patch.object(self.lib,"_JOBS",{}),
              patch.object(quality_regen,"run_pending",side_effect=regen),
              patch.dict("os.environ",NOVEL_TTS_SENTENCE_VARIANTS="1")):
            self.assertTrue(self.lib.try_acquire_generation_slot())
            job,ctx=self.lib._prepare_book_job(self.book,[0,1],voice,1.,False,"mock",profile)
            job["sampling"]={"seed":42};job["auto_markup"]=False
            self.lib._save_job(self.book,self.variant,job)
            batch=dict(id="active-tdd-batch",status="running",items=[dict(book_id=self.book,status="pending")])
            stop=threading.Event()
            def work():
                try:self.lib._run_batch(batch,stop,[ctx],voice,1.,"mock",profile)
                except BaseException as e:errors.append(e)
            th=threading.Thread(target=work);th.start()
            try:
                self.assertTrue(entered.wait(8),(batch,calls))
                row=self.row("slow_pending");self.assertTrue(row["approve_available"]);self.approve(row)
                history=self.client.get("/api/v1/reader/batch/quality-issues?status=manual_approved").json()["items"][0]
                self.assertTrue(history["regenerate_available"])
                res=self.client.post("/api/v1/reader/batch/quality-issues/regenerate",
                    json={"items":[dict(id=history["id"],token=history["regenerate_token"])]})
                self.assertEqual(res.status_code,200,res.text)
                self.assertTrue(all(label=="normal" for label,_,_ in calls))
                self.assertEqual(self.client.get("/api/v1/reader/batch/quality-issues?status=manual_approved").json()["items"][0]["regenerate_status"],"queued")
            finally:
                gate.set();th.join(12)
                if th.is_alive():stop.set();th.join(5)
            self.assertFalse(th.is_alive());self.assertEqual(errors,[])
            self.assertEqual(batch["status"],"done",batch)
            for _ in range(500):
                if not self.lib.generation_slot_reserved():break
                threading.Event().wait(.01)
            self.assertFalse(self.lib.generation_slot_reserved())
            self.assertEqual(len([x for x in calls if x[0]=="normal"]),4,calls)
            self.assertEqual(len([x for x in calls if x[0]=="regen"]),1,calls)
            self.assertIn("Slow",calls[-1][1])
            self.assertEqual(job["task_sentences_done"],4)
            history=self.client.get("/api/v1/reader/batch/quality-issues?status=manual_approved").json()["items"][0]
            self.assertEqual(history["regenerate_status"],"succeeded",history)
            self.assertEqual(batch["retry_soft_pending"],0)


    def test_old_soft_token_rejected_if_candidate_changes_during_read(self):
        row=self.row("slow_pending");pool=self.cp.pool
        old=pool.checkpoint_get
        changed=[]
        def race(*args,**kwargs):
            if not changed:
                changed.append(True)
                pool.advance_slow([dict(checkpoint=self.cp.info,ident=(1,0),meta=self.soft)],43,
                    pcm=self.tone(.42*self.quality.spoken_units(self.softtext)),rate=.42)
            return old(*args,**kwargs)
        # advance_slow itself prepares via checkpoint_get; sentinel set first.
        with patch.object(pool,"checkpoint_get",side_effect=race):
            self.approve(row,409)
        self.assertEqual(self.count_audits(),0)
        current=self.row("slow_pending")
        self.assertNotEqual(current["approve_token"],row["approve_token"])
        self.approve(current)
        self.assertEqual(self.cp.get_any((1,0))["seed"],43)

    def test_queued_pending_regeneration_stops_and_resumes_new_seed(self):
        import threading
        from types import SimpleNamespace
        from novel_tts.services import review_coord,quality_regen
        from novel_tts.assets.model import VoiceAsset
        self.approve(self.row("slow_pending"));old=self.cp.get_any((1,0))["asset_id"]
        history=lambda:self.client.get("/api/v1/reader/batch/quality-issues?status=manual_approved").json()["items"][0]
        self.assertTrue(self.lib.try_acquire_generation_slot())
        ledger=self.fs.RetryFailures(self.lib._failure_file());review_coord.set_active(ledger)
        stop=threading.Event();calls=[];pause=[True]
        def generate(jobs,**kw):
            calls.extend((t,kw["sampling"].seed) for t,_ in jobs)
            if pause[0]:
                stop.set()
                return [self.tone(.15) for _ in jobs]
            return [self.tone(.25*self.quality.spoken_units(t))*.6 for t,_ in jobs]
        engine=SimpleNamespace(name="mock",synthesize_batch=generate)
        checker=self.quality.check_audio
        def qc(w,sr,t,*a,**kw):return checker(w,sr,t,check_edges=False,check_repetition=False)
        voice=VoiceAsset("testvoice","Test","preset",engine_hint="mock")
        with (patch.object(quality_regen,"_load_model",return_value=(engine,voice,1.,24000,self.synth.SamplingParams.coerce({"seed":42}))),
              patch.object(self.synth.quality,"check_audio",side_effect=qc),
              patch.object(self.synth,"_slow_rate",return_value=None)):
            try:
                row=history()
                response=self.client.post("/api/v1/reader/batch/quality-issues/regenerate",
                                         json={"items":[dict(id=row["id"],token=row["regenerate_token"])]})
                self.assertEqual(response.status_code,200,response.text)
                stop.set();quality_regen.run_pending(self.lib,stop.is_set,nonces=ledger.regen_requests[-1][1])
                self.assertEqual(calls,[]);self.assertEqual(history()["regenerate_status"],"queued")
                stop.clear();quality_regen.run_pending(self.lib,stop.is_set,nonces=ledger.regen_requests[-1][1])
                self.assertTrue(stop.is_set());self.assertEqual(history()["regenerate_status"],"queued")
                self.assertEqual(self.cp.get_any((1,0))["asset_id"],old)
                pause[0]=False;stop.clear();quality_regen.run_pending(self.lib,stop.is_set,nonces=ledger.regen_requests[-1][1])
                self.assertEqual([seed for _,seed in calls],[43,44])
                self.assertEqual(history()["regenerate_status"],"succeeded")
                self.assertNotEqual(self.cp.get_any((1,0))["asset_id"],old)
                self.assertEqual(self.cp.get_any((2,0))["asset_id"],self.good["asset_id"])
                self.assertFalse(self.lib.chunk_manifest_path(self.book,self.variant,0,0).is_file())
            finally:
                review_coord.clear_active(ledger);self.lib.release_generation_slot()



def load_tests(loader,tests,pattern):
    return unittest.TestSuite(ManualQualityTests(name) for name in (
        "test_sense_ignore_all_pages","test_sense_single_reading_homophones","test_sense_published_review_and_replace",
        "test_sense_candidate_adoption",
        "test_soft_stop_guard_atomic_approval_and_idempotent","test_soft_alias_does_not_affect_other_book",
        "test_hard_exact_pcm_private_and_replay_after_retire_failure","test_hard_no_eos_old_diagnostic_and_silence_denied",
        "test_terminal_with_provenance_and_legacy_denial","test_reference_existing_exact_and_no_write_without_click",
        "test_actual_stream_stop_approve_resume_publish_and_published_reference",
         "test_active_hard_and_soft_approval_during_real_tail_gpu_call","test_inflight_soft_alias_independent_manual_winner",
         "test_regenerate_queue_failed_then_success_crash_replay_replaces_only_selected",
         "test_real_batch_approves_and_regenerates_only_at_task_tail","test_old_soft_token_rejected_if_candidate_changes_during_read",
        "test_queued_pending_regeneration_stops_and_resumes_new_seed"))

