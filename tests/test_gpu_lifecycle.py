from __future__ import annotations
import os
import threading
import time
import unittest
from unittest.mock import patch

from novel_tts.engines import lifecycle as lc

class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.env=patch.dict(os.environ,{"NOVEL_TTS_AUTO_UNLOAD":"1","NOVEL_TTS_IDLE_SECONDS":".05"})
        self.env.start()
        self.released=[]
        self.addCleanup(self.env.stop)
        self.addCleanup(self.wait_release)
    def wait_release(self):
        deadline=time.monotonic()+3
        while lc.info()["resident_backends"] and time.monotonic()<deadline:
            time.sleep(.02)
        self.assertFalse(lc.info()["resident_backends"])
    def test_nested_task_and_overlapping_thread(self):
        running=threading.Event(); finish=threading.Event()
        def other():
            with lc.task():
                running.set()
                finish.wait(2)
        with lc.task():
            lc.resident("fake",lambda:self.released.append("done"))
            with lc.task():
                t=threading.Thread(target=other)
                t.start()
                self.assertTrue(running.wait(1))
            time.sleep(.12)
            self.assertEqual(self.released,[])
        time.sleep(.12)
        self.assertEqual(self.released,[])
        finish.set();t.join(1)
        self.wait_release()
        self.assertEqual(self.released,["done"])
    def test_cancel_timer_and_exception(self):
        with lc.task():
            lc.resident("fake",lambda:self.released.append("release"))
        with self.assertRaises(ValueError):
            with lc.task():
                time.sleep(.13)
                self.assertEqual(self.released,[])
                raise ValueError("generation failed")
        self.wait_release()
        self.assertEqual(self.released,["release"])
    def test_no_residency_for_cache_and_inspection(self):
        before=lc.info()["releases"]
        for _ in range(4):
            with lc.task():
                pass
        time.sleep(.12)
        self.assertEqual(lc.info()["releases"],before)
        with lc.task():
            lc.resident("fake",lambda:self.released.append("release"))
        query=lc.inspect(lambda:lc.info())
        end=time.monotonic()+.2
        while time.monotonic()<end:
            query()
            time.sleep(.01)
        self.assertEqual(self.released,["release"])

if __name__=="__main__":
    unittest.main()
