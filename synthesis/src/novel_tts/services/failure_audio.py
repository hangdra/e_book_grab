"""Best-effort asynchronous diagnostics for *actual* rejected PCM only.

Never part of normal sentence persistence, never blocks GPU for capacity,
never deletes old logs. A physical result is saved once for all alias chains.
"""
from __future__ import annotations

import logging
import os
import queue
import shutil
import sqlite3
import threading
import time
import json
import uuid
from contextlib import closing
from datetime import datetime,timezone
from pathlib import Path

import numpy as np
from ..platform import audio,paths

logger=logging.getLogger(__name__)
MIB=1024**2
_DISK_LOCK=threading.Lock()
_DISK_USAGE={}


def _limit(name,default,minimum,maximum):
    try:return max(minimum,min(maximum,int(os.environ.get(name,default))))
    except (TypeError,ValueError):return default


class FailureAudioCapture:
    def __init__(self,db_path):
        self.path=Path(db_path).resolve();self.root=(paths.data_dir()/"logs"/"tts-failed").resolve()
        self.max_items=_limit("NOVEL_TTS_QC_AUDIO_QUEUE_ITEMS",8,1,32)
        self.max_bytes=_limit("NOVEL_TTS_QC_AUDIO_QUEUE_MIB",32,4,128)*MIB
        self.quota=_limit("NOVEL_TTS_QC_AUDIO_LOG_MIB",512,0,4096)*MIB
        self.queue=queue.Queue();self.lock=threading.Lock();self.closed=threading.Event()
        self.items=self.bytes=0;self.thread=None

    def prepare(self,pcm,rate,text,reason,link_count=1):
        if self.quota<=0:return None,"capture_disabled"
        raw=np.asarray(pcm)
        pcm_size=raw.size*4
        if raw.ndim!=1 or pcm_size<=0 or int(rate)<=0:return None,"no_pcm"
        # Alias occurrence links have bounded metadata cost too. No same-PCM
        # duplicate files and no unbounded fanout retained in the worker queue.
        size=pcm_size+max(1,int(link_count))*192
        # Never wait for a diagnostic slot. Charge the original float32
        # snapshot before copying, with independent count/bytes limits.
        with self.lock:
            if self.closed.is_set() or self.items>=self.max_items or self.bytes+size>self.max_bytes:
                return None,"queue_skipped"
            self.items+=1;self.bytes+=size
        try:
            data=np.array(raw,dtype=np.float32,copy=True,order="C");data.flags.writeable=False
        except (MemoryError,ValueError,TypeError):
            with self.lock:self.items-=1;self.bytes-=size
            return None,"queue_skipped"
        return dict(pcm=data,rate=int(rate),text=str(text),reason=str(reason),bytes=size),"queued"

    def cancel(self,item):
        if item is None:return
        with self.lock:self.items-=1;self.bytes-=item["bytes"]

    def submit(self,item,links):
        if item is None:return
        # Only after the actual failure rows (and their chain IDs) are durable.
        if self.closed.is_set():self.cancel(item);return
        item["links"]=tuple(links)
        try:
            with self.lock:
                if self.thread is None:
                    self.thread=threading.Thread(target=self._worker,name="tts-failed-audio",daemon=True)
                    self.thread.start()
            self.queue.put_nowait(item)
        except (RuntimeError,MemoryError):
            with self.lock:
                if self.thread is not None and not self.thread.is_alive():self.thread=None
            self.cancel(item);logger.warning("could not enqueue failed-audio diagnostic",exc_info=True)

    def _persist(self,item,status,path=None):
        stamp=datetime.now(timezone.utc).isoformat(timespec="seconds")
        records=[(chain,attempt,seed,str(path) if path else None,status,item["rate"],len(item["pcm"]),stamp)
                 for chain,attempt,seed in item["links"]]
        for retry in range(3):
            try:
                with closing(sqlite3.connect(self.path,timeout=.25)) as db,db:
                    db.executemany("""INSERT INTO quality_audio(chain,attempt,seed,path,status,rate,samples,saved_at)
                        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(chain) DO UPDATE SET attempt=excluded.attempt,seed=excluded.seed,
                        path=excluded.path,status=excluded.status,rate=excluded.rate,samples=excluded.samples,saved_at=excluded.saved_at
                        WHERE excluded.attempt>=quality_audio.attempt AND (excluded.path IS NOT NULL OR quality_audio.path IS NULL)""",records)
                return
            except sqlite3.OperationalError:
                if retry==2:raise
                time.sleep(.05*(retry+1))

    def _write(self,item):
        pcm=item["pcm"]
        if not np.isfinite(pcm).all():return self._persist(item,"invalid_pcm")
        # Diagnostic workers from two successive task scopes may overlap at
        # shutdown. Serialize only their disk-budget decisions/writes, never
        # the GPU or QC producer, with a process-wide per-root accounting.
        with _DISK_LOCK:
            return self._write_locked(item)

    def _write_locked(self,item):
        pcm=item["pcm"];root=self.root;root.mkdir(parents=True,exist_ok=True)
        now=time.monotonic();used,checked=_DISK_USAGE.get(root,(0,-float("inf")))
        if now-checked>=60:
            # Metadata only, at most once a minute per root. Never prune logs.
            used=0
            for path in root.iterdir():
                try:
                    if path.is_file() and path.suffix.lower() in {".wav",".json"}:used+=path.stat().st_size
                except OSError:continue
            checked=now;_DISK_USAGE[root]=(used,checked)
            if len(_DISK_USAGE)>32:
                for old_root in sorted(_DISK_USAGE,key=lambda r:_DISK_USAGE[r][1])[:-32]:_DISK_USAGE.pop(old_root,None)
        estimate=2*len(pcm)+4096
        if used+estimate>self.quota:return self._persist(item,"disk_quota")
        if shutil.disk_usage(root).free<max(256*MIB,2*estimate):return self._persist(item,"disk_low")
        # Same local diagnostic WAV geometry as record_failed_audio, using an
        # explicit root captured by this task (safe even after worker outlives
        # its caller). Atomic visibility before linking the completed file.
        stem="qc-"+datetime.now().strftime("%Y%m%d-%H%M%S-%f")+"-"+uuid.uuid4().hex[:8]
        path=root/(stem+".wav");tmp=root/(stem+".wav.tmp")
        blob=audio.to_wav_bytes(pcm,item["rate"])
        if len(blob)<44 or used+len(blob)+4096>self.quota:return self._persist(item,"disk_quota")
        try:
            with tmp.open("xb") as f:f.write(blob)
            os.replace(tmp,path)
        finally:
            tmp.unlink(missing_ok=True) # only our own unique uncommitted temporary file
        used+=len(blob);_DISK_USAGE[root]=(used,checked)
        try:
            diagnostic=dict(created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),text=item["text"],
                reason=item["reason"],sample_rate=item["rate"],audio_path=str(path),
                metadata={"source":"actual_hard_qc_failure","attempts":[a for _,a,_ in item["links"]]})
            payload=json.dumps(diagnostic,ensure_ascii=False).encode("utf8")
            if used+len(payload)<=self.quota:
                (root/(stem+".json")).write_bytes(payload);used+=len(payload);_DISK_USAGE[root]=(used,checked)
        except OSError:logger.warning("optional failed audio metadata sidecar unavailable",exc_info=True)
        self._persist(item,"saved",path)

    def _worker(self):
        idle_since=time.monotonic()
        while True:
            if self.closed.is_set() and self.queue.empty():return
            try:item=self.queue.get(timeout=.1)
            except queue.Empty:
                if time.monotonic()-idle_since>=2.:
                    with self.lock:
                        if self.items==0:
                            self.thread=None;return
                continue
            try:self._write(item)
            except Exception:
                logger.warning("actual failed-audio capture unavailable",exc_info=True)
                try:self._persist(item,"write_failed")
                except Exception:logger.warning("failed-audio diagnostic index unavailable",exc_info=True)
            finally:
                self.cancel(item);self.queue.task_done();idle_since=time.monotonic()

    def close(self,timeout=1.):
        self.closed.set()
        # Diagnostic persistence is not task correctness. Never wait without
        # a bound; a live daemon may finish already-admitted files afterwards.
        thread=self.thread
        if thread is not None:thread.join(timeout=max(0.,min(2.,float(timeout))))
