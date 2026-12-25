"""Formal tail rescue uses real B1 dispatch and durable exact attempts; CPU TEMP only."""
import json,sqlite3,threading,unittest
from contextlib import closing
from unittest.mock import patch
import numpy as np
from tests import test_tail_retry_markup_config_review as fixture


class IsolatedTailRescueTests(unittest.TestCase):
    setUp=fixture.Review.setUp
    context=fixture.Review.context
    context_seed=fixture.Review.context_seed
    setup_suite=fixture.Review.setup_suite
    run_batch=fixture.Review.run_batch
    report=fixture.Review.report
    rows=fixture.Review.rows

    def setup_rescue(self,stop=None,stop_at_44=False,oom=False):
        from novel_tts.engines.refill_windows import full_budget_forced
        self.calls=[]
        def generate(jobs,**kw):
            seed=kw["sampling"].seed;forced=full_budget_forced();texts=[t for t,_ in jobs]
            self.calls.append((seed,forced,texts))
            if stop_at_44 and seed==44:stop.set()
            if oom and forced:raise MemoryError("injected GPU memory failure")
            return [np.full(1000+(sum(t.encode("utf8"))%101)*8,seed/1000,np.float32) for t,_ in jobs]
        def qc(pcm,rate,text):
            seed=round(float(pcm[0])*1000)
            return self.report("bad" not in text or (seed>=45 and "forever" not in text))
        self.setup_suite(generate,qc,window=0)
        self.enterContext(patch.dict(__import__("os").environ,NOVEL_TTS_SENTENCE_VARIANTS="1",NOVEL_TTS_CROSS_WINDOW_REFILL="0"))
        self.synth._engine_for(self.voice,"mock").name="qwen3tts"

    def test_ten_occurrences_seven_leaders_exact_b1_and_terminal_http(self):
        self.setup_rescue()
        rows=["bad duplicate."]*4+[f"bad item {i}." for i in range(5)]+["bad forever."]+[f"good normal {i}." for i in range(64)]
        ctx=self.context_seed("isolated",rows,[(0,i) for i in range(len(rows)//2)])
        batch=self.run_batch([ctx],ident="bounded-rescue")
        self.assertEqual(batch["status"],"completed_with_failures",batch)
        rescue=[x for x in self.calls if x[1]]
        self.assertEqual(len(rescue),7,self.calls)
        self.assertTrue(all(seed==45 and len(texts)==1 for seed,_,texts in rescue))
        self.assertTrue(any(not forced and len(texts)==32 for _,forced,texts in self.calls))
        self.assertFalse(self.rows())
        self.assertEqual(batch["retry_attempted"],30) # 10 occurrences x 3 tail rounds
        from novel_tts.api.reader import router
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app=FastAPI();app.include_router(router)
        with TestClient(app) as client:
            page=client.get("/api/v1/reader/batch/quality-issues",params={"kind":"terminal"}).json()
        self.assertEqual(page["total"],1)
        row=page["items"][0];self.assertEqual(row["attempts"],4)
        with closing(sqlite3.connect(self.lib._failure_file())) as db:
            detail=json.loads(db.execute("select detail from failures where id=?",(row["id"],)).fetchone()[0]);proof=detail["terminal_retry_proof"]
            self.assertEqual(detail["seeds"],[42,43,44,45]);self.assertTrue(proof["rescue_required"])
            self.assertEqual(proof["rescue"]["status"],"failed");self.assertEqual(proof["rescue"]["batch_size"],1)
            success=[json.loads(x[0]) for x in db.execute("select payload from retry_rescue_success")]
            self.assertEqual(len(success),9);self.assertTrue(all(x["seed"]==45 and x["status"]=="hard_pass" for x in success))
            self.assertEqual(len({x["asset_id"] for x in success}),6)
        # Result recipe retains the actual successful seed/receipt as well.
        manifest=json.loads((self.root/"isolated"/"0-0.complete").read_text(encoding="utf8"))
        self.assertTrue(all(x.get("seed")==45 and x["qc_rescue"]["status"]=="hard_pass" for x in manifest["pool"]["parts"]))

    def test_stop_after_normal_budget_leaves_pending_not_terminal(self):
        stop=threading.Event();self.setup_rescue(stop,stop_at_44=True)
        rows=["bad one.","good one."];ctx=self.context_seed("stop",rows,[(0,0)])
        batch=self.run_batch([ctx],stop,ident="rescue-stop")
        self.assertEqual(batch["status"],"stopped",batch);self.assertFalse([x for x in self.calls if x[1]])
        self.assertEqual(self.lib.list_failures()["total"],0)
        record=next(iter(self.rows().values()));self.assertEqual(record["seeds"],[42,43,44])
        stop.clear();self.calls.clear()
        ctx=self.context_seed("stop",rows,[(0,0)])
        batch=self.run_batch([ctx],ident="rescue-resume")
        self.assertEqual(batch["status"],"done",batch)
        self.assertEqual(self.calls,[(45,True,["bad one."])])
        self.assertFalse(self.rows())

    def test_memory_failure_stays_pending_not_terminal(self):
        self.setup_rescue(oom=True)
        ctx=self.context_seed("oom",["bad one.","good one."],[(0,0)])
        batch=self.run_batch([ctx],ident="rescue-oom")
        self.assertEqual(batch["status"],"error",batch);self.assertEqual(self.lib.list_failures()["total"],0)
        self.assertEqual(next(iter(self.rows().values()))["seeds"],[42,43,44])

    def test_true_eos_cap_keeps_same_seed_full_budget_then_extra_rescue(self):
        from novel_tts.engines.refill_windows import full_budget_forced
        calls=[]
        class OfficialGenerationIncompleteError(RuntimeError):
            def __init__(self,indices,limit):super().__init__("cap without EOS");self.indices=tuple(indices);self.limit=limit
        def generate(jobs,**kw):
            seed=kw["sampling"].seed;forced=full_budget_forced();texts=[t for t,_ in jobs];calls.append((seed,forced,texts))
            pcm=[np.full(1000,seed/1000,np.float32) for _ in jobs]
            bad=[i for i,t in enumerate(texts) if "cap" in t and seed<45]
            if bad:
                err=OfficialGenerationIncompleteError(bad,1024);err.partial_pcm={i:x for i,x in enumerate(pcm) if i not in bad};raise err
            return pcm
        self.setup_suite(generate,lambda *a:self.report(),window=0)
        self.enterContext(patch.dict(__import__("os").environ,NOVEL_TTS_SENTENCE_VARIANTS="1",NOVEL_TTS_CROSS_WINDOW_REFILL="0"))
        self.synth._engine_for(self.voice,"mock").name="qwen3tts"
        ctx=self.context_seed("cap",["cap sentence.","good text."],[(0,0)])
        batch=self.run_batch([ctx],ident="true-no-eos-rescue")
        self.assertEqual(batch["status"],"done",batch)
        self.assertEqual([seed for seed,forced,ts in calls if "cap sentence." in ts],[42,43,44,45])
        self.assertEqual([x for x in calls if x[1]],[(45,True,["cap sentence."])])
        self.assertFalse(self.rows())
        self.assertEqual(self.lib.list_failures()["total"],0)

    def test_capacity_same_seed_then_two_new_seeds_then_rescue(self):
        from novel_tts.engines.refill_windows import full_budget_forced
        calls=[]
        class GraphIncompleteError(RuntimeError):
            def __init__(self,indices,limit):
                super().__init__("cap without EOS");self.indices=tuple(indices);self.limit=limit
                self.requested_limit=1024;self.full_budget_recovery=limit<self.requested_limit
        def generate(jobs,**kw):
            seed=kw["sampling"].seed;forced=full_budget_forced();calls.append((seed,forced,len(jobs)))
            if seed<45:raise GraphIncompleteError([0],256 if seed==42 and not forced else 1024)
            return [np.full(1000,.05,np.float32)]
        self.setup_suite(generate,lambda *a:self.report(),window=0)
        self.enterContext(patch.dict(__import__("os").environ,NOVEL_TTS_SENTENCE_VARIANTS="1",NOVEL_TTS_CROSS_WINDOW_REFILL="0"))
        self.synth._engine_for(self.voice,"mock").name="qwen3tts"
        ctx=self.context_seed("capacity",["single capacity."],[(0,0)])
        batch=self.run_batch([ctx],ident="capacity-then-rescue")
        self.assertEqual(batch["status"],"done",batch)
        self.assertEqual(calls,[(42,False,1),(42,True,1),(43,False,1),(44,False,1),(45,True,1)])
        with closing(sqlite3.connect(self.lib._failure_file())) as db:
            receipt=json.loads(db.execute("select payload from retry_rescue_success").fetchone()[0])
            self.assertEqual(receipt["prior_seeds"],[42,42,43,44]);self.assertEqual(receipt["attempt"],5)

    def test_successful_checkpoint_survives_rescue_audit_write_fault(self):
        from novel_tts.services.failure_store import RetryFailures
        self.setup_rescue();rows=["bad one.","good one."]
        ctx=self.context_seed("audit",rows,[(0,0)])
        with patch.object(RetryFailures,"record_rescue_success",side_effect=OSError("injected audit failure")):
            batch=self.run_batch([ctx],ident="rescue-audit-fault")
        self.assertEqual(batch["status"],"error",batch)
        record=next(iter(self.rows().values()));self.assertEqual(record["rescue"]["status"],"hard_pass_pending_commit")
        self.assertEqual(self.lib.list_failures()["total"],0)
        self.calls.clear();ctx=self.context_seed("audit",rows,[(0,0)])
        batch=self.run_batch([ctx],ident="rescue-audit-resume")
        self.assertEqual(batch["status"],"done",batch);self.assertFalse(self.calls)
        self.assertFalse(self.rows())
        with closing(sqlite3.connect(self.lib._failure_file())) as db:self.assertEqual(db.execute("select count(*) from retry_rescue_success").fetchone()[0],1)

    def test_manual_targeted_retry_has_no_automatic_extra_rescue(self):
        self.setup_rescue()
        from novel_tts.services import pool_corpus
        from novel_tts.services.sampling import SamplingParams
        terminal=[]
        result=self.synth.synthesize_groups_streaming([["bad forever."]],self.voice,
            engine_name="qwen3tts",sampling=SamplingParams(seed=42),auto_markup=False,
            partial_dirs=[self.root/"manual"],group_keys=[(0,0)],retry_targets={0:{(0,0)}},
            checkpoint_factory=lambda *a:pool_corpus.pending_chunk(*a,fmt="wav",bitrate=0),
            on_failed_group=lambda g,d:terminal.append(d))
        self.assertEqual(result["failed"],1);self.assertEqual(len(terminal),1)
        self.assertEqual(terminal[0]["seeds"],[42,43,44]);self.assertFalse([x for x in self.calls if x[1]])

    def test_same_seed_cap_is_not_charged_and_unknown_is_not_eligible(self):
        base=dict(seeds=[42,42,43,44],budget=2,full_budget_recovery_attempts=1,
                  full_budget_recovery_pending=False,failure_source="true_no_eos",issues=["generation_cap_no_eos"])
        self.assertTrue(self.synth._tail_rescue_pending(base,"qwen3tts"))
        self.assertEqual(self.synth._tail_rescue_seed(base,"x"),45)
        self.assertFalse(self.synth._tail_rescue_pending(dict(base,full_budget_recovery_pending=True),"qwen3tts"))
        self.assertFalse(self.synth._tail_rescue_pending(dict(base,failure_source="unverified_engine"),"qwen3tts"))
        self.assertFalse(self.synth._tail_rescue_pending(base,"mock"))
        self.assertFalse(self.synth._tail_rescue_pending(dict(base,rescue={"status":"failed"}),"qwen3tts"))
        self.assertEqual(self.synth._tail_rescue_seed(dict(base,seeds=[0,4294967295]),"x"),1)
