"""Optional model service. This module never imports the model or its dependencies."""
import os
import secrets
from pathlib import Path
import socket
import subprocess
import sys
from threading import RLock

from .server import ApiError
from synthesis.src.novel_tts.platform.net import direct_child_env

ROOT = Path(__file__).resolve().parents[1]/"synthesis"


class LocalSpeech:
    def __init__(self, db):
        self.db = db
        self.process = None
        self.lock = RLock()
        self.blocked = db.get_app_setting("local_speech_blocked") == "1"
        self.public_host = self._normalize_public_host(os.getenv("EBOOK_TTS_LOCAL_HOST") or "127.0.0.1")
        self.public_port = int(os.getenv("EBOOK_TTS_LOCAL_PORT", "8111"))
        self.worker_host = "127.0.0.1"
        self.worker_port = None
        self.revision_token = secrets.token_urlsafe(32)
        self.directory = Path(os.getenv("EBOOK_TTS_DATA_DIR") or db.path.parent/"synthesis").expanduser().resolve()
        self.message = ""

    @staticmethod
    def _normalize_public_host(host):
        host = str(host or "").strip()
        return "127.0.0.1" if host in ("", "0.0.0.0", "::", "[::]") else host

    def set_public_address(self, host, port):
        """合成接口与书屋共用同一个对外端口，这里记录实际监听的地址。"""
        self.public_host = self._normalize_public_host(host)
        self.public_port = int(port)

    def _url_host(self):
        host = self.public_host
        if ":" in host and not host.startswith("["):
            return f"[{host}]"
        return host

    def state(self):
        with self.lock:
            alive = self.process is not None and self.process.poll() is None
            if self.process and not alive and self.process.returncode:
                self.message = "启动失败，请检查合成环境与 synthesis/worker.log"
            return {"running":alive, "blocked":self.blocked, "message":self.message,
                    "url":f"http://{self._url_host()}:{self.public_port}"}

    def proxy_target(self):
        """返回内部合成服务的回环地址；未运行时返回 None。"""
        with self.lock:
            if self.process is not None and self.process.poll() is None and self.worker_port:
                return (self.worker_host, self.worker_port)
            return None

    def _pick_worker_port(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((self.worker_host, 0))
            return int(sock.getsockname()[1])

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
                venv = "Scripts/python.exe" if os.name=="nt" else "bin/python"
                python = os.getenv("EBOOK_TTS_PYTHON") or next((str(p) for p in
                    [ROOT/".venv"/venv,ROOT.parents[2]/"novel-tts-mac"/".venv"/venv]
                    if p.is_file()),sys.executable)
                if os.name == "nt":
                    project_python = ROOT.parent / ".venv" / venv
                    if project_python.is_file():
                        python = str(project_python)
                self.directory.mkdir(parents=True, exist_ok=True)
                worker_port = self._pick_worker_port()
                env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(ROOT/"src"),str(ROOT.parent))), NOVEL_TTS_HOME=str(ROOT),
                           EBOOK_LOCAL_REVISION_TOKEN=self.revision_token,EBOOK_LOCAL_REVISION_PORT=str(self.public_port),
                           EBOOK_DATA_DIR=str(self.db.path.parent.resolve()),
                           NOVEL_TTS_DATA_DIR=str(self.directory),PYTHONDONTWRITEBYTECODE="1",
                           NOVEL_TTS_HOST=self.worker_host, NOVEL_TTS_PORT=str(self.public_port))
                for key in ("CACHE_DIR","TMP","BACKUPS","EXPORTS"):
                    env["NOVEL_TTS_"+key] = str(self.directory/key.lower())
                env = direct_child_env(env)
                with (self.directory/"worker.log").open("ab") as log:
                    try:
                        self.process = subprocess.Popen([python,"-m","novel_tts","serve",
                            "--host",self.worker_host,"--port",str(worker_port),"--no-open",
                            "--no-supervisor","--no-firewall"],env=env,cwd=ROOT,
                            stdin=subprocess.DEVNULL,stdout=log,stderr=log)
                    except OSError as exc:
                        raise ApiError(500,"无法启动合成环境，请检查 EBOOK_TTS_PYTHON") from exc
                self.worker_port = worker_port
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
            self.worker_port = None
            self.message = ""
