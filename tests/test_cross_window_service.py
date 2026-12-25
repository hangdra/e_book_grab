"""Cross-window refill service integration: deterministic CPU mock, TEMP only."""
import os
import threading
import time
import unittest
from dataclasses import replace
from unittest.mock import patch

import numpy as np

from tests import test_tail_retry_markup_config_review as fixtures


class CrossWindowServiceTests(fixtures.Review):
    def setup_stream(self, stream, *, variants="1", qc=None, slow=None):
        self.stream_calls=[];self.legacy_calls=[];self.observed=[]
        self.enterContext(patch.dict(os.environ,NOVEL_TTS_CROSS_WINDOW_REFILL="1",
            NOVEL_TTS_SENTENCE_VARIANTS=variants,NOVEL_TTS_REFILL_QUEUE_BATCHES="4",NOVEL_TTS_ASYNC_QC="1"))
        def legacy(jobs,**kw):
            seed=kw["sampling"].seed;self.legacy_calls.append((seed,[t for t,_ in jobs]))
            return [self.pcm(t,seed) for t,_ in jobs]
        def rate(w,sr,t):
            return 1.2 if "slow" in t and self.wave_seed(w)==42 else .5
        self.setup_suite(legacy,qc or (lambda w,sr,t:self.report()),
                         slow or (lambda w,t,sr:1.2 if rate(w,sr,t)>1 else None),window=0)
        self.enterContext(patch.object(self.synth.quality,"slow_retries",return_value=2))
        self.enterContext(patch.object(self.synth.quality,"speech_rate_sec_per_char",side_effect=rate))
        self.enterContext(patch.object(self.synth.quality_pipeline,"_available_ram",return_value=16*1024**3))
        self.voice=replace(self.voice,design={"speaker":"Vivian","instruct":""})
        engine=self.synth._engine_for(self.voice,"mock");engine.name="qwen3tts"
        real_enabled=self.synth.performance.enabled
        self.enterContext(patch.object(self.synth.performance,"enabled",side_effect=lambda name:True if name in {"continuous","incremental_penalty","duration_sort"} else real_enabled(name)))
        def streaming(jobs,**kw):
            seed=kw["sampling"].seed;ts=[t for t,_ in jobs]
            self.stream_calls.append((seed,ts))
            return stream(jobs,**kw)
        engine.synthesize_batch_stream=streaming
        save=self.lib._save_chunk.side_effect
        def observe(book,variant,meta,ch,chunk,first,sentences,result,*args,**kw):
            # Physical EOS completion is deliberately reverse-ordered. The
            # manifest and timeline must still match original occurrences.
            self.assertEqual([x.index for x in result.segments],list(range(len(sentences))))
            self.assertEqual([x.text for x in result.segments],sentences)
            self.assertEqual([x.duration_ms for x in result.segments],
                             [round(len(self.pcm(t,42))*1000/24000) for t in sentences])
            for segment in result.segments:
                self.assertGreaterEqual(segment.start_ms,0)
            self.observed.extend((book,chunk,i,text) for i,text in enumerate(sentences))
            return save(book,variant,meta,ch,chunk,first,sentences,result,*args,**kw)
        self.lib._save_chunk.side_effect=observe

    @staticmethod
    def word(i):
        alphabet="\u4e91\u5c71\u6c34\u706b\u6728\u77f3\u96e8\u98ce"
        return "".join(alphabet[(i//8**shift)%8] for shift in (3,2,1,0))

    @staticmethod
    def pcm(text,seed):
        size=960+(sum(text.encode("utf8"))%8)*24
        return np.full(size,(seed or 42)/1000,np.float32)

    @staticmethod
    def wave_seed(w):return round(float(w[0])*1000)

    def context_rows(self,book,rows,seed=42,chunk_size=16):
        ctx=self.context_seed(book,rows,[(0,i) for i in range((len(rows)+1)//2)],seed)
        tasks=[(0,i) for i in range((len(rows)+chunk_size-1)//chunk_size) if (book,i) not in self.published]
        ctx["chunk_sentences"]=ctx["meta"]["chunk_sentences"]=chunk_size
        ctx["tasks"]=tasks;job=ctx["job"]
        pending=[t for _,i in tasks for t in rows[i*chunk_size:(i+1)*chunk_size]]
        job.update(total=len(tasks),pending_chars=sum(map(len,pending)),pending_sentences=len(pending))
        return ctx

    def packets(self,jobs,kw,limit=None,*,duplicate=False,hard=False):
        from novel_tts.engines.refill_windows import StreamResult
        n=min(len(jobs),limit if limit is not None else len(jobs));seed=kw["sampling"].seed
        for start in range(0,n,32):
            ids=list(reversed(range(start,min(n,start+32))))
            ok=[i for i in ids if not(hard and "hard" in jobs[i][0])]
            bad=[i for i in ids if i not in ok]
            if ok:
                kw["before_decode"](tuple(ok))
                rows=[(i,self.pcm(jobs[i][0],seed),None) for i in ok]
                kw["on_results"](rows,3.5)
                if duplicate and start==0:
                    kw["before_decode"]((ok[0],));kw["on_results"]([rows[0]],0.)
            if bad:kw["on_results"]([(i,None,RuntimeError("mock actual EOS cap")) for i in bad],1.)
        return StreamResult(n,n,n<len(jobs),"mock_limit" if n<len(jobs) else None)

    def test_large_two_books_alias_hard_soft_tail_and_seed_partition(self):
        self.setup_stream(lambda jobs,**kw:self.packets(jobs,kw,duplicate=True,hard=True))
        a=[f"row A {self.word(i)}." for i in range(208)]+["shared sentence.","hard sentence."]
        b=[f"row B {self.word(i)}." for i in range(208)]+["shared sentence.","slow sentence."]
        c=[f"foreign seed {self.word(i)}." for i in range(160)]
        ctxs=[self.context_rows("A",a),self.context_rows("B",b),self.context_rows("C",c,100)]
        batch=self.run_batch(ctxs,ident="stream-large")
        self.assertEqual(batch["status"],"done",batch)
        self.assertEqual([(s,len(ts)) for s,ts in self.stream_calls],[(42,419),(100,160)])
        self.assertEqual(sum(t=="shared sentence." for s,ts in self.stream_calls for t in ts),1)
        self.assertEqual(sorted((s,t) for s,ts in self.legacy_calls for t in ts),[(43,"hard sentence."),(43,"slow sentence.")])
        self.assertEqual((batch["retry_attempted"],batch["retry_soft_attempted"],batch["retry_soft_finalized"]),(1,1,1))
        self.assertEqual(batch["retry_pending"],0);self.assertEqual(batch["retry_soft_pending"],0)
        self.assertFalse(self.rows());self.assertEqual(self.lib.list_failures()["total"],0)
        self.assertEqual(len(self.observed),len(a)+len(b)+len(c))
        self.assertTrue(all(x["job"]["task_sentences_done"]==len(rows) for x,rows in zip(ctxs,(a,b,c))))
        self.assertTrue(all(x["job"]["task_chars_done"]==sum(map(len,rows)) for x,rows in zip(ctxs,(a,b,c))))
        self.assertEqual(batch.get("synth_batches_done",0),batch.get("synth_batches_total",0))
        self.assertEqual(self.lib.pool_corpus.get_pool().stats()["pending_soft_refs"],0)

    def test_stop_drains_committed_and_resume_only_unadmitted(self):
        stop=threading.Event();interrupt=[True]
        def stream(jobs,**kw):
            if interrupt[0]:
                result=self.packets(jobs,kw,limit=67)
                stop.set();self.assertTrue(kw["should_stop_admission"]())
                return result
            return self.packets(jobs,kw)
        self.setup_stream(stream)
        rows=[f"first passage {self.word(i)}." for i in range(416)]
        first=self.context_rows("stop",rows)
        batch=self.run_batch([first],stop,ident="stream-stop")
        self.assertEqual(batch["status"],"stopped",batch)
        self.assertEqual(len(self.observed),64)
        self.assertEqual(first["job"]["task_sentences_done"],67)
        self.assertEqual(self.lib.pool_corpus.get_pool().stats()["pending_refs"],3)
        self.assertFalse(self.rows());self.assertFalse(self.legacy_calls)
        actual_first=set(self.stream_calls[0][1][:67])
        interrupt[0]=False;stop.clear();self.stream_calls.clear();self.observed.clear()
        ctx=self.context_rows("stop",rows)
        batch=self.run_batch([ctx],stop,ident="stream-resume")
        self.assertEqual(batch["status"],"done",batch)
        self.assertEqual(sum(len(ts) for s,ts in self.stream_calls),349)
        actual_next={t for s,ts in self.stream_calls for t in ts}
        self.assertFalse(actual_first&actual_next);self.assertEqual(actual_first|actual_next,set(rows))
        self.assertEqual(ctx["job"]["task_sentences_done"],352)
        self.assertEqual(len(self.published),26)

    def test_interactive_yield_then_late_budget_legacy_suffix(self):
        from novel_tts.engines.refill_windows import StreamResult
        phase=[0]
        def stream(jobs,**kw):
            self.assertFalse(self.synth.interactive_pending())
            phase[0]+=1
            result=self.packets(jobs,kw,limit=64)
            if phase[0]==1:
                self.synth.interactive_begin()
                self.assertTrue(kw["should_stop_admission"]())
                timer=threading.Timer(.03,self.synth.interactive_end);timer.start()
                self.addCleanup(timer.join)
                return StreamResult(result.admitted,result.emitted,True,"interactive")
            return result  # actual later capacity refusal, use legacy only for suffix
        self.setup_stream(stream)
        rows=[f"interrupt passage {self.word(i)}." for i in range(416)]
        ctx=self.context_rows("interaction",rows)
        batch=self.run_batch([ctx],ident="stream-interaction")
        self.assertEqual(batch["status"],"done",batch)
        self.assertEqual([len(ts) for _,ts in self.stream_calls],[416,352])
        first=self.stream_calls[0][1][:64];second=self.stream_calls[1][1][:64]
        old=[t for s,ts in self.legacy_calls for t in ts]
        self.assertEqual(len(old),288)
        self.assertEqual(len(set(first+second+old)),416)
        self.assertEqual(ctx["job"]["task_sentences_done"],416)
        self.assertFalse(self.rows())

    def test_zero_refusal_and_no_partial_replay(self):
        from novel_tts.engines.refill_windows import StreamUnavailable
        late=[False]
        def stream(jobs,**kw):
            if late[0]:self.packets(jobs,kw,limit=32)
            raise StreamUnavailable("mock unsupported prompt geometry")
        self.setup_stream(stream)
        rows=[f"original {self.word(i)}." for i in range(192)]
        batch=self.run_batch([self.context_rows("fallback",rows)],ident="zero-refusal")
        self.assertEqual(batch["status"],"done",batch)
        self.assertEqual(sum(len(ts) for _,ts in self.legacy_calls),192)
        self.assertEqual(len(self.stream_calls),1)
        self.legacy_calls.clear();self.stream_calls.clear();late[0]=True
        more=[f"different {self.word(i)}." for i in range(192)]
        batch=self.run_batch([self.context_rows("late",more)],ident="late-refusal")
        self.assertEqual(batch["status"],"error",batch)
        self.assertFalse(self.legacy_calls,"late refusal must never replay completed/accepted prefix")
        self.assertFalse(self.rows())

    def test_cpu_consumer_failure_no_fake_failure_or_legacy_replay(self):
        entered=threading.Event();fault=[True]
        def qc(w,sr,t):
            if fault[0]:entered.set();raise RuntimeError("CPU test QC worker failed")
            return self.report()
        def stream(jobs,**kw):
            if not fault[0]:return self.packets(jobs,kw)
            outcome=self.packets(jobs,kw,limit=16)
            self.assertTrue(entered.wait(2))
            deadline=time.monotonic()+2
            while not kw["should_stop_admission"]() and time.monotonic()<deadline:time.sleep(.001)
            self.assertTrue(kw["should_stop_admission"]())
            return outcome
        self.setup_stream(stream,qc=qc)
        rows=[f"consumer fault {self.word(i)}." for i in range(192)]
        batch=self.run_batch([self.context_rows("consumer",rows)],ident="consumer-error")
        self.assertEqual(batch["status"],"error",batch);self.assertFalse(self.legacy_calls)
        self.assertFalse(self.rows());self.assertEqual(self.lib.list_failures()["total"],0)
        self.assertFalse(self.published)
        fault[0]=False;self.stream_calls.clear()
        ctx=self.context_rows("consumer",rows)
        batch=self.run_batch([ctx],ident="consumer-resume")
        self.assertEqual(batch["status"],"done",batch);self.assertEqual(ctx["job"]["task_sentences_done"],192)
        self.assertEqual(sum(len(ts) for _,ts in self.stream_calls),192)

    def capacity_packets(self,jobs,kw,*,true_cap=False):
        from novel_tts.engines.refill_windows import StreamResult
        class GraphCapacity(RuntimeError):
            def __init__(self,limit,requested):
                super().__init__("actual capped generation")
                self.limit=limit;self.requested_limit=requested
                self.full_budget_recovery=limit<requested
        seed=kw["sampling"].seed
        for start in range(0,len(jobs),32):
            ids=list(range(start,min(start+32,len(jobs))))
            failures=[i for i in ids if "capacity" in jobs[i][0] or (true_cap and "true limit" in jobs[i][0])]
            good=[i for i in ids if i not in failures]
            if good:
                kw["before_decode"](tuple(good));kw["on_results"]([(i,self.pcm(jobs[i][0],seed),None) for i in good],1.)
            if failures:
                kw["on_results"]([(i,None,GraphCapacity(120,240 if "capacity" in jobs[i][0] else 120)) for i in failures],1.)
        return StreamResult(len(jobs),len(jobs),False,None)

    def test_graph_capacity_same_seed_official_once_then_stop_resume_normal_budget(self):
        from novel_tts.engines.refill_windows import full_budget_forced
        stop=threading.Event();calls=[];fault=[True]
        def qc(w,sr,t):return self.report(not("capacity" in t and self.wave_seed(w)==42 and fault[0]))
        self.setup_stream(lambda jobs,**kw:self.capacity_packets(jobs,kw),qc=qc)
        engine=self.synth._engine_for(self.voice,"mock");legacy=engine.synthesize_batch
        def generate(jobs,**kw):
            forced=full_budget_forced();calls.extend((kw["sampling"].seed,forced,t) for t,_ in jobs)
            if forced and fault[0]:stop.set()
            return legacy(jobs,**kw)
        engine.synthesize_batch=generate
        rows=[f"capacity ordinary sentence."]+[f"usual passage {self.word(i)}." for i in range(191)]
        batch=self.run_batch([self.context_rows("capacity",rows)],stop,ident="capacity-stop")
        self.assertEqual(batch["status"],"stopped",batch)
        self.assertEqual(calls,[(42,True,"capacity ordinary sentence.")])
        record=next(iter(self.rows().values()))
        self.assertEqual(record["seeds"],[42,42]);self.assertFalse(record["full_budget_recovery_pending"])
        self.assertEqual(record["full_budget_recovery_attempts"],1);self.assertEqual(record["budget"],2)
        self.assertEqual(batch["retry_attempted"],1);self.assertFalse(self.lib.list_failures()["total"])
        stop.clear();fault[0]=False;calls.clear();self.stream_calls.clear()
        batch=self.run_batch([self.context_rows("capacity",rows)],stop,ident="capacity-resume")
        self.assertEqual(batch["status"],"done",batch)
        self.assertEqual(calls,[(43,False,"capacity ordinary sentence.")])
        self.assertFalse(self.stream_calls);self.assertFalse(self.rows())
        self.assertEqual(len(self.observed),192)

    def test_graph_capacity_zero_seed_budget_and_true_limit_distinguished(self):
        from novel_tts.engines.refill_windows import full_budget_forced
        calls=[]
        self.setup_stream(lambda jobs,**kw:self.capacity_packets(jobs,kw,true_cap=True))
        self.enterContext(patch.object(self.synth.quality,"seed_retries",return_value=0))
        engine=self.synth._engine_for(self.voice,"mock");legacy=engine.synthesize_batch
        def generate(jobs,**kw):
            calls.extend((kw["sampling"].seed,full_budget_forced(),t) for t,_ in jobs)
            return legacy(jobs,**kw)
        engine.synthesize_batch=generate
        rows=["capacity available sentence.","true limit sentence."]+[f"usual text {self.word(i)}." for i in range(190)]
        batch=self.run_batch([self.context_rows("capacity-zero",rows)],ident="capacity-0")
        self.assertEqual(batch["status"],"completed_with_failures",batch)
        self.assertEqual(calls,[(42,True,"capacity available sentence.")])
        failed=self.lib.list_failures()["items"]
        self.assertEqual(len(failed),1);self.assertIn("true limit",failed[0]["raw_text"])
        self.assertEqual(failed[0]["attempts"],1);self.assertFalse(self.rows())

    def test_graph_capacity_official_soft_pass_keeps_both_seed_trials(self):
        from novel_tts.engines.refill_windows import full_budget_forced
        calls=[]
        def qc(w,sr,t):return self.report(not("capacity" in t and self.wave_seed(w) in {43,44}))
        self.setup_stream(lambda jobs,**kw:self.capacity_packets(jobs,kw),qc=qc)
        engine=self.synth._engine_for(self.voice,"mock");legacy=engine.synthesize_batch
        def generate(jobs,**kw):
            calls.extend((kw["sampling"].seed,full_budget_forced(),t) for t,_ in jobs)
            return legacy(jobs,**kw)
        engine.synthesize_batch=generate
        rows=["capacity slow sentence."]+[f"normal text {self.word(i)}." for i in range(191)]
        batch=self.run_batch([self.context_rows("capacity-soft",rows)],ident="capacity-soft")
        self.assertEqual(batch["status"],"done",batch)
        self.assertEqual(calls,[(42,True,"capacity slow sentence."),(43,False,"capacity slow sentence."),(44,False,"capacity slow sentence.")])
        self.assertEqual(batch["retry_attempted"],1);self.assertEqual(batch["retry_soft_attempted"],2)
        self.assertEqual(batch["retry_soft_finalized"],1);self.assertFalse(self.rows())
        self.assertFalse(self.lib.list_failures()["total"])

    def test_four_variants_keep_distinct_seed_and_small_adaptive_path(self):
        self.setup_stream(lambda jobs,**kw:self.packets(jobs,kw),variants="4")
        rows=[f"variant sentence {self.word(i)}." for i in range(640)]
        ctx=self.context_rows("variants",rows)
        batch=self.run_batch([ctx],ident="stream-variants")
        self.assertEqual(batch["status"],"done",batch)
        self.assertEqual(sorted((s,len(ts)) for s,ts in self.stream_calls),[(42,160),(43,160),(44,160),(45,160)])
        self.assertFalse(self.legacy_calls);self.assertEqual(ctx["job"]["task_sentences_done"],640)
        self.stream_calls.clear();self.legacy_calls.clear()
        small=[f"short unrelated {self.word(i)}." for i in range(144)]
        with patch.dict(os.environ,NOVEL_TTS_SENTENCE_VARIANTS="1"):
            batch=self.run_batch([self.context_rows("small",small)],ident="old-small")
        self.assertEqual(batch["status"],"done",batch);self.assertFalse(self.stream_calls)
        self.assertEqual([len(ts) for _,ts in self.legacy_calls],[144])

    def test_history_hits_excluded_and_feature_off_uses_old_path(self):
        self.setup_stream(lambda jobs,**kw:self.packets(jobs,kw))
        hits=[]
        rows=[f"history text {self.word(i)}." for i in range(192)]
        def history(requests,rate):
            if hits:return {}
            first=requests[0][0];hits.append(first)
            return {first:self.pcm(rows[first],42)}
        self.lib._previous_audio.return_value=history
        ctx=self.context_rows("history",rows,chunk_size=16)
        # Remove the explicit enable override: formal first pass must route by
        # the now-validated enabled default, while the test below exercises 0.
        with patch.dict(os.environ):
            os.environ.pop("NOVEL_TTS_CROSS_WINDOW_REFILL",None)
            self.assertTrue(self.synth.refill_windows.cross_window_enabled())
            batch=self.run_batch([ctx],ident="history-hit")
        self.assertEqual(batch["status"],"done",batch)
        self.assertEqual(sum(len(ts) for _,ts in self.stream_calls),191)
        self.assertNotIn(rows[hits[0]],[t for _,ts in self.stream_calls for t in ts]);self.assertEqual(ctx["job"]["task_sentences_done"],192)
        self.stream_calls.clear();self.legacy_calls.clear();self.lib._previous_audio.return_value=None
        off=[f"disabled text {self.word(i)}." for i in range(192)]
        with patch.dict(os.environ,NOVEL_TTS_CROSS_WINDOW_REFILL="0"):
            batch=self.run_batch([self.context_rows("off",off)],ident="flag-disabled")
        self.assertEqual(batch["status"],"done",batch);self.assertFalse(self.stream_calls)
        self.assertEqual([len(ts) for _,ts in self.legacy_calls],[128,64])

    def test_real_low_ram_preflight_and_invalid_result_do_not_fake_failures(self):
        from novel_tts.engines.refill_windows import StreamResult
        scenario=["ram"]
        def stream(jobs,**kw):
            if scenario[0]=="ram":
                self.synth.quality_pipeline._available_ram.return_value=300*1024**2
                kw["before_decode"]((0,))
                self.fail("RAM preflight must decline a prospective PCM decode")
            if scenario[0]=="unreserved":
                kw["on_results"]([(0,self.pcm(jobs[0][0],kw["sampling"].seed),None)],1.)
                self.fail("PCM without before-decode admission must be rejected")
            # Valid packet but false final prefix is a protocol failure, not
            # permission to retry every originally planned row.
            kw["before_decode"]((3,));kw["on_results"]([(3,self.pcm(jobs[3][0],kw["sampling"].seed),None)],1.)
            return StreamResult(1,1,True,"bad ordinals")
        self.setup_stream(stream)
        rows=[f"memory text {self.word(i)}." for i in range(192)]
        b=self.run_batch([self.context_rows("ram",rows)],ident="ram-refused")
        self.assertEqual(b["status"],"error",b);self.assertFalse(self.legacy_calls)
        self.assertFalse(self.rows());self.assertEqual(self.lib.pool_corpus.get_pool().stats()["pending_refs"],0)
        self.synth.quality_pipeline._available_ram.return_value=16*1024**3
        scenario[0]="unreserved"
        b=self.run_batch([self.context_rows("missing-reserve",rows)],ident="missing-reserve")
        self.assertEqual(b["status"],"error",b);self.assertFalse(self.legacy_calls)
        self.assertEqual(self.lib.pool_corpus.get_pool().stats()["pending_refs"],0)
        scenario[0]="bad"
        b=self.run_batch([self.context_rows("bad-prefix",rows)],ident="invalid-prefix")
        self.assertEqual(b["status"],"error",b);self.assertFalse(self.legacy_calls)
        self.assertFalse(self.rows());self.assertEqual(self.lib.list_failures()["total"],0)


def load_tests(loader, tests, pattern):
    names=[n for n in CrossWindowServiceTests.__dict__ if n.startswith("test_")]
    return unittest.TestSuite(CrossWindowServiceTests(n) for n in names)
