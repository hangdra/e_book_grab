"""CPU-only compressed checkpoint durability, lock scope and publication tests."""
import json
import os
import sys
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager,closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


class PendingPoolTests(unittest.TestCase):
    def setUp(self):
        self.tmp=self.enterContext(tempfile.TemporaryDirectory())
        self.root=Path(self.tmp)
        self.enterContext(patch.dict(os.environ,NOVEL_TTS_DATA_DIR=self.tmp,NOVEL_TTS_CACHE_DIR=self.tmp+"/cache",
                                     NOVEL_TTS_SHARED_POOL="1",NOVEL_TTS_SENTENCE_VARIANTS="1"))
        self.enterContext(patch.object(sys,"path",[str(Path(__file__).resolve().parents[1]/"synthesis"/"src"),*sys.path]))
        from novel_tts.services import pool_corpus,library,synth
        from novel_tts.platform import audio
        self.pc,self.lib,self.synth,self.audio=pool_corpus,library,synth,audio

    def test_new_asset_transaction_atomic_and_gc_concurrent(self):
        import numpy as np
        pc=self.pc
        c=pc.pending_chunk(self.root/"a"/"partial",0,0,"group","config",24000,"opus",24000)
        pool=c.pool
        pcm=np.full(2400,.1,np.float32)
        original_tx=pool._tx
        @contextmanager
        def fault_tx():
            with original_tx() as db:
                yield db
                raise RuntimeError("injected before durable pin commit")
        with patch.object(pool,"_tx",fault_tx):
            with self.assertRaises(RuntimeError):
                c.put((0,0),"key","reuse",0,pcm,seed=7)
        self.assertEqual(pool.stats()["assets"],0)
        self.assertEqual(pool.stats()["pending_refs"],0)
        # During slow encode the writer lock must be available to another
        # connection and GC. No newly captured PCM is counted until commit.
        start=threading.Event();resume=threading.Event()
        real=self.audio.save_encoded
        def check_lock(*a,**k):
            with closing(sqlite3.connect(pool.db_path,timeout=.2)) as db:
                db.execute("BEGIN IMMEDIATE")
                db.rollback()
            start.set()
            if not resume.wait(5):raise RuntimeError("test encode gate timed out")
            return real(*a,**k)
        with patch.object(self.audio,"save_encoded",side_effect=check_lock):
            with ThreadPoolExecutor(max_workers=2) as ex:
                work=ex.submit(c.put,(0,0),"key","reuse",0,pcm,7)
                self.assertTrue(start.wait(3))
                self.assertEqual(pool.gc(dry_run=False)["assets"],0)
                self.assertEqual(pool.stats()["pending_refs"],0)
                resume.set();item=work.result(timeout=5)
        self.assertTrue(item["encoded"])
        self.assertGreater(item["inserted_bytes"],0)
        self.assertGreater(item["encode_ms"],0)
        self.assertGreater(item["verify_ms"],0)
        self.assertGreater(item["tx_ms"],0)
        self.assertEqual(item["seed"],7)
        self.assertAlmostEqual(item["raw_peak"],.1,places=5)
        self.assertEqual(pool.gc(dry_run=False)["assets"],0)
        reopened=pc.pending_chunk(self.root/"a"/"partial",0,0,"group","config",24000,"opus",24000)
        old=reopened.get_all()[(0,0)]
        self.assertEqual(old["asset_id"],item["asset_id"])
        self.assertEqual(len(reopened.read(old)),2400)
        peer=pc.pending_chunk(self.root/"b"/"partial",0,0,"other","config",24000,"opus",24000)
        with patch.object(self.audio,"save_encoded",side_effect=AssertionError("reused asset re-encoded")):
            again=peer.put((0,0),"key","reuse",0,pcm,seed=7)
        self.assertEqual(again["asset_id"],item["asset_id"])
        self.assertFalse(again["encoded"]);self.assertTrue(again["reused_asset"])
        self.assertEqual(again["inserted_bytes"],0)
        stats=pool.stats()
        self.assertEqual(stats["pending_chunks"],2)
        self.assertEqual(stats["pending_refs"],2)
        self.assertEqual(stats["pending_unique_bytes"],item["inserted_bytes"])
        self.assertEqual(stats["pending_only_bytes"],item["inserted_bytes"])
        self.assertEqual(stats["pending_logical_bytes"],2*item["inserted_bytes"])
        c.release()
        self.assertEqual(pool.gc(dry_run=False)["assets"],0)
        peer.release()
        self.assertEqual(pool.gc(dry_run=False)["assets"],1)

    def test_portable_export_strips_internal_checkpoint_and_index(self):
        import numpy as np
        from zipfile import ZipFile
        from reader_app.portable import _write_audio_tree
        pc=self.pc
        directory=self.root/"portable";directory.mkdir()
        checkpoint=pc.pending_chunk(directory/"partial",0,0,"group","config",24000,"wav",0)
        item=checkpoint.put((0,0),"key","reuse",0,np.full(960,.1,np.float32))
        recipe=checkpoint.compose([dict(asset_id=item["asset_id"],start=0,count=960,key="key",reuse_key="reuse",variant_slot=0)],1.0,960)
        manifest_path=directory/"c0000-000.json"
        result=SimpleNamespace(pool_recipe=recipe,pending_checkpoint=checkpoint,sample_rate=24000)
        manifest=pc.prepare(result,manifest_path,"wav",0)
        manifest.update(chapter=0,chunk=0,first=0,count=1,format="wav",ext="wav",bytes=1964,duration_ms=40)
        manifest_path.write_text(json.dumps(manifest),encoding="utf8")
        internal=dict(manifest,file="c0000-000.wav",manifest=manifest_path.name)
        (directory/"index.json").write_text(json.dumps({"chapters":[{"index":0,"chunks":[internal]}]}),encoding="utf8")
        archive=self.root/"portable.zip"
        with ZipFile(archive,"w") as z:
            _write_audio_tree(z,directory,"readaloud/1")
        with ZipFile(archive) as z:
            exported=json.loads(z.read("readaloud/1/c0000-000.json"))
            index=json.loads(z.read("readaloud/1/index.json"))
            for row in (exported,index["chapters"][0]["chunks"][0]):
                self.assertFalse({"pool","pool_owner","pool_generation","pending_checkpoint"}&row.keys())
            self.assertEqual(exported["bytes"],len(z.read("readaloud/1/c0000-000.wav")))
        self.assertIn("pending_checkpoint",json.loads(manifest_path.read_text(encoding="utf8")))
        # Reader HTTP metadata uses sanitized JSON bytes while keeping the
        # original on-disk manifest for internal recipe validation/playback.
        import io
        from reader_app.server import public_readaloud_manifest, Handler
        safe=public_readaloud_manifest(manifest)
        headers={}
        fake=SimpleNamespace(send_response=lambda status:None,_common_headers=lambda:None,
                             send_header=lambda k,v:headers.__setitem__(k,v),end_headers=lambda:None,wfile=io.BytesIO())
        Handler._send_json(fake,safe)
        payload=fake.wfile.getvalue()
        self.assertEqual(int(headers["Content-Length"]),len(payload))
        self.assertFalse({"pool","pool_owner","pool_generation","pending_checkpoint"}&json.loads(payload).keys())
        self.assertTrue(pc.valid(manifest))

    def test_manifest_faults_idempotent_release_and_resume_cleanup(self):
        import numpy as np
        lib,pc,synth=self.lib,self.pc,self.synth
        index={"version":1,"books":{}}
        voice=synth.VoiceAsset("test","test","preset")
        variant=lib.variant_id_for("test",1)
        profile={"format":"opus","bitrate":24000,"ext":"ogg","label":"test"}
        rows=["Hello.","World."]
        engine=SimpleNamespace(name="mock",synthesize_batch=lambda jobs,**kw:
                               [np.full(960,.1 if t=="Hello." else .2,np.float32) for t,_ in jobs])
        with patch.object(lib,"_load_index",return_value=index),patch.object(lib,"_save_index"), \
             patch.object(synth,"_engine_for",return_value=engine), \
             patch.object(synth.quality,"check_audio",return_value=synth.quality.QualityReport()), \
             patch.object(synth,"_slow_rate",return_value=None):
            lib.register("test-book","test", [{"index":0,"title":"test","sentences":rows}],total=1)
            lib._save_voices("test-book",dict(version=2,default=variant,
                           voices={variant:lib._variant_meta("test","test",1,"mock",2)}))
            meta=lib._read_book("test-book")
            scope=lib._variant_dir("test-book",variant)/"partial"
            results=[]
            synth.synthesize_groups_streaming([rows],voice,auto_markup=False,
                partial_dir=scope,group_keys=[(0,0)],on_group=lambda i,r:results.append(r),
                checkpoint_factory=lambda *a:pc.pending_chunk(*a,"opus",24000))
            self.assertEqual(len(results),1)
            result=results[0];pool=pc.get_pool()
            self.assertFalse(any(scope.glob("*.part")))
            self.assertEqual(pool.stats()["pending_refs"],2)
            self.assertEqual(pool.stats()["assets"],2)
            manifest_path=lib.chunk_manifest_path("test-book",variant,0,0)
            real_write=lib._atomic_write_json
            def write_fault(path,data):
                if path==manifest_path:raise OSError("injected manifest failure")
                return real_write(path,data)
            def save():
                return lib._save_chunk("test-book",variant,meta,0,0,0,rows,result,voice,1.,2,profile)
            with patch.object(self.audio,"save_encoded",side_effect=AssertionError("final recipe must not re-encode")):
                # No fake/inconsistent count, gain, rate or owner may publish.
                for name, value in (("pool_recipe",dict(result.pool_recipe,count=result.sample_count+1)),
                                    ("pool_recipe",dict(result.pool_recipe,gain=result.pool_gain+1)),
                                    ("pool_recipe",dict(result.pool_recipe,sample_rate=result.sample_rate+1)),
                                    ("pending_checkpoint",None), ("pool_recipe",None)):
                    with patch.object(result,name,value):
                        with self.assertRaises(ValueError):save()
                    self.assertEqual(pool.stats()["pending_refs"],2)
                    self.assertEqual(pool.stats()["references"],0)
                with patch.object(lib,"_atomic_write_json",side_effect=write_fault):
                    with self.assertRaises(OSError):save()
                self.assertEqual(pool.stats()["pending_refs"],2)
                self.assertEqual(pool.stats()["references"],2)
                self.assertEqual(pool.gc(dry_run=False)["assets"],0)
                with patch.object(lib,"_write_summary",side_effect=OSError("injected summary failure")):
                    with self.assertRaises(OSError):save()
                self.assertEqual(pool.stats()["pending_refs"],2)
                self.assertEqual(pool.stats()["references"],2)  # deterministic final generation
                published=pc.read_manifest(manifest_path)
                self.assertTrue(pc.valid(published))
                with patch.object(pc,"release_checkpoint",side_effect=OSError("injected release failure")):
                    final=save()
                self.assertEqual(final["pool_generation"],published["pool_generation"])
                self.assertEqual(pool.stats()["pending_refs"],2)
                self.assertEqual(pool.stats()["references"],2)
                # On restart/job planning, a complete manifest+summary proves
                # precisely which persisted pending generation can be released.
                job,_=lib._prepare_book_job("test-book",[0],voice,1.,False,"mock",profile)
                self.assertEqual(job["status"],"done")
                self.assertEqual(pool.stats()["pending_refs"],0)
                self.assertEqual(pool.stats()["references"],2)
            self.assertIsNone(result.audio)
            self.assertEqual(len(pool.read(final["pool"])),result.sample_count)
            self.assertEqual(final["duration_ms"],round(result.sample_count / result.sample_rate * 1000))
            self.assertTrue(pc.valid(final))
            self.assertFalse(any(scope.glob("*.part")))
            public=lib.chapter_manifest("test-book",0,0,variant)
            self.assertFalse({"pool","pool_owner","pool_generation","pending_checkpoint"}&public.keys())

if __name__=="__main__":
    unittest.main()


