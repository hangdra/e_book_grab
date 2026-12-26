"""Real independent Opus migration codec regression, isolated temporary pools only."""
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from synthesis.src.novel_tts.services.asset_pool import AssetPool, _hash_pcm
from synthesis.src.novel_tts.platform import audio


class MigrationCodecBatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="migration-codec-batch-")
        self.root=Path(self.tmp.name)
        self.rate=24000
        # Distinct synthetic PCM parts, each exactly .4s; no novel text/audio.
        count=9600
        t=np.arange(count,dtype=np.float32)/self.rate
        self.pieces=[(.08*np.sin(2*np.pi*(220+37*i)*t)).astype(np.float32) for i in range(6)]
        self.pcm=np.concatenate(self.pieces)
        self.parts=[dict(start=i*count,count=count,key="",reuse_key="") for i in range(len(self.pieces))]

    def tearDown(self):self.tmp.cleanup()

    def test_batch_exact_cold_decode_and_writer_unlocked(self):
        old=AssetPool(self.root/"serial")
        legacy=old.prepare(self.pcm,self.rate,self.parts,1.0,"opus",24000)
        ref=old.read(legacy)
        pool=AssetPool(self.root/"batch")
        active=0;peak=0;sizes=[];lock=threading.Lock();original=audio.encode_verify_opus_batch
        def observed(pieces,rate,bitrate,temp_root):
            nonlocal active,peak
            # Encoder must not hold SQLite's writer transaction. This also
            # exercises a reader/writer interleaving with two codec workers.
            with sqlite3.connect(pool.db_path,timeout=1) as db:
                db.execute("BEGIN IMMEDIATE");db.rollback()
            with lock:
                active+=1;peak=max(peak,active);sizes.append(len(pieces))
            try:return original(pieces,rate,bitrate,temp_root)
            finally:
                with lock:active-=1
        with patch.object(audio,"encode_verify_opus_batch",side_effect=observed):
            recipe=pool.prepare_migration_opus(self.pcm,self.rate,self.parts,group_size=3)
        self.assertEqual(sorted(sizes),[3,3]);self.assertGreaterEqual(peak,1);self.assertLessEqual(peak,2)
        self.assertTrue(np.array_equal(pool.read(recipe),ref))
        # Discard warmed verification cache and cold-decode the actual
        # published compressed BLOBs; no reliance on in-memory audio.
        with pool._pcm_cache_lock:
            pool._pcm_cache.clear();pool._pcm_cache_bytes=0
        self.assertTrue(np.array_equal(pool.read(recipe),ref))
        self.assertEqual(pool.stats()["unique_blob_bytes"],old.stats()["unique_blob_bytes"])
        pool.publish("owner","g",recipe)
        self.assertEqual(pool.stats()["references"],6)
        with pool._checkpoint_connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM keys").fetchone()[0],0)
        # Hot cache must not mask corrupted persistent BLOBs.
        pool.read(recipe)
        with pool._tx() as db:
            pack=db.execute("SELECT pack FROM assets WHERE id=?",(recipe["parts"][0]["asset_id"],)).fetchone()[0]
            blob=bytes(db.execute("SELECT blob FROM packs WHERE id=?",(pack,)).fetchone()[0])
            db.execute("UPDATE packs SET blob=? WHERE id=?",(b"X"+blob[1:],pack))
        with self.assertRaises(ValueError):pool.read(recipe)

    def test_batch_failure_falls_back_to_independent_streams(self):
        pool=AssetPool(self.root/"fallback")
        with patch.object(audio,"encode_verify_opus_batch",side_effect=RuntimeError("simulated batch failure")):
            r=pool.prepare_migration_opus(self.pcm,self.rate,self.parts,group_size=3)
        self.assertEqual(len(pool.read(r)),len(self.pcm))
        self.assertEqual(len(r["parts"]),6)
        self.assertEqual(pool.stats()["assets"],6)

    def test_failed_verification_commits_nothing(self):
        pool=AssetPool(self.root/"failure")
        original=audio.encode_verify_opus_batch
        def invalid(pieces,rate,bitrate,temp_root):
            rows,e,v=original(pieces,rate,bitrate,temp_root)
            blob,pcm=rows[0];rows[0]=(blob,pcm[:-1])
            return rows,e,v
        with patch.object(audio,"encode_verify_opus_batch",side_effect=invalid):
            with self.assertRaises(ValueError):pool.prepare_migration_opus(self.pcm,self.rate,self.parts,group_size=3)
        self.assertEqual(pool.stats()["assets"],0)
        with pool._checkpoint_connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM staged").fetchone()[0],0)

    def test_exact_reuse_and_no_repeat_codec(self):
        pool=AssetPool(self.root/"reuse")
        first=pool.prepare_migration_opus(self.pcm,self.rate,self.parts,group_size=3)
        pool.publish("first","g",first)
        size=pool.stats()["unique_blob_bytes"]
        with patch.object(audio,"encode_verify_opus_batch",side_effect=AssertionError("existing exact assets should be reused")), \
             patch.object(audio,"save_encoded",side_effect=AssertionError("must not reencode exact reused assets")):
            second=pool.prepare_migration_opus(self.pcm,self.rate,self.parts,group_size=3)
        pool.publish("second","g",second)
        self.assertEqual([r["asset_id"] for r in first["parts"]],[r["asset_id"] for r in second["parts"]])
        self.assertEqual(pool.stats()["unique_blob_bytes"],size)
        self.assertEqual(pool.stats()["references"],12)
