"""Optional model service. This module never imports the model or its dependencies."""
import os
from pathlib import Path
import socket
import subprocess
import sys
from threading import RLock

from .server import ApiError

ROOT = Path(__file__).resolve().parents[1]/"synthesis"


class LocalSpeech:
    def __init__(self, db):
        self.db = db
        self.process = None
        self.lock = RLock()
        self.blocked = db.get_app_setting("local_speech_blocked") == "1"
        self.port = int(os.getenv("EBOOK_TTS_LOCAL_PORT", "8787"))
        self.host = os.getenv("EBOOK_TTS_LOCAL_HOST") or "127.0.0.1"
        self.directory = Path(os.getenv("EBOOK_TTS_DATA_DIR") or db.path.parent/"synthesis").expanduser().resolve()
        self.message = ""

    def _address(self):
        return "127.0.0.1" if self.host == "0.0.0.0" else self.host

    def state(self):
        with self.lock:
            alive = self.process is not None and self.process.poll() is None
            if self.process and not alive and self.process.returncode:
                self.message = "启动失败，请检查合成环境与 synthesis/worker.log"
            return {"running":alive, "blocked":self.blocked, "message":self.message,
                    "url":f"http://{self._address()}:{self.port}"}

    def control(self, action):
        with self.lock:
            if action in ("block","allow"):
                self.blocked = action == "block"
                self.db.set_app_setting("local_speech_blocked","1" if self.blocked else "0")
                if self.blocked:
                    self.stop()
            elif action == "stop":
                self.stop()
            elif action == "start":
                if self.blocked:
                    raise ApiError(409,"已强制关闭，请先解除禁用")
                if self.state()["running"]:
                    return self.state()
                with socket.socket() as sock:
                    if sock.connect_ex((self._address(),self.port)) == 0:
                        raise ApiError(409,"端口被其他服务占用，未启动或干预该服务")
                venv = "Scripts/python.exe" if os.name=="nt" else "bin/python"
                python = os.getenv("EBOOK_TTS_PYTHON") or next((str(p) for p in
                    [ROOT/".venv"/venv,ROOT.parents[2]/"novel-tts-mac"/".venv"/venv]
                    if p.is_file()),sys.executable)
                if os.name == "nt":
                    project_python = ROOT.parent / ".venv" / venv
                    if project_python.is_file():
                        python = str(project_python)
                self.directory.mkdir(parents=True, exist_ok=True)
                env = dict(os.environ, PYTHONPATH=str(ROOT/"src"), NOVEL_TTS_HOME=str(ROOT),
                           NOVEL_TTS_DATA_DIR=str(self.directory),PYTHONDONTWRITEBYTECODE="1")
                for key in ("CACHE_DIR","TMP","BACKUPS","EXPORTS"):
                    env["NOVEL_TTS_"+key] = str(self.directory/key.lower())
                with (self.directory/"worker.log").open("ab") as log:
                    try:
                        self.process = subprocess.Popen([python,"-m","novel_tts","serve",
                            "--host",self.host,"--port",str(self.port),"--no-open",
                            "--no-supervisor","--no-firewall"],env=env,cwd=ROOT,
                            stdin=subprocess.DEVNULL,stdout=log,stderr=log)
                    except OSError as exc:
                        raise ApiError(500,"无法启动合成环境，请检查 EBOOK_TTS_PYTHON") from exc
                self.message = ""
            else:
                raise ApiError(400,"未知操作")
            return self.state()

    def stop(self):
        with self.lock:
            p = self.process
            if p and p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
            self.process = None
            self.message = ""
