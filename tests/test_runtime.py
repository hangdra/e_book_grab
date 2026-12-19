from __future__ import annotations

import json
import os
import socket
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import app as app_module


class RuntimeFilesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.runtime_dir = Path(self.tempdir.name) / "run"
        self.pid_file = self.runtime_dir / "server.pid"
        self.state_file = self.runtime_dir / "server.json"
        self.patchers = [
            patch.object(app_module, "_RUNTIME_DIR", self.runtime_dir),
            patch.object(app_module, "_PID_FILE", self.pid_file),
            patch.object(app_module, "_STATE_FILE", self.state_file),
        ]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_write_and_cleanup_current_process_files(self) -> None:
        app_module._write_runtime_files("127.0.0.1", 8111, "http://127.0.0.1:8111/")
        self.assertEqual(self.pid_file.read_text(encoding="utf-8").strip(), str(os.getpid()))
        state = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(state["pid"], os.getpid())
        self.assertEqual(state["host"], "127.0.0.1")
        self.assertEqual(state["port"], 8111)
        self.assertEqual(state["url"], "http://127.0.0.1:8111/")

        app_module._cleanup_runtime_files()
        self.assertFalse(self.pid_file.exists())
        self.assertFalse(self.state_file.exists())

    def test_cleanup_leaves_other_process_files_alone(self) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        other_pid = str(os.getpid() + 100000)
        self.pid_file.write_text(other_pid + "\n", encoding="utf-8")
        self.state_file.write_text(
            json.dumps({"pid": int(other_pid), "port": 8111}), encoding="utf-8"
        )

        app_module._cleanup_runtime_files()

        self.assertTrue(self.pid_file.exists())
        self.assertTrue(self.state_file.exists())

    def test_port_in_use_detects_listening_socket(self) -> None:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = int(listener.getsockname()[1])
        try:
            self.assertTrue(
                app_module._port_in_use("127.0.0.1", port, timeout=0.5)
            )
        finally:
            listener.close()

    def test_main_refuses_to_start_when_port_is_in_use(self) -> None:
        with (
            patch.object(app_module, "_port_in_use", return_value=True),
            patch.object(app_module, "LibraryService") as service_class,
        ):
            exit_code = app_module.main(["--port", "8111"])
        self.assertEqual(exit_code, 1)
        service_class.assert_not_called()


if __name__ == "__main__":
    unittest.main()
