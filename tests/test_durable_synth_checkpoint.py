import sys
import tempfile
import unittest
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


@unittest.skipUnless(find_spec("numpy") and find_spec("soundfile"),"optional synthesis deps")
class DurableSynthCheckpointTest(unittest.TestCase):
    def setUp(self):
        import numpy as np
        tmp=self.enterContext(tempfile.TemporaryDirectory())
        self.root=Path(tmp)
        src=str(Path(__file__).resolve().parents[1]/"synthesis"/"src")
        self.enterContext(patch.object(sys,"path",[src,*sys.path]))
        self.enterContext(patch.dict("os.environ",NOVEL_TTS_DATA_DIR=tmp,
            NOVEL_TTS_SENTENCE_VARIANTS="1",NOVEL_TTS_SHARED_POOL="1",
            NOVEL_TTS_CHECKPOINT_WORKERS="2",NOVEL_TTS_CHECKPOINT_QUEUE_ITEMS="4"))
        from novel_tts.services import synth,pool_corpus
        self.synth,self.corpus=synth,pool_corpus
        self.calls=[]
        def generate(jobs,**kwargs):
            self.calls.extend(t for t,_ in jobs)
            return [np.full(1000+len(t),.1+(sum(map(ord,t))%10)/100,dtype=np.float32) for t,_ in jobs]
        self.engine=SimpleNamespace(name="mock",synthesize_batch=generate)
        self.voice=synth.VoiceAsset("test","test","preset")
        self.enterContext(patch.object(synth,"settings",replace(synth.settings,batch_size=2)))
        self.enterContext(patch.object(synth,"_engine_for",return_value=self.engine))
        self.enterContext(patch.object(synth.quality,"check_audio",return_value=synth.quality.QualityReport()))
        self.enterContext(patch.object(synth.quality,"seed_retries",return_value=0))
        self.enterContext(patch.object(synth,"_slow_rate",return_value=None))

    def factory(self,*args):
        return self.corpus.pending_chunk(*args,fmt="wav",bitrate=0)

    def test_only_missing_hundred_characters_are_corrected_checked_and_generated(self):
        from novel_tts.services import sense_check,failure_store
        lines=["银行"+"甲"*97+"。" for _ in range(100)]
        options=dict(groups=[lines],voice=self.voice,auto_markup=False,
                     partial_dir=self.root/"book",group_keys=[(0,0)],checkpoint_factory=self.factory,
                     sampling={"seed":42})
        self.synth.synthesize_groups_streaming(**options,retry_targets={0:{(i,0) for i in range(99)}})
        self.calls.clear()
        expected=lines[0].replace("银行","银航")
        checked=[];rewritten=[];counts=[];results=[]
        rules=SimpleNamespace(search=lambda text:True,rewrite=lambda text:rewritten.append(text) or expected)
        ledger=failure_store.RetryFailures(self.root/"failures.sqlite3")
        with (patch.object(sense_check,"recognize_many",return_value={0:expected}) as recognize,
              patch.object(sense_check,"matches",side_effect=lambda text,heard:checked.append(text) or text==heard),
              patch.object(self.synth.quality,"check_audio",return_value=self.synth.quality.QualityReport()) as qc):
            self.synth.synthesize_groups_streaming(**options,pronouncers=[rules],on_corrected=counts.append,
                retry_failures=ledger,sense_retries=1,qc_retries=1,on_group=lambda i,r:results.append(r))
        self.assertEqual(len(results),1)
        self.assertEqual(rewritten,[lines[99]])
        self.assertEqual(counts,[1])
        self.assertEqual(self.calls,[expected])
        self.assertEqual(checked,[expected])
        self.assertEqual(sum(len(c.args[0]) for c in recognize.call_args_list),1)
        self.assertEqual([c.args[2] for c in qc.call_args_list],[expected])

    def test_resume_without_rules_preserves_prior_corrected_audio(self):
        lines=["银行营业。","银行关门。"]
        results=[]
        options=dict(groups=[lines],voice=self.voice,auto_markup=False,
                     partial_dir=self.root/"book",group_keys=[(0,0)],checkpoint_factory=self.factory,
                     sampling={"seed":42},on_group=lambda i,r:results.append(r))
        rules=SimpleNamespace(search=lambda text:True,rewrite=lambda text:text.replace("银行","银航"))
        self.synth.synthesize_groups_streaming(**options,pronouncers=[rules],retry_targets={0:{(0,0)}})
        self.assertEqual(self.calls,["银航营业。"])
        pool=self.corpus.get_pool()
        with pool._tx() as db:
            prior=db.execute("SELECT asset FROM pending_parts WHERE sentence=0").fetchone()[0]
        self.calls.clear()
        self.synth.synthesize_groups_streaming(**options)
        self.assertEqual(self.calls,["银行关门。"])
        self.assertEqual([x.text for x in results[0].segments],["银航营业。","银行关门。"])
        self.assertEqual(results[0].reusable_parts[0]["asset_id"],prior)
        results[0].pending_checkpoint.release()
        with pool._tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM pending_readings").fetchone()[0],0)

    def test_regeneration_scope_excludes_old_queued_running_and_prepared(self):
        from novel_tts.services import quality_regen as regen
        pool=self.corpus.get_pool(create=True)
        with pool._tx() as db:
            for nonce,state in (("a","queued"),("b","running"),("c","prepared"),("new","queued")):
                db.execute("INSERT INTO quality_regenerations(token,nonce,state,expected_asset,requested_at,updated_at) VALUES(?,?,?,'asset','now','now')",(nonce,nonce,state))
        with patch.object(regen,"_finish_prepared") as replay:
            regen.run_pending(None,lambda:True,nonces=("new",))
            replay.assert_not_called()
        self.assertEqual([r["nonce"] for r in regen._claim(pool,("new",))],["new"])
        with patch.object(regen,"_current",("质检",("new",))):
            self.assertEqual(regen.progress(),dict(kind="质检",total=1,done=0,passed=0,failed=0,remaining=1,running=True))
            with pool._tx() as db:
                db.execute("UPDATE quality_regenerations SET state='succeeded' WHERE nonce='new'")
            self.assertEqual(regen.progress(),dict(kind="质检",total=1,done=1,passed=1,failed=0,remaining=0,running=True))
        with pool._tx() as db:
            self.assertEqual(dict(db.execute("SELECT nonce,state FROM quality_regenerations")),
                             dict(a="queued",b="running",c="prepared",new="succeeded"))

    def test_tail_slow_stop_keeps_best_qc_passed_candidate(self):
        import numpy as np
        initial=np.ones(100,dtype=np.float32)
        better=np.full(100,2,dtype=np.float32)
        report=self.synth.quality.QualityReport()
        raw=dict(index=0,text="slow",voice=self.voice,piece=initial,report=report,
                 mode="slow",rate=5.0,seed=43,seed_history=[42,43],budget=1)
        with patch.object(self.synth,"_generate_isolated",return_value=([(0,better,None)],True)), \
             patch.object(self.synth,"_slow_rate",return_value=3.0):
            seeds={}
            result,n,stopped=self.synth._retry_failed_pieces([raw],self.engine,
                speed=1.0,sample_rate=24000,params=self.synth.SamplingParams.coerce({"seed":42}),
                batch_size=2,deferred=[],resolved_seeds=seeds,keep_valid_on_stop=True)
        self.assertTrue(stopped)
        self.assertEqual(n,1)
        self.assertEqual(seeds,{0:44})
        np.testing.assert_array_equal(result[0],better)

    def test_cross_book_alias_direct_recipe_and_no_part(self):
        import numpy as np
        results=[]
        scopes=[self.root/"book-a"/"partial",self.root/"book-b"/"partial"]
        with patch.object(self.corpus.PendingChunk,"read",side_effect=AssertionError("no decode during metadata assembly")):
            outcome=self.synth.synthesize_groups_streaming(
                [["甲。","乙乙。"],["甲。","丙丙丙。"]],self.voice,auto_markup=False,
                partial_dirs=scopes,group_keys=[(0,0),(0,0)],checkpoint_factory=self.factory,
                sampling={"seed":42},on_group=lambda i,r:results.append((i,r)))
        self.assertEqual(outcome["parts"],4)
        self.assertEqual(self.calls.count("甲。"),1)
        self.assertEqual(len(results),2)
        self.assertEqual(list(self.root.rglob("*.part")),[])
        pool=self.corpus.get_pool()
        results=dict(results)
        self.assertEqual(results[0].pool_recipe["parts"][0]["asset_id"],
                         results[1].pool_recipe["parts"][0]["asset_id"])
        for i,result in results.items():
            self.assertIsNone(result.audio)
            self.assertEqual(result.pool_recipe["count"],result.sample_count)
            ck=result.pending_checkpoint
            decoded=pool.read(result.pool_recipe)
            self.assertEqual(len(decoded),result.sample_count)
            expected=np.zeros(result.sample_count,dtype=np.float32)
            for j,p in enumerate(result.pool_recipe["parts"]):
                piece=ck.read(ck.get_any((j,0)))
                expected[p["start"]:p["start"]+p["count"]]=piece
            np.testing.assert_array_equal(decoded,expected*np.float32(result.pool_gain))
            self.assertAlmostEqual(result.duration_sec,round(result.sample_count/result.sample_rate,3))
            self.assertEqual(ck.get_any((0,0))["seed"],42)
            pool.publish("final-"+str(i),"1",result.pool_recipe)
            ck.release()
        self.assertEqual(pool.stats()["pending_refs"],0)
        self.assertEqual(pool.stats()["assets"],3)

    def test_single_oversized_pcm_isolated(self):
        from threading import Event
        from novel_tts.engines import performance
        from novel_tts.services.checkpoint_adapter import PendingEncoder
        gate=Event()
        performance.reset_pipeline()
        encoder=PendingEncoder()
        encoder.max_bytes=10  # numerical test, no actual audio allocated
        try:
            encoder.submit(lambda:gate.wait(2),20,lambda _:None)
            active=performance.snapshot()["pipeline"]["checkpoint"]
            self.assertEqual(active["inflight_tasks"],1)
            self.assertEqual(active["inflight_pcm_bytes"],20)
            self.assertTrue(active["oversized_single_asset"])
            gate.set()
            encoder.wait_capacity(6,1,lambda _:None)
            encoder.submit(lambda:True,6,lambda _:None)
            encoder.drain(lambda _:None,all=True)
            data=performance.snapshot()["pipeline"]["checkpoint"]
            self.assertEqual(data["peak_pcm_bytes"],20)
            self.assertTrue(data["oversized_single_asset_seen"])
            self.assertFalse(data["oversized_single_asset"])
        finally:
            gate.set();encoder.shutdown();performance.finish_pipeline()

    def test_backpressure_actual_counts_and_alias_fanout_bound(self):
        import time
        from novel_tts.engines import performance
        performance.reset_pipeline()
        original=self.corpus.PendingChunk.put
        def slow(chunk,*args,**kwargs):
            time.sleep(.012)
            return original(chunk,*args,**kwargs)
        with patch.object(self.corpus.PendingChunk,"put",slow):
            result=self.synth.synthesize_groups_streaming([["同句。"]]*10,self.voice,
                partial_dirs=[self.root/f"book-{i}"/"partial" for i in range(10)],
                group_keys=[(0,0)]*10,auto_markup=False,checkpoint_factory=self.factory)
        performance.finish_pipeline()
        data=performance.snapshot()["pipeline"]["checkpoint"]
        self.assertEqual(result["parts"],10)
        self.assertEqual(self.calls,["同句。"])
        self.assertEqual(data["produced_parts"],10)
        self.assertEqual(data["qc_generated_parts"],1)
        self.assertEqual(data["alias_parts"],9)
        self.assertEqual(data["committed_parts"],10)
        self.assertEqual(data["consumed_parts"],10)
        self.assertEqual(data["uncommitted_parts"],0)
        self.assertEqual(data["encoded_parts"],1)
        self.assertEqual(data["reused_asset_parts"],9)
        self.assertGreater(data["encoded_blob_bytes"],0)
        self.assertEqual(data["inflight_parts"],0)
        self.assertEqual(data["part_limit"],4)
        self.assertLessEqual(data["peak_parts"],4)
        self.assertLessEqual(data["peak_pcm_bytes"],data["pcm_byte_limit"])
        self.assertGreater(data["producer_wait_ms"],0)
        self.assertGreater(data["qc_generated_parts_per_sec"],0)
        self.assertGreater(data["committed_parts_per_sec"],0)

    def test_opus_direct_recipe_no_second_encode(self):
        import numpy as np
        from novel_tts.platform import audio
        if not audio.ffmpeg_available():
            self.skipTest("ffmpeg unavailable")
        results=[]
        def factory(*args):
            return self.corpus.pending_chunk(*args,fmt="opus",bitrate=24000)
        with patch.object(audio,"save_encoded",wraps=audio.save_encoded) as encode:
            result=self.synth.synthesize_groups_streaming([["甲。","乙乙。","甲。"]],self.voice,
                partial_dir=self.root/"partial",group_keys=[(0,0)],auto_markup=False,
                checkpoint_factory=factory,sampling={"seed":42},on_group=lambda i,r:results.append(r))
            self.assertEqual(result["parts"],3)
            self.assertEqual(encode.call_count,2)
            recipe=results[0].pool_recipe
            self.corpus.get_pool().publish("final","1",recipe)
            self.assertIsNone(results[0].audio)
            self.assertEqual(len(self.corpus.get_pool().read(recipe)),results[0].sample_count)
            results[0].pending_checkpoint.release()
            self.assertEqual(encode.call_count,2)  # final manifest publication no encode
        self.assertEqual(list(self.root.rglob("*.part")),[])

    def test_metadata_only_matches_old_gap_timeline_and_gain(self):
        import numpy as np
        from novel_tts.frontend.speech import SpeechUnit,SpeechPart
        units=[SpeechUnit("甲说乙。",[SpeechPart("甲说",kind="narration"),SpeechPart("乙。",kind="dialogue")]),
               SpeechUnit("丙。",[SpeechPart("丙。")])]
        opts=dict(groups=[["甲说乙。","丙。"]],voice=self.voice,auto_markup=False,
                  group_keys=[(0,0)],sampling={"seed":42})
        old=[];new=[]
        with patch.object(self.synth,"_unit_from_marked_sentence",side_effect=units):
            self.synth.synthesize_groups_streaming(**opts,partial_dir=self.root/"legacy",
                on_group=lambda i,r:old.append(r))
        with patch.object(self.synth,"_unit_from_marked_sentence",side_effect=units),                 patch.object(self.corpus.PendingChunk,"read",side_effect=AssertionError("no redundant decode")):
            self.synth.synthesize_groups_streaming(**opts,partial_dir=self.root/"durable",
                checkpoint_factory=self.factory,on_group=lambda i,r:new.append(r))
        a,b=old[0],new[0]
        self.assertIsNotNone(a.audio)
        self.assertIsNone(b.audio)
        self.assertEqual(a.sample_count,b.sample_count)
        self.assertEqual(a.segments,b.segments)
        self.assertEqual([(p["start"],p["count"]) for p in a.reusable_parts],
                         [(p["start"],p["count"]) for p in b.reusable_parts])
        gap=round(.06*b.sample_rate)
        self.assertEqual(b.reusable_parts[1]["start"],b.reusable_parts[0]["count"]+gap)
        ck=b.pending_checkpoint
        pieces=[ck.get_any((0,0)),ck.get_any((0,1)),ck.get_any((1,0))]
        expected_gain=10**(-3/20)/max(p["raw_peak"] for p in pieces)
        self.assertAlmostEqual(b.pool_gain,expected_gain)
        read=self.corpus.get_pool().read(b.pool_recipe)
        self.assertEqual(len(read),b.sample_count)
        self.assertTrue(np.all(read[b.reusable_parts[0]["count"]:b.reusable_parts[1]["start"]]==0))
        expected=np.concatenate([ck.read(pieces[0]),np.zeros(gap,dtype=np.float32),
                                 ck.read(pieces[1]),ck.read(pieces[2])])*np.float32(expected_gain)
        np.testing.assert_array_equal(read,expected)
        self.assertEqual(a.duration_sec,b.duration_sec)

    def test_stop_resume_and_selective_retry_without_raw(self):
        scope=self.root/"partial"
        completed=[];resolved=[];failures=[]
        options=dict(groups=[["甲。","乙乙。","末尾失败。"]],voice=self.voice,
            partial_dir=scope,group_keys=[(0,0)],auto_markup=False,
            checkpoint_factory=self.factory,on_group=lambda i,r:completed.append(r),
            on_failed_group=lambda i,d:failures.append(d),sampling={"seed":42})
        stopped=self.synth.synthesize_groups_streaming(**options,should_stop=lambda:bool(self.calls))
        self.assertTrue(stopped["stopped"])
        self.assertEqual(stopped["parts"],2)
        self.assertEqual(completed,[])
        self.assertEqual(list(self.root.rglob("*.part")),[])
        self.calls.clear()
        with patch.object(self.synth.quality,"check_audio",return_value=self.synth.quality.QualityReport(ok=False,issues=["terminal"])):
            failed=self.synth.synthesize_groups_streaming(**options)
        self.assertEqual(self.calls,["末尾失败。"])
        self.assertEqual(failed["failed"],1)
        self.assertEqual(completed,[])
        self.calls.clear()
        final=self.synth.synthesize_groups_streaming(**options,retry_targets={0:{(2,0)}},
            on_retry_resolved=lambda i,d:resolved.append(d))
        self.assertEqual(self.calls,["末尾失败。"])
        self.assertEqual(final["retry_resolved_parts"],1)
        self.assertTrue(resolved[0]["persisted"])
        self.assertEqual(len(completed),1)
        self.assertEqual(list(self.root.rglob("*.part")),[])

    def test_encoding_fault_commits_other_occurrences_and_resumes(self):
        scope=self.root/"partial"
        options=dict(groups=[["甲。","乙乙。","丙丙丙。"]],voice=self.voice,
            partial_dir=scope,group_keys=[(0,0)],auto_markup=False,checkpoint_factory=self.factory)
        original=self.corpus.PendingChunk.put
        def fail(chunk,ident,*args,**kwargs):
            if ident==(1,0):
                raise OSError("simulated codec write failure")
            return original(chunk,ident,*args,**kwargs)
        with patch.object(self.corpus.PendingChunk,"put",fail):
            with self.assertRaisesRegex(OSError,"codec write failure"):
                self.synth.synthesize_groups_streaming(**options)
        self.assertEqual(list(self.root.rglob("*.part")),[])
        self.calls.clear()
        result=self.synth.synthesize_groups_streaming(**options)
        self.assertEqual(result["parts"],3)
        self.assertNotIn("甲。",self.calls)
        self.assertIn("乙乙。",self.calls)
        self.assertEqual(list(self.root.rglob("*.part")),[])

    def test_legacy_part_readonly_compatibility(self):
        scope=self.root/"legacy"
        options=dict(groups=[["甲。","乙乙。","丙丙丙。"]],voice=self.voice,
            partial_dir=scope,group_keys=[(0,0)],auto_markup=False,sampling={"seed":42})
        stopped=self.synth.synthesize_groups_streaming(**options,should_stop=lambda:bool(self.calls))
        self.assertTrue(stopped["stopped"])
        files=list(self.root.rglob("*.part"))
        self.assertEqual(len(files),1)
        old=files[0].read_bytes()
        self.calls.clear(); results=[]
        resumed=self.synth.synthesize_groups_streaming(**options,checkpoint_factory=self.factory,
            on_group=lambda i,r:results.append(r))
        self.assertEqual(resumed["parts"],3)
        self.assertEqual(self.calls,["丙丙丙。"])
        self.assertEqual(files[0].read_bytes(),old)
        self.assertEqual(list(self.root.rglob("*.part")),files)
        self.assertIsNotNone(results[0].pool_recipe)
