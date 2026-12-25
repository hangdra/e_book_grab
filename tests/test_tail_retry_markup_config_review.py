"""Independent Ultra test, isolated fake books and mock CPU engine."""
import unittest,json,threading,sqlite3
from contextlib import closing
from unittest.mock import patch
from types import SimpleNamespace
from dataclasses import replace
from tests import test_reader_failures as fixtures
import numpy as np

class Review(fixtures.ReaderFailureTests):
 def setup_suite(self, generate, qc, slow=None, window=4096, retries=2):
  from novel_tts import engines
  synth,lib=self.synth,self.lib
  self.published=[]
  def save(book,variant,meta,ch,chunk,first,sentences,result,*args,**kw):
   self.assertEqual(len(result.segments),len(sentences))
   dest=self.root/book/f"{ch}-{chunk}.complete"
   dest.parent.mkdir(parents=True,exist_ok=True)
   r=result.pool_recipe; shared=lib.pool_corpus.prepare(result,dest,r["format"],r["bitrate"])
   dest.write_text(json.dumps(shared),encoding="utf8"); lib.pool_corpus.release_checkpoint(shared["pending_checkpoint"])
   self.published.append((book,chunk)); return {"bytes":shared["logical_bytes"]}
  engine=SimpleNamespace(name="mock",synthesize_batch=generate)
  for obj,key,value in [(engines,"get_engine",engine),(synth,"_engine_for",engine),
      (lib.estimate_service,"ensure_calibration",None),(lib.estimate_service,"record_manifest",None),
      (lib,"_previous_audio",None),(lib,"locate",self.root),(lib,"_save_job",None),
      (lib,"_reader_window_chars",window),(lib,"_chapter_status",{"ready":False}),
      (synth.quality,"seed_retries",retries),(synth.quality,"slow_retries",0),
      (synth.quality,"record_failed_audio",None)]:
   self.enterContext(patch.object(obj,key,return_value=value))
  self.enterContext(patch.object(lib,"settings",replace(lib.settings,reader_use_cache=True)))
  self.enterContext(patch.object(synth,"settings",replace(synth.settings,batch_size=32)))
  self.enterContext(patch.object(lib,"_save_chunk",side_effect=save))
  self.enterContext(patch.object(synth.quality,"check_audio",side_effect=qc))
  self.enterContext(patch.object(synth,"_slow_rate",side_effect=slow if slow else lambda *a:None))
  self.voice=synth.VoiceAsset("test","test","preset")
 def context_seed(self, book, rows, tasks, seed=42, markup=False):
  ctx=self.context(book,rows,tasks)
  ctx["job"].update(sampling={"seed":seed},engine="mock",auto_markup=markup)
  return ctx
 def run_batch(self, contexts, stop=None, ident="review"):
  batch={"id":ident,"status":"running","items":[dict(book_id=c["book_id"],status="pending") for c in contexts]}
  self.lib._run_batch(batch,stop if stop is not None else threading.Event(),contexts,self.voice,1.0,"mock",{})
  return batch
 def report(self, ok=True):
  return self.synth.quality.QualityReport(ok=ok,issues=[] if ok else ["duration_too_long"])
 def rows(self):
  from novel_tts.services import failure_store
  return failure_store.RetryFailures(self.lib._failure_file()).rows
 def test_markup_tail(self):
  rows=["他走过来。","他愤怒地咬牙，怒吼咆哮，骂道。","“回来。”","他站在另一边。"]
  calls=[]
  def generate(jobs,**kw):
   seed=kw["sampling"].seed; calls.extend((seed,t,v.design) for t,v in jobs)
   return [np.full(1800,seed,dtype=np.float32) for _ in jobs]
  self.setup_suite(generate,lambda w,sr,text:self.report(not("回来" in text and int(w[0])==42)))
  ctx=self.context_seed("book_markup",rows,[(0,0),(0,1)],markup=True)
  batch=self.run_batch([ctx])
  print("MARKUP",calls,self.published,ctx["job"]["status"],self.rows(),self.lib.list_failures()["total"])
  self.assertEqual(self.rows(),{});self.assertEqual(sorted(self.published),[("book_markup",0),("book_markup",1)])
  self.assertEqual(ctx["job"]["status"],"done");self.assertEqual(batch["retry_attempted"],1)
  dialogue=[(seed,v) for seed,t,v in calls if "回来" in t]
  self.assertEqual([i[0] for i in dialogue],[42,43]);self.assertEqual(dialogue[0][1],dialogue[1][1])
  self.assertEqual(dialogue[0][1]["emotion"],"angry")
 def test_mixed_config_stop_resume(self):
  calls=[];stop=threading.Event();interrupt=[True]
  def generate(jobs,**kw):
   seed=kw["sampling"].seed;ts=[t for t,_ in jobs];calls.extend((seed,t) for t in ts)
   if interrupt[0] and seed==100:stop.set()
   return [np.full(1800,seed,dtype=np.float32) for _ in jobs]
  self.setup_suite(generate,lambda w,sr,t:self.report(not("bad" in t and int(w[0]) in {42,100})))
  rowsA=["bad A.","good A.","already complete A.","already ready A."]
  rowsB=["bad B.","good B.","fresh B.","fresh second B."]
  # A's good-only chunk commits. B stops after its first window, before the
  # third configuration starts; no entries for unattempted future work.
  rowsC=["fresh C.","new C."]
  def contexts():
   out=[]
   for book,rows,seed in (("a",rowsA,42),("b",rowsB,100),("c",rowsC,200)):
    tasks=[(0,i) for i in range(len(rows)//2) if (book,i) not in self.published]
    if tasks:out.append(self.context_seed(book,rows,tasks,seed))
   return out
  # window limit one chunk; B has no unattempted failure rows after stop.
  self.enterContext(patch.object(self.lib,"_reader_window_chars",return_value=8))
  batch=self.run_batch(contexts(),stop,ident="mixed-stop")
  first=list(calls); print("CROSS CONFIG STOP",first,self.published,batch["status"],self.rows(),batch.get("message"))
  self.assertEqual(batch["status"],"stopped");self.assertEqual(batch["retry_attempted"],0)
  self.assertEqual(len(self.rows()),2);self.assertEqual({tuple(x["seeds"]) for x in self.rows().values()},{(42,),(100,)})
  self.assertEqual(self.published,[("a",1)]);self.assertFalse(any(s==200 for s,t in first))
  self.assertEqual(self.lib.list_failures()["total"],0)
  stop.clear();interrupt[0]=False;calls.clear()
  batch=self.run_batch(contexts(),stop,ident="mixed-resume")
  print("CROSS CONFIG RESUME",calls,self.published,batch["status"],batch["retry_attempted"])
  self.assertEqual(batch["status"],"done");self.assertEqual(batch["retry_attempted"],2)
  self.assertEqual(len(self.published),5);self.assertEqual(len(set(self.published)),5)
  self.assertEqual(self.rows(),{})
  self.assertTrue(all((s,t) not in first for s,t in calls),calls)
  self.assertLess(max(i for i,(s,t) in enumerate(calls) if s in {100,200}),min(i for i,(s,t) in enumerate(calls) if s in {43,101}))
 def test_mixed_config_tail(self):
  calls=[]
  def generate(jobs,**kw):
   seed=kw["sampling"].seed; calls.extend((seed,t) for t,v in jobs)
   return [np.full(1800,seed,dtype=np.float32) for _ in jobs]
  self.setup_suite(generate,lambda w,sr,t:self.report(not("bad" in t and int(w[0]) in {42,100})))
  a=self.context_seed("a",["bad A.","good A."],[(0,0)],42)
  b=self.context_seed("b",["bad B.","good B."],[(0,0)],100)
  batch=self.run_batch([a,b])
  print("CONFIG",calls,self.published,batch["status"],batch.get("retry_attempted"))
  self.assertEqual(len(self.published),2)
  self.assertEqual(sorted((s,t) for s,t in calls if "bad" in t),[(42,"bad A."),(43,"bad A."),(100,"bad B."),(101,"bad B.")])
  self.assertLess(max(i for i,(s,t) in enumerate(calls) if s in {42,100}),min(i for i,(s,t) in enumerate(calls) if s in {43,101}))
  self.assertEqual(batch["retry_attempted"],2)
 def test_slow_stop_during_isolation(self):
  stop=threading.Event(); interrupt=[True]; calls=[]
  class OfficialGenerationIncompleteError(RuntimeError):
   def __init__(self,indices,limit):super().__init__("mock isolate");self.indices=indices;self.limit=limit
  def generate(jobs,**kw):
   seed=kw["sampling"].seed;ts=[t for t,_ in jobs];calls.append((seed,ts))
   if seed==43 and interrupt[0]:
    if len(jobs)>1:raise OfficialGenerationIncompleteError(tuple(range(len(jobs))),100)
    stop.set()
   return [np.full(1800,seed,dtype=np.float32) for _ in jobs]
  def slow(w,t,sr):
   return 1.5 if int(w[0])==43 and interrupt[0] else None
  self.setup_suite(generate,lambda w,sr,t:self.report(int(w[0])!=42),slow)
  rows=["bad A.","bad B."]
  batch=self.run_batch([self.context_seed("slow",rows,[(0,0)])],stop,ident="slow-stop")
  completed_singletons=[ts[0] for s,ts in calls if s==43 and len(ts)==1]
  print("SLOW STOP",calls,self.rows(),batch["status"],batch.get("retry_attempted"))
  self.assertEqual(len(completed_singletons),1); self.assertEqual(batch["status"],"stopped")
  self.assertEqual(len(self.rows()),1,"QC-approved singleton must be durable before orderly stop")
  self.assertFalse(self.lib.list_failures()["total"]); self.assertFalse(self.published)
  stop.clear();interrupt[0]=False;calls.clear()
  self.run_batch([self.context_seed("slow",rows,[(0,0)])],stop,ident="slow-resume")
  print("SLOW RESUME",calls,self.rows(),self.published)
  # The accepted first seed is preserved, not regenerated; its one
  # remaining soft-selection trial is permitted only at the tail.
  completed=completed_singletons[0]
  seeds=[s for s,ts in calls if completed in ts]
  self.assertEqual(seeds,[44],calls)
  self.assertEqual(self.rows(),{});self.assertEqual(self.published,[("slow",0)])
 def test_terminal_crash_alias_resume(self):
  calls=[]; inject=[True]
  def generate(jobs,**kw):
   seed=kw["sampling"].seed;ts=[t for t,_ in jobs];calls.append((seed,ts))
   if seed==43 and inject[0]:
    with closing(sqlite3.connect(self.lib._failure_file())) as db, db:
     db.execute("""CREATE TRIGGER nested_crash_before_delete BEFORE DELETE ON retry_failures
                   BEGIN SELECT RAISE(ABORT,'review injected crash'); END""")
   return [np.full(1800,seed,dtype=np.float32) for _ in jobs]
  self.setup_suite(generate,lambda w,sr,t:self.report("bad" not in t),retries=1)
  self.enterContext(patch.dict("os.environ",NOVEL_TTS_SENTENCE_VARIANTS="1"))
  def contexts():
   return [self.context_seed("aliasA",["bad shared.","good A."],[(0,0)]),self.context_seed("aliasB",["bad shared.","good B."],[(0,0)])]
  batch=self.run_batch(contexts(),ident="crash")
  print("CRASH",calls,batch["status"],self.rows(),self.lib.list_failures()["total"])
  self.assertEqual(batch["status"],"error"); self.assertEqual(len(self.rows()),2)
  self.assertTrue(all(r["seeds"]==[42,43] for r in self.rows().values()))
  self.assertEqual(self.lib.list_failures()["total"],0)
  self.assertEqual(sum(t=="bad shared." for s,ts in calls for t in ts),2)
  with closing(sqlite3.connect(self.lib._failure_file())) as db, db:db.execute("DROP TRIGGER nested_crash_before_delete")
  inject[0]=False;calls.clear()
  batch=self.run_batch(contexts(),ident="crash-resume")
  failures=self.lib.list_failures()["items"]
  print("CRASH RESUME",calls,batch["status"],self.rows(),[(r["book_id"],r["attempts"],r["occurrences"]) for r in failures])
  self.assertEqual(calls,[],"durably exhausted rows must not invoke engine on recovery")
  self.assertEqual(self.rows(),{});self.assertEqual(batch["status"],"completed_with_failures")
  self.assertEqual(sorted((r["book_id"],r["attempts"],r["occurrences"]) for r in failures),[("aliasA",2,1),("aliasB",2,1)])


def load_tests(loader,tests,pattern):
    return unittest.TestSuite([Review(n) for n in ['test_markup_tail', 'test_mixed_config_stop_resume', 'test_mixed_config_tail', 'test_slow_stop_during_isolation', 'test_terminal_crash_alias_resume']])

if __name__=="__main__":
    unittest.main()
