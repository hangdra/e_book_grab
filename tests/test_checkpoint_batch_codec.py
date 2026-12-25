"""Real Opus batch codec transaction and bounded queue regressions (CPU/TEMP)."""
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import numpy as np


class CheckpointBatchCodecTest(unittest.TestCase):
    def setUp(self):
        src=str(Path(__file__).resolve().parents[1]/"synthesis/src")
        self.enterContext(patch.object(sys,"path",[src,*sys.path]))
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, NOVEL_TTS_DATA_DIR=str(self.root/"data"),
            NOVEL_TTS_CACHE_DIR=str(self.root/"cache"), NOVEL_TTS_TMP=str(self.root),
            NOVEL_TTS_SHARED_POOL="1",NOVEL_TTS_CHECKPOINT_BATCH_SIZE="8",
            NOVEL_TTS_CHECKPOINT_BATCH_WAIT_MS="30",NOVEL_TTS_CHECKPOINT_QUEUE_ITEMS="256",
            NOVEL_TTS_CHECKPOINT_QUEUE_MIB="128"))
        from novel_tts.platform import audio
        from novel_tts.services.asset_pool import AssetPool
        from novel_tts.services import pool_corpus
        self.audio=audio;self.AssetPool=AssetPool;self.corpus=pool_corpus

    def _requests(self,n=8,alias=False):
        rng=np.random.default_rng(42)
        counts=[240,479,480,481,12001,24000,36001,96000]
        values=[rng.integers(-16000,16001,size=counts[i],dtype=np.int16).astype(np.float32)/32768.0
                for i in range(n)]
        if alias:values[-1]=values[0]
        ck=self.corpus.pending_chunk(self.root/"bookA",0,0,"text","config",24000,"opus",24000)
        other=self.corpus.pending_chunk(self.root/"bookB",0,0,"text","config",24000,"opus",24000)
        reqs=[]
        for i,v in enumerate(values):
            selected=other if alias and i==n-1 else ck
            reqs.append(dict(checkpoint=selected.info,ident=(i,0),key=f"key-{i}",reuse_key=f"reuse-{i}",
                             slot=i%4,pcm=v,seed=42+i%4))
        return ck,other,reqs

    def test_independent_opus_batch_matches_canonical_pcm_and_alias(self):
        if not self.audio.ffmpeg_available():self.skipTest("FFmpeg unavailable")
        from novel_tts.services.asset_pool import _hash_pcm
        ck,other,reqs=self._requests(alias=True)
        baseline=self.AssetPool(self.root/"baseline")
        original=[baseline.checkpoint_put(**r) for r in reqs]
        batch=ck.pool.checkpoint_put_many(reqs)
        self.assertTrue(all(isinstance(x,dict) for x in batch),batch)
        self.assertEqual(batch[0]["codec_batch"]["items"],7)
        self.assertEqual(batch[0]["tx_batch"]["items"],8)
        self.assertEqual(ck.pool.stats()["assets"],7)
        self.assertEqual(ck.pool.stats()["pending_refs"],8)
        self.assertEqual(ck.pool.stats()["staged"],0)
        self.assertEqual(batch[0]["asset_id"],batch[-1]["asset_id"])
        for a,b,r in zip(original,batch,reqs):
            self.assertEqual(a["asset_id"],b["asset_id"])
            key=r["checkpoint"];old=baseline.checkpoint_read(key["owner"],key["generation"],a)
            new=ck.pool.checkpoint_read(key["owner"],key["generation"],b)
            self.assertTrue(np.array_equal(old,new))
            self.assertEqual(_hash_pcm(old),_hash_pcm(new))
            self.assertEqual(len(new),len(r["pcm"]))
            self.assertEqual(b["variant_slot"],r["slot"])
            self.assertEqual(b["seed"],r["seed"])
        self.assertEqual(ck.pool.stats()["pending_refs"],8)
        again=ck.pool.checkpoint_put_many(reqs)
        self.assertTrue(all(not m["encoded"] for m in again))
        self.assertEqual(ck.pool.stats()["assets"],7)
        self.assertEqual(ck.pool.stats()["pending_refs"],8)

    def test_batch_transaction_fault_rolls_back_and_isolates_one_row(self):
        if not self.audio.ffmpeg_available():self.skipTest("FFmpeg unavailable")
        ck,_,reqs=self._requests(3)
        with closing(sqlite3.connect(ck.pool.db_path)) as db,db:
            db.execute("""CREATE TRIGGER bad_row BEFORE INSERT ON pending_parts
                       WHEN NEW.sentence=1 BEGIN SELECT RAISE(ABORT,'fault'); END""")
        out=ck.pool.checkpoint_put_many(reqs)
        self.assertIsInstance(out[1],sqlite3.IntegrityError)
        self.assertTrue(all(isinstance(out[i],dict) for i in (0,2)))
        self.assertEqual(set(ck.get_all()),{(0,0),(2,0)})
        self.assertEqual(ck.pool.stats()["assets"],2)
        with closing(sqlite3.connect(ck.pool.db_path)) as db,db:
            db.execute("DROP TRIGGER bad_row")
        again=ck.pool.checkpoint_put_many(reqs)
        self.assertTrue(all(isinstance(x,dict) for x in again))
        self.assertEqual(set(ck.get_all()),{(0,0),(1,0),(2,0)})
        self.assertEqual(ck.pool.stats()["assets"],3)
        self.assertEqual(ck.pool.stats()["pending_refs"],3)

    def test_shared_codec_fault_isolates_actual_failed_stream(self):
        if not self.audio.ffmpeg_available():self.skipTest("FFmpeg unavailable")
        ck,_,reqs=self._requests(3)
        save=self.audio.save_encoded
        def fail(path,pcm,*args,**kwargs):
            if len(pcm)==len(reqs[1]["pcm"]):
                raise OSError("one stream actually failed")
            return save(path,pcm,*args,**kwargs)
        with patch.object(self.audio,"encode_verify_opus_batch",side_effect=RuntimeError("simulated shared process failure")),patch.object(self.audio,"save_encoded",side_effect=fail):
            out=ck.pool.checkpoint_put_many(reqs)
        self.assertIsInstance(out[1],OSError)
        self.assertTrue(all(isinstance(out[i],dict) for i in (0,2)))
        self.assertGreater(out[0]["codec_batch_fallback_ms"],0)
        self.assertEqual(set(ck.get_all()),{(0,0),(2,0)})
        self.assertEqual(ck.pool.stats()["assets"],2)
        again=ck.pool.checkpoint_put_many(reqs)
        self.assertTrue(all(isinstance(x,dict) for x in again))
        self.assertEqual(ck.pool.stats()["assets"],3)

    def test_systemic_disk_full_does_not_retry_or_publish(self):
        if not self.audio.ffmpeg_available():self.skipTest("FFmpeg unavailable")
        ck,_,reqs=self._requests(2)
        with patch.object(ck.pool,"_tx",side_effect=sqlite3.OperationalError("database or disk is full")) as tx:
            with self.assertRaisesRegex(sqlite3.OperationalError,"disk is full"):
                ck.pool.checkpoint_put_many(reqs)
        self.assertEqual(tx.call_count,1)
        self.assertEqual(ck.pool.stats()["assets"],0)
        self.assertEqual(ck.pool.stats()["pending_refs"],0)

    def test_formal_streaming_path_uses_real_codec_batch(self):
        if not self.audio.ffmpeg_available():self.skipTest("FFmpeg unavailable")
        import hashlib
        from types import SimpleNamespace
        from dataclasses import replace
        from novel_tts.engines import performance
        from novel_tts.services import synth,failure_store
        def generate(jobs,**kw):
            self.assertEqual(performance.snapshot()["pipeline"]["phases"]["producer"]["phase"],"engine_infer")
            out=[]
            for text,_ in jobs:
                seed=int.from_bytes(hashlib.sha256(text.encode()).digest()[:8],"little")
                w=np.random.default_rng(seed).integers(-16000,16001,size=1801,dtype=np.int16)
                out.append(w.astype(np.float32)/32768.)
            return out
        engine=SimpleNamespace(name="mock",synthesize_batch=generate)
        rows=[f"测试独立编号{i}。" for i in range(12)]
        retries=failure_store.RetryFailures(self.root/"retry.sqlite3")
        published=[]
        def factory(scope,ch,chunk,group_hash,config,rate):
            return self.corpus.pending_chunk(scope,ch,chunk,group_hash,config,rate,"opus",24000)
        def on_group(_g,result):
            published.append(result)
        def check_audio(*_args,**_kwargs):
            phases=performance.snapshot()["pipeline"]["phases"]
            self.assertEqual((phases.get("qc") or phases["producer"])["phase"],"quality_delivery")
            return synth.quality.QualityReport(ok=True,issues=[])
        performance.reset_pipeline()
        with patch.object(synth,"_engine_for",return_value=engine),patch.object(synth.quality,"check_audio",
              side_effect=check_audio),patch.object(synth,"_slow_rate",return_value=None),              patch.object(synth,"settings",replace(synth.settings,batch_size=32)),              patch.dict(os.environ,NOVEL_TTS_SENTENCE_VARIANTS="1"):
            result=synth.synthesize_groups_streaming([rows],synth.VoiceAsset("test","test","preset"),
                auto_markup=False,partial_dir=self.root/"partial",group_keys=[(0,0)],
                checkpoint_factory=factory,retry_failures=retries,
                sampling={"seed":42},on_group=on_group)
        stats=performance.snapshot()["pipeline"];performance.finish_pipeline()
        self.assertEqual(result["parts"],12)
        self.assertEqual(len(published),1)
        self.assertEqual(stats["checkpoint"]["committed_parts"],12)
        self.assertEqual(stats["checkpoint"]["consumed_parts"],12)
        self.assertEqual(stats["stages"]["checkpoint_codec_batch_encode"]["items"],12)
        self.assertEqual(stats["stages"]["checkpoint_tx_batch"]["items"],12)
        for stage in ("engine_infer","quality_check","quality_delivery"):
            self.assertEqual(stats["stages"][stage]["items"],12)
            self.assertEqual(stats["stages"][stage]["calls"],1)
            self.assertGreaterEqual(stats["stages"][stage]["elapsed_ms"],0)
        self.assertGreaterEqual(stats["stages"]["quality_delivery"]["elapsed_ms"],
                                stats["stages"]["quality_check"]["elapsed_ms"])
        self.assertEqual(self.corpus.get_pool().stats()["assets"],12)
        self.assertFalse(list(self.root.rglob("*.part")))

    def test_timer_flush_without_another_enqueue_and_stop_accounting(self):
        from novel_tts.services.checkpoint_adapter import PendingEncoder
        from novel_tts.engines import performance
        committed=threading.Event();consumed=[]
        performance.reset_pipeline()
        with patch("novel_tts.services.checkpoint_adapter._available_ram",return_value=12*1024**3):
            enc=PendingEncoder(bulk=True)
            def runner(items):
                committed.set()
                return items
            try:
                enc.submit_batched("last",runner,8,consumed.extend)
                self.assertTrue(committed.wait(1),"residual package must flush without additional producer calls")
                self.assertEqual(enc.pending_parts,1)
                enc.drain(consumed.extend,all=True)
                self.assertEqual(consumed,["last"])
                self.assertEqual(enc.pending_parts,0)
                self.assertEqual(enc.pending_bytes,0)
            finally:enc.shutdown();performance.finish_pipeline()

    def test_ram_downsize_drains_prior_ownership_and_keeps_true_peak(self):
        from novel_tts.services.checkpoint_adapter import PendingEncoder
        from novel_tts.engines import performance
        gate=threading.Event();consumed=[]
        performance.reset_pipeline()
        available=[12*1024**3]
        with patch("novel_tts.services.checkpoint_adapter._available_ram",side_effect=lambda:available[0]):
            enc=PendingEncoder(bulk=True)
            def runner(items):
                self.assertTrue(gate.wait(2))
                return items
            try:
                enc.submit_batched("a",runner,50*1024**2,consumed.extend)
                enc.submit_batched("b",runner,50*1024**2,consumed.extend)
                available[0]=3*1024**3
                enc._ram_checked-=3
                timer=threading.Timer(.05,gate.set);timer.daemon=True;timer.start()
                enc.wait_capacity(16*1024**2,1,consumed.extend)
                self.assertEqual(consumed,["a","b"])
                self.assertEqual(enc.pending_bytes,0)
                enc.submit_batched("c",runner,16*1024**2,consumed.extend)
                enc.drain(consumed.extend,all=True)
                stats=performance.snapshot()["pipeline"]["checkpoint"]
                self.assertEqual(consumed,["a","b","c"])
                self.assertEqual(stats["peak_pcm_bytes"],100*1024**2)
                self.assertEqual(stats["pcm_byte_limit"],32*1024**2)
                self.assertEqual(stats["configured_pcm_byte_limit"],128*1024**2)
                self.assertGreater(stats["producer_wait_ms"],0)
                self.assertGreater(stats["window_wait_ms"],0)
            finally:enc.shutdown();performance.finish_pipeline()


if __name__=="__main__":
    unittest.main()
