"""Local chapter coverage counts only matching durable occurrence checkpoints."""
import os
import sys
import tempfile
import sqlite3
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np


class ChapterCheckpointCoverageTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(sys,"path",[str(Path(__file__).resolve().parents[1]/"synthesis/src"),*sys.path]))
        self.enterContext(patch.dict(os.environ,NOVEL_TTS_DATA_DIR=str(self.root/"data"),
            NOVEL_TTS_CACHE_DIR=str(self.root/"cache"),NOVEL_TTS_TMP=str(self.root),
            NOVEL_TTS_SHARED_POOL="1",NOVEL_TTS_SENTENCE_VARIANTS="4"))
        from novel_tts.services import library,chapter_coverage,pool_corpus,synth
        from novel_tts.assets import store
        from novel_tts.assets.model import VoiceAsset
        from novel_tts.platform import audio
        self.lib,self.cc,self.pc,self.s=library,chapter_coverage,pool_corpus,synth
        # Tests switch the entire data-root but deliberately reuse the same
        # book id and second-resolution metadata; isolate in-process caches
        # as a new service process would when switching the data-root.
        self.enterContext(patch.object(library,"_INDEX",None))
        for name in ("_STATS_CACHE","_SUMMARY_CACHE","_BOOK_CACHE","_VOICES_CACHE"):
            self.enterContext(patch.object(library,name,{}))
        self.voice=VoiceAsset("v_coverage","Coverage","preset",engine_hint="mock")
        store.save(self.voice)
        self.voice_id=self.voice.voice_id
        self.variant=library.variant_id_for(self.voice_id,1.0)
        self.enterContext(patch.object(synth,"_engine_for",return_value=SimpleNamespace(name="mock",version="test")))
        self.enterContext(patch.object(synth,"_uses_inline_markup",return_value=False))
        self.enterContext(patch.object(synth,"_uses_quote_dialogue",return_value=True))
        self.profile=next(p for p in audio.reader_profiles() if p["format"]=="wav")
        self.lines=["他道：『你好！』随后离去。","相同的句子。","相同的句子。","第四句话。"]
        self.lib.register("bookcover","coverage",[dict(index=0,title="章",sentences=self.lines)],total=1)
        self.entry=self.lib._variant_meta(self.voice_id,self.voice.name,1.0,"mock",10)
        data=self.lib._empty_voices();data["voices"][self.variant]=self.entry;data["default"]=self.variant
        self.lib._save_voices("bookcover",data)
        self.config,self.rate,self.auto,self.use_markup,self.quote=self.cc._config(self.entry,None)
        self.scope=self.lib._variant_dir("bookcover",self.variant)/"partial"
        self.pcm=np.linspace(-.1,.1,960,dtype=np.float32)
        self.cp=self.pc.pending_chunk(self.scope,0,0,self.lib._hash_sentences(self.lines),self.config,self.rate,"wav",0)

    def put(self,sentence,part,*,checkpoint=None,wrong_key=False,slot=2):
        expected=self.cc._expected_parts(self.config,self.lines[sentence],"","",False,False,True,False,self.s._engine_text_limit())
        base,spoken,share=expected[part]
        key=self.s.streaming_variant_key(base,slot)
        reuse=self.s.streaming_reuse_key(spoken,slot)
        (checkpoint or self.cp).put((sentence,part),"wrong" if wrong_key else key,reuse,slot,self.pcm,seed=42)
        return share,len(expected)

    def status(self,profile=None,voice=None):
        return self.lib.status("bookcover",voice or self.variant,include_checkpoints=True,
                               profile_id=profile or self.profile["id"])

    def test_exact_coverage_incremental_profile_and_union(self):
        # Same durable PCM may be referenced by multiple occurrences; each
        # counts separately, and a global/foreign ref does not count here.
        share,n=self.put(0,0)
        self.assertGreater(n,1)
        a=self.status()
        row=a["chapters"][0]
        self.assertEqual(row["done_chars"],0)
        self.assertEqual(row["coverage_chars"],share)
        self.assertEqual(row["coverage_sentences"],0)
        self.assertEqual(row["checkpoint_partial_sentences"],1)
        self.assertTrue(row["coverage_known"]);self.assertFalse(row["ready"])
        self.assertNotIn("coverage_chars",self.lib.status("bookcover",self.variant)["chapters"][0])
        with patch.object(self.cp.pool,"checkpoint_coverage_exact_snapshot",wraps=self.cp.pool.checkpoint_coverage_exact_snapshot) as query, \
             patch.object(self.cc,"_match_chunk",wraps=self.cc._match_chunk) as matching:
            self.assertEqual(self.status()["chapters"][0]["coverage_chars"],share)
            # Native metadata check still observes external commits, but an
            # unchanged token never causes Python matching or text rehashing.
            self.assertEqual(query.call_count,1)
            self.assertEqual(matching.call_count,0)
            for i in range(1,n):self.put(0,i)
            self.put(1,0);self.put(2,0)
            # Wrong key, correct generation/valid durable BLOB: cannot count.
            self.put(3,0,wrong_key=True)
            row=self.status()["chapters"][0]
            self.assertEqual(row["coverage_chars"],sum(len(x) for x in self.lines[:3]))
            self.assertEqual(row["coverage_sentences"],3)
            self.assertEqual(row["checkpoint_parts"],n+2)
            self.assertEqual(query.call_count,2)
            self.assertEqual(matching.call_count,1)
            # A different audio profile cannot inherit this pending scope.
            self.assertEqual(self.status(profile="opus-24")["chapters"][0]["coverage_chars"],0)
            missing=self.status(voice="v_other-s0100")
            self.assertEqual(missing["coverage_variant_id"],"v_other-s0100")
            self.assertEqual(missing["chapters"][0]["coverage_chars"],0)
        # Published complete block overlapping an unreleased checkpoint
        # counts exactly once. Completed chunk geometry remains old semantics.
        summary={"hash":self.lib._hash_sentences(self.lines),"chunks":{"0":{
            "first":0,"count":len(self.lines),"hash":self.lib._hash_sentences(self.lines),
            "bytes":100,"duration_ms":1000}}}
        self.lib._write_summary("bookcover",self.variant,0,summary)
        data=self.lib._load_voices("bookcover");data["voices"][self.variant]["revision"]+=1
        self.lib._save_voices("bookcover",data)
        row=self.status()["chapters"][0]
        self.assertTrue(row["ready"]);self.assertEqual(row["checkpoint_chars"],0)
        self.assertEqual(row["coverage_chars"],sum(len(x) for x in self.lines))
        self.assertEqual(row["coverage_sentences"],len(self.lines))

    def test_release_and_foreign_generation_never_inflate(self):
        share,n=self.put(0,0)
        foreign=self.pc.pending_chunk(self.scope,0,0,self.lib._hash_sentences(self.lines),
                                     "foreign-config",self.rate,"wav",0)
        self.put(1,0,checkpoint=foreign)
        row=self.status()["chapters"][0]
        self.assertEqual(row["coverage_chars"],share)
        self.cp.release()
        row=self.status()["chapters"][0]
        self.assertEqual(row["coverage_chars"],0)
        self.assertEqual(row["checkpoint_parts"],0)

    def test_external_same_cardinality_replacement_invalid_asset_and_delete(self):
        share,n=self.put(1,0)
        def row():return self.status()["chapters"][0]
        self.assertEqual(row()["coverage_chars"],share)
        # Separate SQLite connection, bypassing in-process revision callbacks.
        with closing(sqlite3.connect(self.cp.pool.db_path)) as db, db:
            saved=db.execute("SELECT owner,generation,key,reuse_key,asset,count FROM pending_parts WHERE sentence=1").fetchone()
            owner,gen,key,reuse,asset,count=saved
            db.execute("UPDATE pending_parts SET key=? WHERE owner=? AND generation=? AND sentence=1",('bad'+chr(31)+'key\"',owner,gen))
        self.assertEqual(row()["coverage_chars"],0)
        with closing(sqlite3.connect(self.cp.pool.db_path)) as db, db:
            db.execute("UPDATE pending_parts SET key=? WHERE owner=? AND generation=? AND sentence=1",(key,owner,gen))
        self.assertEqual(row()["coverage_chars"],share)
        # A stale/corrupt underlying asset slice must not appear as coverage.
        with closing(sqlite3.connect(self.cp.pool.db_path)) as db, db:db.execute("UPDATE assets SET count=count+1 WHERE id=?",(asset,))
        self.assertEqual(row()["coverage_chars"],0)
        with closing(sqlite3.connect(self.cp.pool.db_path)) as db, db:db.execute("UPDATE assets SET count=? WHERE id=?",(count,asset))
        self.assertEqual(row()["coverage_chars"],share)
        # Same count and same key: provisional versus final is still distinct.
        with closing(sqlite3.connect(self.cp.pool.db_path)) as db, db:
            db.execute("INSERT INTO pending_slow(owner,generation,sentence,part,base_seed,budget,attempts,best_rate,state) VALUES(?,?,?,?,?,?,?,?,?)",(owner,gen,1,0,42,2,0,1.0,'pending'))
        self.assertEqual(row()["checkpoint_soft_parts"],1)
        with closing(sqlite3.connect(self.cp.pool.db_path)) as db, db:db.execute("UPDATE pending_slow SET state='final' WHERE owner=? AND generation=?",(owner,gen))
        self.assertEqual(row()["checkpoint_soft_parts"],0)
        with closing(sqlite3.connect(self.cp.pool.db_path)) as db, db:
            db.execute("UPDATE pending_chunks SET group_hash='wrong' WHERE owner=? AND generation=?",(owner,gen))
        self.assertEqual(row()["coverage_chars"],0)
        with closing(sqlite3.connect(self.cp.pool.db_path)) as db, db:
            db.execute("UPDATE pending_chunks SET group_hash=? WHERE owner=? AND generation=?",(self.lib._hash_sentences(self.lines),owner,gen))
        self.assertEqual(row()["coverage_chars"],share)
        with closing(sqlite3.connect(self.cp.pool.db_path)) as db, db:db.execute("DELETE FROM pending_parts WHERE owner=? AND generation=?",(owner,gen))
        self.assertEqual(row()["checkpoint_parts"],0)

    def test_legacy_header_update_and_concurrent_cache_rebuild(self):
        share,n=self.put(0,0)
        with self.cc._LOCK:self.cc._CACHE.clear()
        with patch.object(self.cc,"_match_chunk",wraps=self.cc._match_chunk) as match:
            with ThreadPoolExecutor(max_workers=3) as workers:
                results=list(workers.map(lambda _:self.status()["chapters"][0]["coverage_chars"],range(3)))
            self.assertEqual(results,[share]*3)
            self.assertEqual(match.call_count,1) # only one cold match
            # Legacy header may be replaced without changing SQLite row counts.
            part=self.cc.partials.part_path(self.scope,0,0);part.parent.mkdir(parents=True,exist_ok=True)
            part.write_text(json.dumps({'params':{}})+'\n',encoding='utf8')
            self.status();self.assertEqual(match.call_count,2)
            self.assertTrue(match.call_args.kwargs['legacy_override'])
            part.write_text(json.dumps({'params':{'embedded_char_v2':True}})+'\n',encoding='utf8')
            self.assertEqual(self.status()["chapters"][0]["coverage_chars"],share)
            self.assertEqual(match.call_count,3)
            self.assertFalse(match.call_args.kwargs['legacy_override'])
            # Empty cache represents a restart, results remain externally exact.
            with self.cc._LOCK:self.cc._CACHE.clear()
            self.assertEqual(self.status()["chapters"][0]["coverage_chars"],share)
            self.assertEqual(match.call_count,4)

    def test_active_inactive_and_mutated_publication_ranges_are_exact(self):
        share,n=self.put(1,0)
        meta=self.lib._read_book("bookcover");published={}
        def count():return self.cc.pending_counts(meta,self.entry,None,self.scope,self.profile,10,published,self.lib._hash_sentences).get(0,{}).get("checkpoint_chars",0)
        with patch.object(self.lib,"generation_busy",return_value=True),patch.object(self.cc,"_match_chunk",wraps=self.cc._match_chunk) as match:
            self.assertEqual(count(),share);self.assertEqual(match.call_count,1)
            # Same Python map object, overlapping publication changed in place.
            published[0]=[(1,2)];self.assertEqual(count(),0);self.assertEqual(match.call_count,1)
            published.clear();self.assertEqual(count(),share);self.assertEqual(match.call_count,1)
        with patch.object(self.lib,"generation_busy",return_value=False):
            self.assertEqual(count(),share)
        with self.cc._LOCK:self.cc._CACHE.clear()
        with patch.object(self.cc,"_MAX_CACHE_BYTES",1):
            self.assertEqual(count(),share)
            self.assertFalse(self.cc._CACHE) # exact response, no unbounded retention

    def test_same_key_new_asset_and_malformed_metadata_tokens(self):
        share,n=self.put(1,0)
        self.assertEqual(self.status()["chapters"][0]["coverage_chars"],share)
        with patch.object(self.cc,"_match_chunk",wraps=self.cc._match_chunk) as match:
            with closing(sqlite3.connect(self.cp.pool.db_path)) as db,db:
                old=db.execute("SELECT asset,key FROM pending_parts WHERE sentence=1").fetchone()
                db.execute("INSERT INTO assets SELECT 'replacement-asset',pack,start,count,raw_hash,decoded_hash,partial_hash FROM assets WHERE id=?",(old[0],))
                db.execute("UPDATE pending_parts SET asset='replacement-asset' WHERE sentence=1")
            self.assertEqual(self.status()["chapters"][0]["coverage_chars"],share)
            self.assertEqual(match.call_count,1)
            with closing(sqlite3.connect(self.cp.pool.db_path)) as db,db:
                db.execute("UPDATE pending_parts SET key=? WHERE sentence=1",(sqlite3.Binary(b'opaque'),))
            self.assertEqual(self.status()["chapters"][0]["coverage_chars"],0)
            self.assertEqual(match.call_count,2)
            with closing(sqlite3.connect(self.cp.pool.db_path)) as db,db:
                db.execute("UPDATE pending_parts SET key=? WHERE sentence=1",(old[1],))
            self.assertEqual(self.status()["chapters"][0]["coverage_chars"],share)
            self.assertEqual(match.call_count,3)
