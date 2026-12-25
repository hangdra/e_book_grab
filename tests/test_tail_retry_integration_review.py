"""Independent integration audit of deferred retry across books/windows and stop."""
import collections
import json
import os
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from tests import test_reader_failures as fixture

class TailRetryIntegrationReview(unittest.TestCase):
    def setUp(self):
        self.tmp=self.enterContext(tempfile.TemporaryDirectory())
        self.root=Path(self.tmp)
        self.enterContext(patch.dict(os.environ,NOVEL_TTS_DATA_DIR=self.tmp,
                                     NOVEL_TTS_CACHE_DIR=self.tmp+"/cache",
                                     NOVEL_TTS_SENTENCE_VARIANTS="1"))
        self.enterContext(patch.object(sys,"path",[str(Path(__file__).resolve().parents[1]/"synthesis/src"),*sys.path]))
        from novel_tts.services import library,synth
        self.lib,self.synth=library,synth
    context=fixture.ReaderFailureTests.context

    def test_multiwindow_96plus_alias_stop_mid_tail_resume(self):
        import numpy as np
        from novel_tts import engines
        from novel_tts.services import failure_store
        lib,synth=self.lib,self.synth
        calls=[];published=set();stop=threading.Event();stop_tail=[True]
        records=[["共享短句。" if i%7==0 else f"本段文字甲{i}。" for i in range(64)],
                 ["共享短句。" if i%7==0 else f"本段文字乙{i}。" for i in range(64)]]
        for b,rows in enumerate(records):
            rows[11]="暂时失败共用句。"
            rows[37]=f"永远失败句{b}。"
        class OfficialGenerationIncompleteError(RuntimeError):
            def __init__(self,indices,limit):
                super().__init__("mock cap, no genuine EOS")
                self.indices=tuple(indices)
                self.limit=limit
        def generate(jobs,**kw):
            seed=kw["sampling"].seed
            ts=[t for t,_ in jobs]
            calls.append((seed,tuple(ts)))
            if seed==43 and stop_tail[0]:
                stop.set()
            pieces=[np.full(1300,seed,dtype=np.float32) for _ in jobs]
            capped=[i for i,t in enumerate(ts) if "永远失败" in t]
            if capped:
                exc=OfficialGenerationIncompleteError(capped,96)
                exc.partial_pcm={i:w for i,w in enumerate(pieces) if i not in capped}
                raise exc
            return pieces
        def qc(w,sr,text):
            seed=int(w[0])
            bad=("永远失败" in text) or ("暂时失败" in text and seed==42)
            return synth.quality.QualityReport(ok=not bad,issues=["generation_cap_no_eos"] if bad else [])
        def save(book,variant,meta,chapter,chunk,first,sentences,result,*args,**kw):
            self.assertEqual(len(result.segments),len(sentences))
            dest=self.root/book/f"{chapter}-{chunk}.complete"
            dest.parent.mkdir(parents=True,exist_ok=True)
            rec=lib.pool_corpus.prepare(result,dest,result.pool_recipe["format"],result.pool_recipe["bitrate"])
            dest.write_text(json.dumps(rec),encoding="utf8")
            lib.pool_corpus.release_checkpoint(rec["pending_checkpoint"])
            published.add((book,chapter,chunk))
            return {"bytes":rec["logical_bytes"]}
        engine=SimpleNamespace(name="mock",synthesize_batch=generate)
        for obj,key,value in [(engines,"get_engine",engine),(synth,"_engine_for",engine),
                              (lib.estimate_service,"ensure_calibration",None),(lib.estimate_service,"record_manifest",None),
                              (lib,"_previous_audio",None),(lib,"locate",self.root),(lib,"_save_job",None),
                              (lib,"_reader_window_chars",96),(lib,"_chapter_status",{"ready":False}),
                              (synth.quality,"seed_retries",2),(synth.quality,"slow_retries",0),
                              (synth.quality,"record_failed_audio",None),(synth,"_slow_rate",None)]:
            self.enterContext(patch.object(obj,key,return_value=value))
        self.enterContext(patch.object(lib,"settings",replace(lib.settings,reader_use_cache=True)))
        self.enterContext(patch.object(synth,"settings",replace(synth.settings,batch_size=32)))
        self.enterContext(patch.object(lib,"_save_chunk",side_effect=save))
        self.enterContext(patch.object(synth.quality,"check_audio",side_effect=qc))
        def contexts():
            out=[]
            for idx,rows in enumerate(records):
                book=f"book{idx}"
                tasks=[(0,c) for c in range(32) if (book,0,c) not in published]
                c=self.context(book,rows,tasks)
                c["job"]["sampling"]={"seed":42}
                out.append(c)
            return out
        voice=synth.VoiceAsset("test","test","preset")
        batch={"id":"many-stop","status":"running"}
        lib._run_contexts(contexts(),voice,1.0,"mock",{},batch=batch,extra_stop_event=stop)
        self.assertTrue(stop.is_set())
        attempts=[(seed,t) for seed,ts in calls for t in ts]
        first_tail=next(i for i,(seed,_) in enumerate(attempts) if seed==43)
        self.assertTrue(all(seed==42 for seed,_ in attempts[:first_tail]))
        self.assertGreater(len(attempts[:first_tail]),96)
        self.assertTrue(all(("失败" in t) for _,t in attempts[first_tail:]))
        pending=failure_store.RetryFailures(lib._failure_file())
        self.assertTrue(pending.rows)
        self.assertTrue(all(set(row["seeds"]) <= {42,43} for row in pending.rows.values()))
        self.assertEqual(lib.list_failures()["total"],0)
        already=list(attempts)
        stop.clear();stop_tail[0]=False;calls.clear()
        batch2={"id":"many-resume","status":"running"}
        lib._run_contexts(contexts(),voice,1.0,"mock",{},batch=batch2,extra_stop_event=stop)
        replayed=[(seed,t) for seed,ts in calls for t in ts]
        self.assertTrue(all("失败" in t for _,t in replayed),replayed)
        self.assertEqual(lib.list_failures()["total"],2)
        self.assertEqual(len(failure_store.RetryFailures(lib._failure_file()).rows),0)
        self.assertEqual(batch2["retry_pending"],0)
        self.assertEqual(batch2["retry_phase"],"idle")
        for row in lib.list_failures()["items"]:
            self.assertEqual(row["attempts"],3)
            self.assertEqual(row["retry_count"],2)
        self.assertEqual(len(published),62)
        self.assertFalse(list(self.root.rglob("*.part")))
