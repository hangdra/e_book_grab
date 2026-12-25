import json
import os
import tempfile
from importlib.util import find_spec
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

@unittest.skipUnless(find_spec("numpy"), "requires numpy")
class SharedPoolLibraryTests(unittest.TestCase):
    def test_existing_distinct_legacy_occurrences_fill_slots(self):
        import numpy as np
        from novel_tts.services import library
        from novel_tts.platform import audio
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "NOVEL_TTS_DATA_DIR":tmp, "NOVEL_TTS_CACHE_DIR":tmp+"/cache",
                "NOVEL_TTS_TMP":tmp, "NOVEL_TTS_SENTENCE_VARIANTS":"4"}):
            folder=Path(tmp)/"book"/"voices"/"test"/"chapters"
            folder.mkdir(parents=True)
            wave=folder/"000000-000.wav"
            levels=[.1,.2,.3,.4]
            audio.save_wav(wave,np.repeat(np.asarray(levels,dtype=np.float32),240),24000)
            key="a"*64
            (folder/"000000-000.json").write_text(json.dumps({
                "sample_rate":24000,"bytes":wave.stat().st_size,"ext":"wav",
                "reusable_parts":[{"key":key,"start":i*240,"count":240} for i in range(4)]
            }),encoding="utf-8")
            context={"book_id":"new","variant":"test"}
            with patch.object(library,"_load_index",return_value={"books":{"old":{}}}), \
                 patch.object(library,"locate",return_value=Path(tmp)/"book"):
                lookup=library._previous_audio([(context,0,0,0,[],{})])
                hits=lookup([(0,0,key)],24000)
                variants=lookup.legacy_variants([(i,0,key,i) for i in (1,2,3)],24000)
                self.assertEqual(set(variants),{1,2,3})
                self.assertEqual(sorted(round(float(x.mean()),1) for x in [hits[0],*variants.values()]), levels)

    def test_cross_book_pool_play_export_and_delete(self):
        self.run_profile("wav")

    def test_opus_pool_final_manifest_and_export(self):
        self.run_profile("opus")

    def run_profile(self, profile):
        import numpy as np
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "NOVEL_TTS_DATA_DIR":tmp, "NOVEL_TTS_CACHE_DIR":tmp+"/cache",
                "NOVEL_TTS_TMP":tmp+"/tmp", "NOVEL_TTS_SHARED_POOL":"1",
                "NOVEL_TTS_SENTENCE_VARIANTS":"1", "NOVEL_TTS_POOL_GC_ON_DELETE":"0"}):
            from novel_tts.services import library, synth, pool_corpus
            from novel_tts.platform import audio
            Path(tmp,"tmp").mkdir()
            voice=synth.VoiceAsset("test","test","preset")
            var=library.variant_id_for("test",1)
            # Reset only the in-process test cache; never an on-disk live library.
            index={"version":1,"books":{}}
            def generate(jobs, **kwargs):
                return [np.full(480,{"Hello.":.1,"One.":.2,"Two.":.3}[text],np.float32)
                        for text,_ in jobs]
            engine=SimpleNamespace(name="mock",synthesize_batch=generate)
            with patch.object(library,"_load_index",return_value=index), \
                 patch.object(library,"_save_index"), \
                 patch.object(synth,"_engine_for",return_value=engine), \
                 patch.object(synth.quality,"check_audio",return_value=synth.quality.QualityReport()), \
                 patch.object(synth,"_slow_rate",return_value=None):
                for book,extra in (("test-book-a","One."),("test-book-b","Two.")):
                    sentences=["Hello.",extra]
                    library.register(book,book,[{"index":0,"title":"test","sentences":sentences}],total=1)
                    entry=library._variant_meta("test","test",1,"mock",2)
                    library._save_voices(book,dict(version=2,default=var,voices={var:entry}))
                    meta=library._read_book(book)
                    part_dir=library._variant_dir(book,var)/"partial"
                    ctx={"variant":var,"book_id":book,"partial_dir":part_dir}
                    previous=library._previous_audio([(ctx,0,0,0,sentences,{})])
                    out=[]
                    synth.synthesize_groups_streaming([sentences],voice,auto_markup=False,
                        partial_dir=part_dir,group_keys=[(0,0)],previous_parts=previous,
                        on_group=lambda i,r:out.append(r))
                    self.assertEqual(len(out),1)
                    result=out[0]
                    manifest=library._save_chunk(book,var,meta,0,0,0,sentences,result,voice,1.,2,
                                                 {"format":profile,"bitrate":24000 if profile=="opus" else 0})
                    self.assertEqual(manifest["storage_kind"],pool_corpus.KIND)
                    self.assertFalse(library.chunk_audio_path(book,var,0,0,profile).exists())
                    f,fmt=library.chunk_audio_file(book,0,0,var)
                    self.assertEqual(fmt,"wav")
                    pcm,rate=audio.load_wav(f)
                    self.assertEqual(len(pcm),len(result.audio))
                    self.assertEqual(rate,result.sample_rate)
                    self.assertTrue(library.chapter_detail(book,0,var)["ready"])
                    public=library.chapter_manifest(book,0,0,var)
                    self.assertNotIn("pool",public)
                    self.assertEqual(public["bytes"],f.stat().st_size)
                stats=pool_corpus.stats()
                self.assertEqual(stats["assets"],3)
                self.assertEqual(stats["references"],4)
                self.assertEqual(stats["saved_reference_bytes"]>0,True)
                zip_path,_=library.export_zip("test-book-b",var,fmt=profile)
                with ZipFile(zip_path) as z:
                    names=z.namelist()
                    sub=next(n for n in names if n.endswith("chapters/000000-000.json"))
                    exported=json.loads(z.read(sub))
                    self.assertNotIn("pool",exported)
                    self.assertEqual(exported["bytes"],len(z.read(sub.replace(".json","."+audio.FORMAT_EXT[profile]))))
                library.delete_corpus("test-book-a",[var])
                self.assertEqual(pool_corpus.stats()["references"],2)
                pool=pool_corpus.get_pool()
                self.assertEqual(pool.gc()["assets"],1)
                pool.gc(dry_run=False)
                self.assertEqual(pool.stats()["assets"],2)
                self.assertTrue(library.chunk_audio_file("test-book-b",0,0,var)[0].is_file())
