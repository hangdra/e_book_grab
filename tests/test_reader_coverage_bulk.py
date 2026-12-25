"""Read-only virtual coverage bulk validation; no production data or audio decode."""
import json, tempfile, unittest, hashlib, os
from unittest.mock import patch
from pathlib import Path
from importlib.util import find_spec
from reader_app import server

@unittest.skipUnless(find_spec("numpy") and find_spec("soundfile"),"optional pool dependencies")
class ReaderCoverageBulkTests(unittest.TestCase):
    def test_bulk_metadata_cache_and_ref_file_invalidation(self):
        import numpy as np
        from synthesis.src.novel_tts.services.asset_pool import AssetPool
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"pool";pool=AssetPool(root)
            folder=Path(tmp)/"audio";folder.mkdir()
            recipe=pool.prepare(np.full(480,.1,np.float32),24000,[dict(start=0,count=480,key="fixture")],fmt="wav")
            paths=[];owners=[]
            for i in range(130):
                path=folder/f"c0000-{i:03}.json";paths.append(path)
                owner=hashlib.sha256(os.path.normcase(str(path.resolve())).encode()).hexdigest();owners.append(owner)
                pool.publish(owner,"g",recipe)
                path.write_text(json.dumps(dict(storage_kind="pool_manifest_v1",pool=recipe,pool_owner=owner,pool_generation="g")))
            # A traditional chunk must remain present without consulting SQL.
            (folder/"c0000-130.wav").write_bytes(b"fixture")
            (folder/"c0000-130.json").write_text("{}")
            with (patch.object(server,"_pool_backend",return_value=(pool,None,root)),
                  patch.object(pool,"validate_manifests",wraps=pool.validate_manifests) as bulk,
                  patch.object(pool,"validate",side_effect=AssertionError("scalar validation of modern block")),
                  patch.object(pool,"_decode",side_effect=AssertionError("coverage decoded audio"))):
                first=server.Library._corpus_audio_files(folder)
                self.assertEqual(sum(path.stem+".wav" in first for path in paths),130)
                self.assertIn("c0000-130.wav",first)
                self.assertEqual([len(args.args[0]) for args in bulk.call_args_list],[128,2])
                second=server.Library._corpus_audio_files(folder)
                self.assertEqual(first,second);self.assertEqual(bulk.call_count,2)
                pool.release(owners[0])
                third=server.Library._corpus_audio_files(folder)
                self.assertNotIn(paths[0].stem+".wav",third)
                self.assertIn(paths[1].stem+".wav",third)
                # Atomic replacement of a recipe invalidates the path snapshot,
                # while every other shared reference remains playable.
                data=json.loads(paths[1].read_text())
                data["pool"]["parts"][0]["count"]=999
                paths[1].write_text(json.dumps(data))
                fourth=server.Library._corpus_audio_files(folder)
                self.assertNotIn(paths[1].stem+".wav",fourth)
                self.assertIn(paths[2].stem+".wav",fourth)
                self.assertGreaterEqual(bulk.call_count,6)
