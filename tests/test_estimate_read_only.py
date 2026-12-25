"""GET estimates never start GPU inference, including legacy probe=1 clients."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


class ReadOnlyEstimateTests(unittest.TestCase):
    def test_get_is_read_only_even_if_legacy_requests_probe(self):
        path = str(Path(__file__).resolve().parents[1] / "synthesis" / "src")
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, NOVEL_TTS_DATA_DIR=tmp), patch.object(sys, "path", [path, *sys.path]):
            from fastapi import FastAPI
            from fastapi.testclient import TestClient
            from novel_tts.api import reader
            app = FastAPI()
            app.include_router(reader.router)
            with patch.object(reader.library, "estimate_book", return_value={"calibration": {"calibrating": False}}) as estimate, TestClient(app) as client:
                for suffix in ("", "?probe=0", "?probe=1", "?probe=true"):
                    response = client.get("/api/v1/reader/books/bk_example/estimate" + suffix)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertFalse(estimate.call_args.kwargs["probe"])
                    self.assertFalse(response.json()["calibration"]["calibrating"])

    def test_real_estimate_uses_text_when_no_calibration_exists(self):
        path = str(Path(__file__).resolve().parents[1] / "synthesis" / "src")
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, NOVEL_TTS_DATA_DIR=tmp, NOVEL_TTS_CACHE_DIR=tmp+"/cache", NOVEL_TTS_ENGINE="mock"), patch.object(sys, "path", [path, *sys.path]):
            from fastapi import FastAPI
            from fastapi.testclient import TestClient
            from contextlib import ExitStack
            from novel_tts.api import reader
            from novel_tts.assets.model import VoiceAsset
            from novel_tts.services import library, estimate, synth
            voice=VoiceAsset("v_fixture", "fixture", "preset", engine_hint="mock")
            with ExitStack() as stack:
                for module, key, value in ((library,"_INDEX",None),(library,"_BOOK_CACHE",{}),(estimate,"_CACHE",None)):
                    stack.enter_context(patch.object(module,key,value))
                stack.enter_context(patch.object(library.voice_service,"list_voices",return_value=[voice]))
                forbidden=AssertionError("GET estimate must not synthesize")
                stack.enter_context(patch.object(estimate,"start_probe_async",side_effect=forbidden))
                stack.enter_context(patch.object(estimate,"probe_voice",side_effect=forbidden))
                stack.enter_context(patch.object(synth,"synthesize",side_effect=forbidden))
                library.register("bk_estimate_fixture","test",[dict(index=0,title="chapter",sentences=["A test sentence.","Another test sentence."])],total=1)
                app=FastAPI();app.include_router(reader.router)
                client=stack.enter_context(TestClient(app))
                response=client.get("/api/v1/reader/books/bk_estimate_fixture/estimate?probe=1")
                self.assertEqual(response.status_code,200,response.text)
                value=response.json()
                self.assertFalse(value["calibration"]["calibrating"])
                self.assertGreater(value["book"]["pending"]["estimated_ms"],0)
