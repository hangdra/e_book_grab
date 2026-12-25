"""Read-only batch admission against real mock-engine published SQLite assets."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

from novel_tts.services import library as lib, batch_admission, synth, pool_corpus, failure_store
from novel_tts.platform import paths

class NoopAdmission(unittest.TestCase):
    def setUp(self):
        import numpy as np
        self.temp=TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(batch_admission.close_probe)
        root=self.temp.name
        self.enterContext(patch.dict(os.environ,dict(NOVEL_TTS_DATA_DIR=root,NOVEL_TTS_CACHE_DIR=root+"/cache",
            NOVEL_TTS_TMP=root+"/tmp",NOVEL_TTS_SHARED_POOL="1",NOVEL_TTS_SENTENCE_VARIANTS="1",NOVEL_TTS_ENGINE="mock")))
        Path(root,"tmp").mkdir()
        self.index={"version":1,"books":{}}
        self.enterContext(patch.object(lib,"_load_index",return_value=self.index))
        self.enterContext(patch.object(lib,"_save_index"))
        self.enterContext(patch.object(lib,"_JOBS",{}))
        self.enterContext(patch.object(lib,"_BATCH",dict(id="previous",status="done",message="keep")))
        self.enterContext(patch.object(lib,"_BATCH_LOADED",True))
        self.voice=synth.VoiceAsset("test","test","preset")
        self.enterContext(patch.object(lib.voice_service,"resolve",return_value=self.voice))
        self.variant=lib.variant_id_for("test",1.)
        self.engine=SimpleNamespace(name="mock",version="test",synthesize_batch=lambda jobs,**kwargs:[np.full(480,.1,np.float32) for _ in jobs])
        self.enterContext(patch.object(synth,"_engine_for",return_value=self.engine))
        self.enterContext(patch.object(synth.quality,"check_audio",return_value=synth.quality.QualityReport()))
        self.enterContext(patch.object(synth,"_slow_rate",return_value=None))

    def publish(self,book,chapters=2):
        data=[dict(index=i,title="test",sentences=[f"First {i}.",f"Second {i}."]) for i in range(chapters)]
        lib.register(book,book,data,total=chapters)
        lib._save_voices(book,dict(version=2,default=self.variant,voices={self.variant:lib._variant_meta("test","test",1,"mock",2)}))
        meta=lib._read_book(book)
        folder=lib._variant_dir(book,self.variant)/"partial"
        for i in range(chapters):
            lines=data[i]["sentences"];out=[]
            synth.synthesize_groups_streaming([lines],self.voice,auto_markup=False,partial_dir=folder,group_keys=[(i,0)],
                on_group=lambda i,r:out.append(r))
            lib._save_chunk(book,self.variant,meta,i,0,0,lines,out[0],self.voice,1.,2,{"format":"wav","bitrate":0})
        return book

    def request(self,book,chapters=None):return [dict(book_id=book,chapters=chapters)]
    def inspect(self,book,chapters=None):
        return batch_admission.inspect(lib,lib._merge_batch_requests(self.request(book,chapters)),self.voice,1.)

    def test_completed_preserves_history_and_no_model_or_gpu(self):
        a=self.publish("test-a"); b=self.publish("test-b")
        docs={str(p):p.read_bytes() for p in (lib.locate(a)/"book.json",lib._voices_file(lib.locate(a)),
                                               lib.chunk_manifest_path(a,self.variant,0,0))}
        with patch.object(lib,"_prepare_book_job",side_effect=AssertionError("preparation")), \
             patch.object(lib,"_batch_plan_item",side_effect=AssertionError("old planning")), \
             patch.object(lib,"_save_batch",side_effect=AssertionError("save")), \
             patch.object(lib,"try_acquire_generation_slot",side_effect=AssertionError("new task")), \
             patch("novel_tts.engines.qwen3tts.vram_info") as gpu:
            begin=time.perf_counter()
            r=lib.start_batch_job(self.request(a,[0])+self.request(b,[1]),voice_id="test",engine="qwen3tts",
                                  profile_id="opus-24")
            elapsed=(time.perf_counter()-begin)*1000
            self.assertTrue(r["no_op"],r);self.assertEqual(r["published_chunks"],2)
            self.assertEqual(r["book_count"],2);gpu.assert_not_called()
        self.assertEqual(lib._BATCH["id"],"previous");self.assertFalse(lib._GEN_LOCK.locked())
        self.assertEqual(lib._JOBS,{})
        self.assertEqual(docs,{p:Path(p).read_bytes() for p in docs})
        print(f"Two published books / 2 chapters: no-op {elapsed:.1f} ms")

    def test_empty_selection_and_empty_books(self):
        with patch.object(lib.voice_service,"resolve",side_effect=AssertionError("voice resolution")):
            self.assertTrue(lib.start_batch_job([])["no_op"])
            self.assertTrue(lib.start_batch_job(self.request("test-a",[]))["no_op"])

    def test_existing_assets_do_not_prove_new_occurrence(self):
        a=self.publish("test-a")
        lib.register("test-new","new",[dict(index=0,title="test",sentences=["First 0.","Second 0."])],total=1)
        result,invalid=self.inspect("test-new")
        self.assertIsNone(result);self.assertEqual(invalid,{})
        self.assertIsNone(batch_admission.inspect(lib,lib._merge_batch_requests(self.request(a)),
            synth.VoiceAsset("other","other","preset"),1.)[0])

    def test_missing_assets_and_manifest_never_completed(self):
        a=self.publish("test-a")
        manifest=pool_corpus.read_manifest(lib.chunk_manifest_path(a,self.variant,0,0))
        pool=pool_corpus.get_pool()
        # Seed the UI TTL cache, then remove exactly one test reference.
        self.assertTrue(pool_corpus.valid(manifest,cached=True))
        self.assertTrue(self.inspect(a)[0]["no_op"])
        self.assertTrue(self.inspect(a)[0]["no_op"])
        with pool._tx() as db:
            db.execute("UPDATE refs SET position=999 WHERE owner=? AND generation=? AND position=0",
                      (manifest["pool_owner"],manifest["pool_generation"]))
        result,invalid=self.inspect(a)
        self.assertIsNone(result);self.assertEqual(invalid,{a:{(0,0)}})
        plan=lib._batch_plan_item(a,None,self.variant,False,invalid[a])
        self.assertGreaterEqual(plan["pending_chunks"],1)
        path=lib.chunk_manifest_path(a,self.variant,1,0)
        self.assertTrue(path.resolve().is_relative_to(Path(self.temp.name).resolve()))
        path.unlink()
        result,invalid=self.inspect(a,[1])
        self.assertIsNone(result);self.assertEqual(invalid,{a:{(1,0)}})

    def test_pending_and_manual_retry_not_noop(self):
        a=self.publish("test-a")
        scope=pool_corpus.checkpoint_scope_path(lib._variant_dir(a,self.variant)/"partial")
        pool=pool_corpus.get_pool()
        with pool._tx() as db:
            db.execute("INSERT INTO pending_chunks VALUES(?,?,?,?,?,?,?,?,?,?)",
                      ("p","g",scope,1,0,"hash","config",24000,"wav",0))
        self.assertTrue(self.inspect(a,[0])[0]["no_op"])
        self.assertIsNone(self.inspect(a,[1])[0])
        with patch.object(batch_admission,"inspect",side_effect=AssertionError("manual retry never uses noop")), \
             patch.object(lib,"_batch_plan_item",side_effect=RuntimeError("normal planning entered")):
            for args in (dict(overwrite=True),dict(retry_ids=["a"])):
                with self.assertRaisesRegex(RuntimeError,"normal planning"):
                    lib.start_batch_job(self.request(a),voice_id="test",**args)

    def test_failed_and_deferred_positions_block_only_own_scope(self):
        a=self.publish("test-a")
        row=dict(book_id=a,variant_id=self.variant,chapter=1,chunk=0,sentence_index=0,part_index=0,
                 raw_text="First 1.",text="First 1.",reason="duration_too_long",message="QC")
        failure_store.record(lib._failure_file(),row)
        self.assertIsNone(self.inspect(a,[1])[0])
        self.assertTrue(self.inspect(a,[0])[0]["no_op"])
        from contextlib import closing
        with closing(failure_store._connect(lib._failure_file(),create=True)) as db,db:
            db.execute("CREATE TABLE IF NOT EXISTS retry_failures(identity TEXT PRIMARY KEY,payload TEXT NOT NULL)")
            scope=pool_corpus.checkpoint_scope_path(lib._variant_dir(a,self.variant)/"partial")
            key=json.dumps([scope,[0,0],"hash","config",[0,0],"part"])
            db.execute("INSERT INTO retry_failures VALUES(?,?)",(key,"{}"))
        self.assertIsNone(self.inspect(a,[0])[0])

    def test_real_api(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from novel_tts.api.reader import router
        a=self.publish("test-a")
        app=FastAPI(); app.include_router(router)
        client=TestClient(app)
        for books,reason in (([],"empty_selection"),(self.request(a,[0]),"already_complete")):
            r=client.post("/api/v1/reader/batch/job",json={"books":books,"voice_id":"test"})
            self.assertTrue(r.is_success,r.text)
            self.assertTrue(r.json()["no_op"]);self.assertEqual(r.json()["reason"],reason)
