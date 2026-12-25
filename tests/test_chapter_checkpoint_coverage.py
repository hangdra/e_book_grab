"""Local chapter coverage counts only matching durable occurrence checkpoints."""
import os
import sys
import tempfile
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
        with patch.object(self.cp.pool,"checkpoint_coverage_snapshot",wraps=self.cp.pool.checkpoint_coverage_snapshot) as query:
            self.assertEqual(self.status()["chapters"][0]["coverage_chars"],share)
            self.assertEqual(query.call_count,0) # unchanged scope revision
            for i in range(1,n):self.put(0,i)
            self.put(1,0);self.put(2,0)
            # Wrong key, correct generation/valid durable BLOB: cannot count.
            self.put(3,0,wrong_key=True)
            row=self.status()["chapters"][0]
            self.assertEqual(row["coverage_chars"],sum(len(x) for x in self.lines[:3]))
            self.assertEqual(row["coverage_sentences"],3)
            self.assertEqual(row["checkpoint_parts"],n+2)
            self.assertEqual(query.call_count,1)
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
