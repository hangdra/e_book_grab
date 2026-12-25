"""Optional Chromium CDP on macOS (Node has a built-in WebSocket client)."""
import subprocess
import shutil
import os
from pathlib import Path
from contextlib import contextmanager
from queue import Queue, Empty
from threading import Thread

MAC_CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
NODE=shutil.which("node")
NODE_CDP=r"""
const ws=new WebSocket(process.argv[1]);
const readline=require('node:readline');
ws.onopen=()=>{process.stdout.write("READY\n");readline.createInterface({input:process.stdin}).on("line",line=>ws.send(line));};
ws.onmessage=e=>process.stdout.write(e.data+"\n");
ws.onerror=e=>{console.error(e.message);process.exit(1)};
ws.onclose=()=>process.exit();
"""
class PipeWebSocket:
    def __init__(self,url):
        self.proc=subprocess.Popen([NODE,"-e",NODE_CDP,url],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,bufsize=1)
        self.messages=Queue()
        def pump():
            for line in self.proc.stdout:self.messages.put(line.strip())
            self.messages.put(None)
        Thread(target=pump,daemon=True).start()
    def send(self,data):
        self.proc.stdin.write(data+"\n");self.proc.stdin.flush()
    def recv(self,timeout=12):
        try:value=self.messages.get(timeout=timeout)
        except Empty:raise TimeoutError("CDP response timeout")
        if value is None:raise RuntimeError("CDP socket closed")
        return value

def chromium():
    from tests.test_batch_progress_layout import BROWSER
    return BROWSER or (MAC_CHROME if Path(MAC_CHROME).is_file() else None)

@contextmanager
def connect(url,proxy=None):
    try:from websockets.sync.client import connect as native
    except ImportError:native=None
    if native is not None:
        with native(url,proxy=proxy) as sock:yield sock
    elif NODE:
        sock=PipeWebSocket(url)
        try:
            if sock.recv(timeout=10)!="READY":raise RuntimeError("CDP connection not ready")
            yield sock
        finally:
            sock.proc.terminate();sock.proc.wait(timeout=10)
            sock.proc.stdin.close();sock.proc.stdout.close()
    else:raise RuntimeError("Requires websockets or Node 22+")
