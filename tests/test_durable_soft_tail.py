"""Isolated CPU-only regression for durable tail-only soft quality selection."""
import sqlite3
import threading
import unittest
from contextlib import closing
from dataclasses import replace
from unittest.mock import patch

import numpy as np

from tests import test_pending_pool as pool_fixtures
from tests import test_tail_retry_markup_config_review as formal_fixtures
from tests import test_chapter_checkpoint_coverage as coverage_fixtures


class SoftPoolTests(pool_fixtures.PendingPoolTests):
    def candidate(self,name="a",config="cfg"):
        return self.pc.pending_chunk(self.root/name/"partial",0,0,"hash-"+name,config,24000,"wav",0)

    def pcm(self,value=.1,n=960):
        return np.linspace(-value,value,n,dtype=np.float32)

    def request(self,cp,meta):
        return dict(checkpoint=dict(cp.info),ident=(0,0),meta=meta)

    def put_soft(self,cp,key="k",reuse="r",pcm=None):
        return cp.put((0,0),key,reuse,0,self.pcm() if pcm is None else pcm,seed=42,soft=dict(rate=1.2,budget=2))

    def test_atomic_marker_and_attempt_fault(self):
        c=self.candidate();pool=c.pool
        def sql(statement):
            with closing(sqlite3.connect(pool.db_path)) as db,db:db.execute(statement)
        sql("CREATE TRIGGER marker_init_fault BEFORE INSERT ON pending_slow BEGIN SELECT RAISE(ABORT,'init fault'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.put_soft(c)
        self.assertEqual(pool.stats()["assets"],0)
        self.assertEqual(pool.stats()["pending_refs"],0)
        self.assertEqual(pool.stats()["pending_soft_refs"],0)
        sql("DROP TRIGGER marker_init_fault")
        first=self.put_soft(c)
        self.assertTrue(first["soft_created"] and first["soft_pending"])
        self.assertEqual((first["seed"],first["soft_attempts"],first["soft_budget"]),(42,0,2))
        self.assertEqual(pool.lookup([(0,0,"k")],24000),{})
        with self.assertRaisesRegex(ValueError,"selection pending"):
            c.compose([dict(asset_id=first["asset_id"],start=0,count=first["count"],key="k",reuse_key="r",variant_slot=0)],1,first["count"])
        sql("CREATE TRIGGER marker_mutation_fault BEFORE UPDATE ON pending_slow BEGIN SELECT RAISE(ABORT,'advance fault'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            pool.advance_slow([self.request(c,first)],43,pcm=self.pcm(.2,900),rate=.9)
        unchanged=c.get_all()[(0,0)]
        self.assertEqual((unchanged["asset_id"],unchanged["seed"],unchanged["soft_attempts"]),(first["asset_id"],42,0))
        self.assertEqual(pool.stats()["assets"],1)
        sql("DROP TRIGGER marker_mutation_fault")
        # Failed actual seed is accounted atomically without losing the good one.
        rows,changed=pool.advance_slow([self.request(c,unchanged)],43)
        self.assertFalse(changed);second=rows[0]
        self.assertEqual((second["asset_id"],second["soft_attempts"]),(first["asset_id"],1))
        with self.assertRaises(ValueError):pool.advance_slow([self.request(c,unchanged)],43)
        with self.assertRaisesRegex(ValueError,"seed/budget mismatch"):pool.advance_slow([self.request(c,second)],43)
        rows,changed=pool.advance_slow([self.request(c,second)],44,pcm=self.pcm(.3,820),rate=.6,fast=True)
        final=rows[0];self.assertTrue(changed);self.assertFalse(final["soft_pending"])
        self.assertEqual((final["seed"],final["soft_attempts"]),(44,2))
        self.assertNotEqual(final["asset_id"],first["asset_id"])
        self.assertEqual(pool.stats()["pending_soft_refs"],0)
        self.assertEqual(len(pool.lookup([(0,0,"k")],24000)[0]),820)
        self.assertEqual(c.compose([dict(asset_id=final["asset_id"],start=0,count=820,key="k",reuse_key="r",variant_slot=0)],1,820)["parts"][0]["key"],"k")
        c.release()
        with closing(sqlite3.connect(pool.db_path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM pending_slow").fetchone()[0],0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_compatible_links_are_exact_and_conflicting_winner_is_occurrence_only(self):
        a,b,c,d=self.candidate("a"),self.candidate("b"),self.candidate("c"),self.candidate("d","foreign")
        pool=a.pool
        canonical=c.put((0,0),"legacy-c","reuse",0,self.pcm(.3,800),seed=42)
        first=self.put_soft(a,"legacy-a","reuse")
        def target(cp,key,base=42):return dict(checkpoint=cp.info,ident=(0,0),key=key,reuse_key="reuse",slot=0,base_seed=base)
        with self.assertRaises(ValueError):pool.link_slow_candidate(self.request(a,first),[target(b,"legacy-b"),target(d,"legacy-d")])
        self.assertEqual(b.get_all(),{});self.assertEqual(d.get_all(),{})
        with self.assertRaises(ValueError):pool.link_slow_candidate(self.request(a,first),[target(b,"legacy-b",43)])
        linked=pool.link_slow_candidate(self.request(a,first),[target(b,"legacy-b")])[0]
        self.assertTrue(linked["soft_pending"])
        self.assertEqual(first["asset_id"],linked["asset_id"])
        repeat=pool.link_slow_candidate(self.request(a,first),[target(b,"legacy-b")])[0]
        self.assertFalse(repeat["soft_created"])
        self.assertEqual(pool.stats()["pending_soft_refs"],2)
        rows,changed=pool.advance_slow([self.request(a,first),self.request(b,linked)],43,pcm=self.pcm(.2,600),rate=.5,fast=True)
        self.assertTrue(changed);self.assertEqual(rows[0]["asset_id"],rows[1]["asset_id"])
        self.assertTrue(all(r["soft_reuse_excluded"] and not r["soft_pending"] for r in rows))
        self.assertEqual(c.get_all()[(0,0)]["asset_id"],canonical["asset_id"])
        self.assertEqual(len(pool.lookup([(0,0,"reuse")],24000,semantic=True)[0]),800)
        for cp,key,row in ((a,"legacy-a",rows[0]),(b,"legacy-b",rows[1])):
            recipe=cp.compose([dict(asset_id=row["asset_id"],start=0,count=600,key=key,reuse_key="reuse",variant_slot=0)],1,600)
            part=recipe["parts"][0];self.assertEqual(part["key"],"");self.assertEqual(part["reuse_key"],"")
            self.assertEqual(part["legacy_reuse_key"],"reuse")
        a.release();pool.gc(dry_run=False)
        self.assertEqual(len(b.read(rows[1])),600)
        self.assertEqual(len(c.read(canonical)),800)
        b.release();pool.gc(dry_run=False)
        self.assertEqual(len(c.read(canonical)),800)
        self.assertEqual(pool.stats()["assets"],1)


class SoftFormalTests(formal_fixtures.Review):
    def setup_soft(self,generate,window=4096,slow_fn=None,hard_fn=None,batch_size=32):
        self.calls=[]
        def gen(jobs,**kwargs):
            seed=kwargs["sampling"].seed
            ts=[t for t,_ in jobs];self.calls.append((seed,ts))
            return generate(jobs,seed)
        def rate(w,sr,t):
            return (.5 if round(float(w[0])*1000)>=44 else (.9 if round(float(w[0])*1000)==43 else 1.2)) if "slow" in t else .3
        rate=slow_fn or rate
        self.setup_suite(gen,lambda w,sr,t:self.report(hard_fn(w,sr,t) if hard_fn else True),
                         lambda w,t,sr:r if (r:=rate(w,sr,t)) is not None and r>.7 else None,
                         window=window)
        self.enterContext(patch.object(self.synth.quality,"slow_retries",return_value=2))
        self.enterContext(patch.object(self.synth.quality,"speech_rate_sec_per_char",side_effect=rate))
        self.enterContext(patch.object(self.synth,"settings",replace(self.synth.settings,batch_size=batch_size)))
    @staticmethod
    def audio(jobs,seed):return [np.full(960,float(seed)/1000,np.float32) for _ in jobs]

    def test_no_cadence_or_full_capacity_interposition(self):
        # >16 physical windows with 9 accepted slow rows, then normal rows.
        # A small mock batch exercises the exact old modulo-16 branch cheaply.
        self.setup_soft(self.audio,batch_size=2)
        rows=[f"slow sentence {i:03}." if i<9 else f"good sentence {i:03}." for i in range(36)]
        ctx=self.context_seed("cadence",rows,[(0,i) for i in range(18)])
        batch=self.run_batch([ctx],ident="cadence")
        first=[i for i,(seed,_) in enumerate(self.calls) if seed==42]
        tail=[i for i,(seed,_) in enumerate(self.calls) if seed in {43,44}]
        self.assertGreaterEqual(len(first),18);self.assertLess(max(first),min(tail),self.calls)
        self.assertEqual(sum(len(ts) for seed,ts in self.calls if seed==42),36)
        self.assertEqual(batch["status"],"done",batch)
        self.assertEqual(batch["retry_soft_attempted"],18);self.assertEqual(batch["retry_soft_finalized"],9)
        self.assertEqual(batch["retry_soft_pending"],0);self.assertEqual(batch["retry_attempted"],0)
        self.assertEqual(len(set(self.published)),18)
        self.assertEqual(ctx["job"]["task_sentences_done"],36)
        self.assertEqual(self.lib.pool_corpus.get_pool().stats()["pending_soft_refs"],0)

    def test_across_books_windows_alias_seed_and_stop(self):
        self.enterContext(patch.dict("os.environ",NOVEL_TTS_SENTENCE_VARIANTS="1"))
        stop=threading.Event();interrupted=[True]
        def generate(jobs,seed):
            if seed==43 and interrupted[0]:stop.set()
            return self.audio(jobs,seed)
        self.setup_soft(generate,window=4) # retry window 16 chars: aliases span two independent windows
        specs=[("a",["slow shared.","good A."],42),("b",["slow shared.","good B."],42),
               ("foreign",["slow shared.","good foreign."],100)]
        def contexts():return [self.context_seed(book,rows,[(0,0)],seed) for book,rows,seed in specs if (book,0) not in self.published]
        batch=self.run_batch(contexts(),stop,ident="alias-stop")
        self.assertEqual(batch["status"],"stopped",batch)
        self.assertEqual(sum(t=="slow shared." for seed,ts in self.calls if seed==42 for t in ts),1,self.calls)
        self.assertEqual(sum(t=="slow shared." for seed,ts in self.calls if seed==100 for t in ts),1)
        self.assertEqual(sum(t=="slow shared." for seed,ts in self.calls if seed==43 for t in ts),1,self.calls)
        self.assertEqual(batch["retry_soft_attempted"],2)
        pool=self.lib.pool_corpus.get_pool()
        self.assertEqual(pool.stats()["pending_soft_refs"],2)  # seed100 is fast
        self.assertEqual(batch["retry_soft_pending"],2)
        with closing(sqlite3.connect(pool.db_path)) as db:
            actual=db.execute("SELECT p.asset,p.seed,s.attempts FROM pending_parts p JOIN pending_slow s USING(owner,generation,sentence,part) WHERE s.state='pending'").fetchall()
        self.assertEqual(len(actual),2);self.assertEqual(len({r[0] for r in actual}),1);self.assertTrue(all(r[1:]==(43,1) for r in actual))
        stop.clear();interrupted[0]=False;self.calls.clear()
        resumed=contexts()
        batch=self.run_batch(resumed,stop,ident="alias-resume")
        self.assertEqual(batch["status"],"done",batch)
        self.assertTrue(all(c["job"]["task_sentences_done"]==2 for c in resumed),resumed)
        self.assertTrue(all(c["job"]["task_chars_done"]==c["job"]["pending_chars"] for c in resumed),resumed)
        self.assertEqual(self.calls,[(44,["slow shared."])])
        self.assertEqual(batch["retry_soft_attempted"],2);self.assertEqual(batch["retry_soft_finalized"],2)
        self.assertEqual(pool.stats()["pending_soft_refs"],0);self.assertEqual(len(self.published),3)
        self.assertFalse(self.rows());self.assertEqual(self.lib.list_failures()["total"],0)

    def test_full_32_slow_candidates_wait_and_failed_tail_retains_first(self):
        def hard(w,sr,t):return not ("slow" in t and round(float(w[0])*1000) in {43,44})
        self.setup_soft(self.audio,hard_fn=hard)
        rows=[f"slow sentence {i:03}." for i in range(35)]+[f"good sentence {i:03}." for i in range(37)]
        ctx=self.context_seed("full",rows,[(0,i) for i in range(36)])
        batch=self.run_batch([ctx],ident="full")
        self.assertEqual(batch["status"],"done",batch)
        self.assertEqual(sum(len(ts) for seed,ts in self.calls if seed==42),72)
        self.assertLess(max(i for i,(s,_) in enumerate(self.calls) if s==42),min(i for i,(s,_) in enumerate(self.calls) if s==43))
        self.assertEqual(sorted(len(ts) for seed,ts in self.calls if seed==43),[3,32])
        self.assertEqual(sorted(len(ts) for seed,ts in self.calls if seed==44),[3,32])
        self.assertEqual(batch["retry_soft_attempted"],70);self.assertEqual(batch["retry_soft_finalized"],35)
        self.assertFalse(self.rows());self.assertEqual(self.lib.list_failures()["total"],0)
        self.assertEqual(len(self.published),36)
        self.assertEqual(ctx["job"]["task_sentences_done"],72)


class SoftCoverageTests(coverage_fixtures.ChapterCheckpointCoverageTests):
    def test_soft_count_changes_without_new_ref(self):
        expected=self.cc._expected_parts(self.config,self.lines[1],"","",False,False,True,False,self.s._engine_text_limit())
        base,spoken,share=expected[0];slot=2
        key=self.s.streaming_variant_key(base,slot);reuse=self.s.streaming_reuse_key(spoken,slot)
        meta=self.cp.put((1,0),key,reuse,slot,self.pcm,seed=42,soft=dict(rate=1.2,budget=1))
        row=self.status()["chapters"][0]
        self.assertEqual(row["coverage_chars"],share);self.assertEqual(row["checkpoint_soft_chars"],share)
        self.assertEqual(row["checkpoint_soft_parts"],1);self.assertFalse(row["ready"])
        self.cp.pool.advance_slow([dict(checkpoint=self.cp.info,ident=(1,0),meta=meta)],43)
        row=self.status()["chapters"][0]
        self.assertEqual(row["coverage_chars"],share);self.assertEqual(row["checkpoint_soft_chars"],0)
        self.assertEqual(row["checkpoint_soft_parts"],0);self.assertFalse(row["ready"])


def load_tests(loader,tests,pattern):
    names=((SoftPoolTests,"test_atomic_marker_and_attempt_fault","test_compatible_links_are_exact_and_conflicting_winner_is_occurrence_only"),
           (SoftFormalTests,"test_no_cadence_or_full_capacity_interposition","test_across_books_windows_alias_seed_and_stop","test_full_32_slow_candidates_wait_and_failed_tail_retains_first"),
           (SoftCoverageTests,"test_soft_count_changes_without_new_ref"))
    return unittest.TestSuite(cls(name) for cls,*cases in names for name in cases)
