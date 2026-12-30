import sys
import tempfile
import unittest
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


@unittest.skipUnless(find_spec("numpy") and find_spec("soundfile"),"optional synthesis deps")
class LiveSynthTest(unittest.TestCase):
    def setUp(self):
        import numpy as np
        tmp=self.enterContext(tempfile.TemporaryDirectory())
        self.root=Path(tmp)
        src=str(Path(__file__).resolve().parents[1]/"synthesis"/"src")
        self.enterContext(patch.object(sys,"path",[src,*sys.path]))
        self.enterContext(patch.dict("os.environ",NOVEL_TTS_DATA_DIR=tmp,
            NOVEL_TTS_SENTENCE_VARIANTS="4",NOVEL_TTS_SHARED_POOL="1",
            NOVEL_TTS_CHECKPOINT_WORKERS="2",NOVEL_TTS_CHECKPOINT_QUEUE_ITEMS="64"))
        from novel_tts.services import synth,pool_corpus,live_synth
        self.synth,self.corpus,self.live=synth,pool_corpus,live_synth
        self.calls=[]
        def generate(jobs,**kwargs):
            texts=[t for t,_ in jobs]
            self.calls.append((texts,kwargs["sampling"].seed))
            return [np.full(1000+ord(t[0])%200,.1+(ord(t[0])%10)/100,dtype=np.float32) for t in texts]
        self.engine=SimpleNamespace(name="mock",synthesize_batch=generate)
        self.voice=synth.VoiceAsset("test","test","preset")
        self.options=dict(profile={"format":"wav","bitrate":0},auto_markup=False,sampling={"seed":42})
        self.enterContext(patch.object(synth,"settings",replace(synth.settings,batch_size=32)))
        self.enterContext(patch.object(synth,"_engine_for",return_value=self.engine))
        self.enterContext(patch.object(synth.quality,"check_audio",return_value=synth.quality.QualityReport()))
        self.enterContext(patch.object(synth.quality,"seed_retries",return_value=0))
        self.enterContext(patch.object(synth,"_slow_rate",return_value=None))

    def test_first_then_real_batch_shared_reuse_and_metadata_hit(self):
        self.assertIsNone(self.live.live_lookup("首句。",self.voice,**self.options))
        self.assertEqual(self.calls,[])
        first=[]
        self.live.live_synthesize(["首句。"],self.voice,on_result=lambda i,r:first.append(r),**self.options)
        self.assertEqual(self.calls,[(["首句。"],42)])
        self.assertIsNone(first[0].audio)
        self.assertEqual(len(self.live.live_audio(first[0])),first[0].sample_count)
        texts=[chr(0x4e00+i)+"句。" for i in range(32)]
        results=[]
        outcome=self.live.live_synthesize(texts,self.voice,on_result=lambda i,r:results.append((i,r)),**self.options)
        self.assertEqual(outcome["ready"],32)
        self.assertEqual(len(self.calls[1][0]),32)
        self.assertTrue(all(r.audio is None for _,r in results))
        self.assertEqual(list(self.root.rglob("*.part")),[])
        self.calls.clear()
        hit=self.live.live_lookup("首句。",self.voice,**self.options)
        self.assertTrue(hit.cached)
        self.assertEqual(hit.pool_recipe["parts"][0]["asset_id"],first[0].pool_recipe["parts"][0]["asset_id"])
        self.assertEqual(self.calls,[])
        # Formal Batch at same actual slot/config hits the live shared BLOB.
        pool=self.corpus.get_pool()
        def lookup(reqs,rate):
            return pool.lookup(reqs,rate,fmt="wav",bitrate=0)
        done=[]
        self.synth.synthesize_groups_streaming([["首句。"]],self.voice,auto_markup=False,
            sampling={"seed":42},partial_dir=self.root/"formal"/"partial",group_keys=[(0,0)],
            checkpoint_factory=lambda *a:self.corpus.pending_chunk(*a,fmt="wav",bitrate=0),
            previous_parts=lookup,on_group=lambda i,r:done.append(r))
        self.assertEqual(self.calls,[])
        self.assertEqual(done[0].pool_recipe["parts"][0]["asset_id"],first[0].pool_recipe["parts"][0]["asset_id"])

    def test_full_window_prior_cache_not_fresh_alias(self):
        # Promote one actual preexisting shared asset. A different window
        # contains a truly cached item, two aliases of a fresh item, and
        # another missing item. Only historical hits are immediately playable.
        previous=[]
        self.live.live_synthesize(["旧语料。"],self.voice,variant_locations=[1],
            on_result=lambda _,r:previous.append(r),**self.options)
        self.calls.clear()
        events=[]
        generate=self.engine.synthesize_batch
        def record(jobs,**kwargs):
            events.append(("gpu",[t for t,_ in jobs]))
            return generate(jobs,**kwargs)
        self.engine.synthesize_batch=record
        out={}
        def emit(i,r):
            out[i]=r
            events.append(("ready",i,r.cached,r.available_immediately))
        outcome=self.live.live_synthesize(["旧语料。","新句。","新句。","另句。"],self.voice,
            on_result=emit,**self.options)
        self.assertEqual(outcome["ready"],4)
        self.assertEqual(self.calls,[(["新句。","另句。"],42)])
        first_gpu=next(i for i,v in enumerate(events) if v[0]=="gpu")
        self.assertIn(("ready",0,True,True),events[:first_gpu])
        self.assertTrue(out[0].cached and out[0].available_immediately)
        for i in (1,2,3):
            self.assertFalse(out[i].cached)
            self.assertFalse(out[i].available_immediately)
        self.assertEqual(out[1].pool_recipe["parts"][0]["asset_id"],out[2].pool_recipe["parts"][0]["asset_id"])
        # A repeat window is now genuinely historical; no extra GPU calls.
        self.calls.clear()
        again=[]
        self.live.live_synthesize(["旧语料。","新句。","新句。","另句。"],self.voice,
            on_result=lambda i,r:again.append(r),**self.options)
        self.assertEqual(self.calls,[])
        self.assertTrue(all(r.cached and r.available_immediately for r in again))

    def test_unknown_location_reuses_actual_alternate_but_exact_slot_does_not(self):
        old=[]
        self.live.live_synthesize(["变体。"],self.voice,variant_locations=[1],
                                  on_result=lambda i,r:old.append(r),**self.options)
        self.assertEqual(self.calls[0][1],43)
        self.calls.clear()
        hit=self.live.live_lookup("变体。",self.voice,**self.options)
        self.assertIsNotNone(hit)
        self.assertTrue(hit.cached)
        self.assertEqual(hit.pool_recipe["parts"][0]["variant_slot"],1)
        self.assertEqual(hit.pool_recipe["parts"][0]["asset_id"],old[0].pool_recipe["parts"][0]["asset_id"])
        self.assertIsNone(self.live.live_lookup("变体。",self.voice,variant_locations=[0],**self.options))
        self.assertEqual(self.calls,[])

    def test_noncontiguous_context_no_invented_neighbors_and_failure(self):
        seen=[]
        original=self.synth._annotate_flat_sentences
        def spy(flat,*args,**kwargs):
            seen.append(flat)
            return original(flat,*args,**kwargs)
        def qc(piece,rate,text):
            return self.synth.quality.QualityReport(ok="失败" not in text,
                issues=["mock_bad"] if "失败" in text else [])
        done=[]; failed=[]
        with patch.object(self.synth,"_uses_inline_markup",return_value=True),                 patch.object(self.synth,"_annotate_flat_sentences",side_effect=spy),                 patch.object(self.synth.quality,"check_audio",side_effect=qc):
            result=self.live.live_synthesize(["当前甲。","失败乙。"],self.voice,
                contexts=[("前甲。","后甲。"),("前乙。","后乙。")],
                profile=self.options["profile"],sampling={"seed":42},auto_markup=True,
                on_result=lambda i,r:done.append(i),on_failed=lambda i,d:failed.append((i,d)))
        self.assertEqual(seen,[["前甲。","当前甲。","后甲。"],["前乙。","失败乙。","后乙。"]])
        self.assertEqual(done,[0])
        self.assertEqual([i for i,_ in failed],[1])
        self.assertEqual(result["failed"],1)
        self.assertEqual(result["ready"],1)

    def test_mixed_window_empty_spoken_groups_never_abort_normal_groups(self):
        punctuation={0:"……",5:"！！！",11:"？！",19:"——",30:"。"}
        texts=[punctuation.get(i,chr(0x4e00+i)+"测试。") for i in range(32)]
        done={};failed={}
        result=self.live.live_synthesize(texts,self.voice,
            on_result=lambda i,r:done.update({i:r}),
            on_failed=lambda i,d:failed.update({i:d}),**self.options)
        self.assertEqual((result["ready"],result["failed"],result["missing"]),(27,5,0))
        self.assertEqual(set(failed),set(punctuation))
        self.assertTrue(all(d["reason"]=="empty_spoken_text" and d["attempts"]==0 for d in failed.values()))
        self.assertEqual(set(done),set(range(32))-set(punctuation))
        self.assertEqual(len(self.calls),1)
        self.assertEqual(set(self.calls[0][0]),{texts[i] for i in done})
        self.assertTrue(all(r.pool_recipe and len(self.live.live_audio(r))==r.sample_count for r in done.values()))
        self.assertFalse(any(self.live.live_lookup(t,self.voice,**self.options) for t in punctuation.values()))
        self.assertEqual(self.corpus.get_pool().stats()["pending_refs"],0)
        from contextlib import closing
        with closing(self.live._connect()) as db:self.assertEqual(db.execute("SELECT COUNT(*) FROM live_recipes").fetchone()[0],27)

    def test_all_empty_spoken_groups_no_pool_or_gpu(self):
        failed=[]
        r=self.live.live_synthesize(["……","？","——"],self.voice,
            on_failed=lambda i,d:failed.append((i,d)),**self.options)
        self.assertEqual((r["ready"],r["failed"],r["missing"]),(0,3,0))
        self.assertEqual([i for i,d in failed],[0,1,2])
        self.assertTrue(all(d["reason"]=="empty_spoken_text" for i,d in failed))
        self.assertEqual(self.calls,[])
        self.assertIsNone(self.corpus.get_pool())

    def test_live_metadata_publish_failure_only_one_group_and_retry_checkpoint(self):
        import sqlite3
        from contextlib import closing
        connect=self.live._connect
        fault=[True]
        def fail_first_publish(create=False):
            if create and fault[0]:
                fault[0]=False
                # pool.publish already committed refs; no live metadata yet.
                raise sqlite3.OperationalError("isolated injected live metadata transaction fault")
            return connect(create)
        texts=["甲测试。","乙测试。","丙测试。"]
        ready={};failed={}
        with patch.object(self.live,"_connect",side_effect=fail_first_publish),self.assertLogs(self.live.logger,level="WARNING"):
            out=self.live.live_synthesize(texts,self.voice,
                on_result=lambda i,r:ready.update({i:r}),
                on_failed=lambda i,d:failed.update({i:d}),**self.options)
        self.assertEqual((out["ready"],out["failed"],out["missing"]),(2,1,0))
        i=next(iter(failed))
        self.assertEqual(failed[i]["reason"],"live_publish_failed")
        self.assertEqual(set(ready),{0,1,2}-{i})
        pool=self.corpus.get_pool()
        self.assertEqual(pool.stats()["pending_refs"],1)
        with closing(self.live._connect()) as db:self.assertEqual(db.execute("SELECT COUNT(*) FROM live_recipes").fetchone()[0],2)
        self.calls.clear()
        retried=[]
        r=self.live.live_synthesize([texts[i]],self.voice,on_result=lambda _,value:retried.append(value),**self.options)
        self.assertEqual(r["ready"],1)
        self.assertEqual(self.calls,[]) # exact checkpoint, no duplicate generation
        self.assertEqual(pool.stats()["pending_refs"],0)
        self.assertEqual(pool.stats()["references"],3)
        self.assertEqual(len(self.live.live_audio(retried[0])),retried[0].sample_count)
        with closing(self.live._connect()) as db:self.assertEqual(db.execute("SELECT COUNT(*) FROM live_recipes").fetchone()[0],3)

    def test_live_compose_failure_isolated_formal_error_propagates(self):
        cls=self.corpus.PendingChunk
        compose=cls.compose
        fault=[True]
        def fail_first_compose(checkpoint,*args,**kwargs):
            if fault[0]:
                fault[0]=False
                raise ValueError("isolated injected recipe assembly fault")
            return compose(checkpoint,*args,**kwargs)
        texts=["甲字。","乙字。","丙字。"]
        ready={};failed={}
        with patch.object(cls,"compose",fail_first_compose),self.assertLogs("novel_tts.services.synth",level="WARNING"):
            result=self.live.live_synthesize(texts,self.voice,
                on_result=lambda i,r:ready.update({i:r}),
                on_failed=lambda i,d:failed.update({i:d}),**self.options)
        self.assertEqual((result["ready"],result["failed"],result["missing"]),(2,1,0))
        i=next(iter(failed))
        self.assertEqual(failed[i]["reason"],"live_recipe_assemble_failed")
        self.assertEqual(self.corpus.get_pool().stats()["pending_refs"],1)
        self.calls.clear()
        self.assertEqual(self.live.live_synthesize([texts[i]],self.voice,**self.options)["ready"],1)
        self.assertEqual(self.calls,[])
        self.assertEqual(self.corpus.get_pool().stats()["pending_refs"],0)
        fault[0]=True
        with patch.object(cls,"compose",fail_first_compose),self.assertRaisesRegex(ValueError,"injected recipe assembly"):
            self.synth.synthesize_groups_streaming([["正式书测试。"]],self.voice,
                auto_markup=False,sampling={"seed":42},partial_dir=self.root/"formal"/"partial",
                group_keys=[(0,0)],checkpoint_factory=lambda *a:self.corpus.pending_chunk(*a,fmt="wav",bitrate=0),
                on_group=lambda *a:None)

    def test_stop_durable_and_retire_only_live_refs(self):
        self.enterContext(patch.object(self.synth,"settings",replace(self.synth.settings,batch_size=2)))
        out=[]
        result=self.live.live_synthesize(["甲。","乙。","丙。","丁。"],self.voice,
            should_stop=lambda:bool(self.calls),on_result=lambda i,r:out.append(r),**self.options)
        self.assertTrue(result["stopped"])
        self.assertEqual(len(out),2)
        self.assertEqual(len(self.calls),1)
        pool=self.corpus.get_pool()
        pool.publish("formal","1",out[0].pool_recipe)
        from contextlib import closing
        with closing(self.live._connect()) as db,db:
            db.execute("UPDATE live_recipes SET accessed=0")
        self.assertEqual(self.live.prune_live(ttl_days=1),2)
        self.assertTrue(pool.has_owner("formal","1"))
        pool.gc(False)
        self.assertEqual(len(pool.read(out[0].pool_recipe)),out[0].sample_count)
