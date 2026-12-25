"""Bounded CPU encoder queue for durable sentence checkpoints."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from functools import wraps
from contextvars import copy_context
from contextlib import nullcontext
import os
import time
import threading
from ..engines import performance


def _int_env(key, default, lo, hi):
    try:
        return max(lo,min(hi,int(os.environ.get(key,str(default)))))
    except ValueError:
        return default


def _available_ram():
    # No GPU call or system process; unavailable psutil is conservative.
    try:
        import psutil
        return int(psutil.virtual_memory().available)
    except (ImportError,OSError,AttributeError,RuntimeError):
        return None


class PendingEncoder:
    def __init__(self,bulk=False):
        self.workers=_int_env("NOVEL_TTS_CHECKPOINT_WORKERS",2,1,4)
        self.batch_size=_int_env("NOVEL_TTS_CHECKPOINT_BATCH_SIZE",8,1,8)
        self.bulk=bool(bulk and self.batch_size>1)
        self.available_ram=_available_ram() if self.bulk else None
        ram_mib=self.available_ram//1024**2 if self.available_ram is not None else 0
        default_items,default_mib=((256,128) if ram_mib>=8192 else
                                  (128,64) if ram_mib>=4096 else (64,32))
        self.max_items=_int_env("NOVEL_TTS_CHECKPOINT_QUEUE_ITEMS",default_items,4,256)
        self.max_bytes=_int_env("NOVEL_TTS_CHECKPOINT_QUEUE_MIB",default_mib,4,128)*1024**2
        self.admission_bytes=self.max_bytes
        self._ram_checked=time.monotonic()-3
        self._ram_recovery=0
        self._stage_lock=threading.RLock()
        self._stage_timer=None
        self._stage_epoch=0
        self.batch_max_ms=_int_env("NOVEL_TTS_CHECKPOINT_BATCH_WAIT_MS",80,10,500)
        self.executor=ThreadPoolExecutor(max_workers=self.workers,thread_name_prefix="sentence-checkpoint")
        self.pending=deque()
        self.staged=[]
        self.staged_runner=None
        self.pending_tasks=0
        self.pending_bytes=0
        self.pending_parts=0
        self.wait_ms=0.
        self._report_state()

    def _effective_bytes(self):
        return min(self.max_bytes,self.admission_bytes)

    def _refresh_ram(self,force=False):
        if not self.bulk:
            return
        now=time.monotonic()
        if not force and now-self._ram_checked<2:
            return
        self._ram_checked=now
        available=_available_ram()
        self.available_ram=available
        mib=available//1024**2 if available is not None else 0
        target=min(self.max_bytes,(128 if mib>=8192 else 64 if mib>=4096 else
                                   32 if mib>=2048 else 8 if available is not None else 32)*1024**2)
        if target<self.admission_bytes:
            # Downsize immediately; in-flight buffers remain owned and drain.
            self.admission_bytes=target
            self._ram_recovery=0
        elif target>self.admission_bytes:
            # Require three consecutive 2s observations above the recovery
            # boundary plus 512 MiB hysteresis before expanding again.
            threshold={64:4096,128:8192,32:2048}.get(target//1024**2,2048)
            self._ram_recovery=self._ram_recovery+1 if mib>=threshold+512 else 0
            if self._ram_recovery>=3:
                self.admission_bytes=target
                self._ram_recovery=0
        else:
            self._ram_recovery=0

    def _report_state(self,wait_ms=0.,error=None,wait_kind="capacity"):
        performance.checkpoint_queue_state(tasks=self.pending_tasks,parts=self.pending_parts,
            pcm_bytes=self.pending_bytes,task_limit=self.max_items,part_limit=self.max_items,
            pcm_byte_limit=self._effective_bytes(),workers=self.workers,wait_ms=wait_ms,
            oversized=self.pending_tasks==1 and self.pending_bytes>self._effective_bytes(),error=error,
            batch_leader_limit=self.batch_size if self.bulk else 1,
            staged_leaders=len(self.staged),ram_available_mib=(None if self.available_ram is None else self.available_ram//1024**2),
            configured_pcm_byte_limit=self.max_bytes,wait_kind=wait_kind)

    def _pop(self,consume,wait_kind="drain"):
        # Keep even completed-but-unconsumed futures in the accounting.
        future,size,parts,units=self.pending[0]
        blocking=not future.done()
        started=time.perf_counter()
        error=None
        try:
            with (performance.pipeline_phase("producer","checkpoint_wait" if wait_kind=="capacity" else "checkpoint_drain")
                  if blocking else nullcontext()):
                value=future.result()
        except BaseException as exc:
            error=str(exc)
            raise
        finally:
            elapsed=(time.perf_counter()-started)*1000 if blocking else 0.
            with self._stage_lock:
                self.wait_ms+=elapsed
                self.pending.popleft()
                self.pending_tasks-=units
                self.pending_bytes-=size
                self.pending_parts-=parts
                self._report_state(wait_ms=elapsed,error=error,wait_kind=wait_kind)
        consume(value)
        performance.checkpoint_event(consumed=parts)

    def _timer_flush(self,epoch):
        with self._stage_lock:
            if self._stage_epoch==epoch:
                self._flush_staged()

    def _start_timer(self):
        self._stage_epoch+=1
        epoch=self._stage_epoch
        ctx=copy_context()
        self._stage_timer=threading.Timer(self.batch_max_ms/1000,ctx.run,
                                          args=(self._timer_flush,epoch))
        self._stage_timer.daemon=True
        self._stage_timer.start()

    def _flush_staged(self):
        with self._stage_lock:
            if not self.staged:
                return
            self._stage_epoch+=1
            if self._stage_timer is not None:
                self._stage_timer.cancel()
                self._stage_timer=None
            runner=self.staged_runner
            entries=self.staged
            # Submission is one future; all individual logical reservations
            # remain counted until consumed.
            size=sum(x[1] for x in entries)
            parts=sum(x[2] for x in entries)
            future=self.executor.submit(copy_context().run,runner,[x[0] for x in entries])
            self.pending.append((future,size,parts,len(entries)))
            self.staged=[]
            self.staged_runner=None
            self._report_state()

    def drain(self,consume,all=False,*,flush_staged=True):
        if flush_staged:
            self._flush_staged()
        while self.pending and (all or self.pending[0][0].done()):
            self._pop(consume)

    def wait_capacity(self,size,parts,consume):
        if parts>self.max_items:
            raise ValueError("checkpoint alias group must be partitioned to queue part limit")
        self._refresh_ram()
        # At critically low free RAM, drain existing ownership before admitting
        # even one extra copy. An oversized single is permitted only in isolation
        # and only if the free-RAM guard says its transient codec copies are safe.
        emergency=max(512*1024**2,4*size)
        if self.bulk and self.available_ram is not None and self.available_ram<emergency:
            self.drain(consume,all=True)
            self._refresh_ram(force=True)
            if self.available_ram is not None and self.available_ram<emergency:
                raise MemoryError("checkpoint CPU RAM safeguard: insufficient available memory")
        while self.pending_tasks and (self.pending_tasks>=self.max_items
                  or self.pending_parts+parts>self.max_items
                  or self.pending_bytes+size>self._effective_bytes()):
            if not self.pending:
                self._flush_staged()
            self._pop(consume,wait_kind="capacity")
            self._refresh_ram()
        if self.bulk and self.available_ram is not None and self.available_ram<emergency:
            self.drain(consume,all=True)
            self._refresh_ram(force=True)
            if self.available_ram is not None and self.available_ram<emergency:
                raise MemoryError("checkpoint CPU RAM safeguard: insufficient available memory")
        # Allow a single legitimate PCM larger than a reduced low-RAM bound
        # only if it is alone and passes the absolute free-RAM safeguard above.

    def _admit(self,size,parts,qc_generated,history,aliases):
        performance.checkpoint_event(produced=parts,qc_generated=qc_generated,
                                     history=history,aliases=aliases,pcm_bytes=size)
        self.pending_tasks+=1
        self.pending_bytes+=size
        self.pending_parts+=parts
        self._report_state()

    def submit(self,work,size,consume,*,parts=1,qc_generated=0,history=0,aliases=0):
        size=max(0,int(size));parts=max(1,int(parts))
        # Keep FIFO ordering if an ordinary compatibility task follows a batch.
        self._flush_staged()
        self.wait_capacity(size,parts,consume)
        with self._stage_lock:
            self._admit(size,parts,qc_generated,history,aliases)
            self.pending.append((self.executor.submit(copy_context().run,work),size,parts,1))
        self.drain(consume)

    def submit_batched(self,payload,runner,size,consume,*,parts=1,qc_generated=0,history=0,aliases=0):
        """Stage a bounded independent-asset package within this GPU window.

        Each payload owns its PCM reservation. The package is flushed at eight
        leaders, an admission boundary, window drain, or orderly shutdown;
        no model/codec state or SQL lock is held while staging.
        """
        size=max(0,int(size));parts=max(1,int(parts))
        if self.staged_runner is not None and self.staged_runner is not runner:
            self._flush_staged()
        self.wait_capacity(size,parts,consume)
        with self._stage_lock:
            first=not self.staged
            self.staged_runner=runner
            self.staged.append((payload,size,parts))
            self._admit(size,parts,qc_generated,history,aliases)
            if (len(self.staged)>=self.batch_size or self.pending_parts>=self.max_items
                    or self.pending_bytes>=self._effective_bytes()):
                self._flush_staged()
            elif first:
                self._start_timer()
        self.drain(consume,flush_staged=False)

    def shutdown(self):
        # A failure stops production; already submitted QC-passed data may
        # still commit durable refs. No pending work is silently cancelled.
        self._flush_staged()
        self.executor.shutdown(wait=True,cancel_futures=False)
        for future,_,_,_ in self.pending:
            error=future.exception()
            if error is not None:
                self._report_state(error=str(error))
        self.pending.clear()
        self.pending_tasks=0
        self.pending_bytes=0
        self.pending_parts=0
        self._report_state()

def manage_pending_encoder(fn):
    @wraps(fn)
    def wrapped(*args,**kwargs):
        if kwargs.get("checkpoint_factory") is None:
            return fn(*args,**kwargs)
        encoder=PendingEncoder(bulk=kwargs.get("retry_failures") is not None
                               and not kwargs.get("live_mode") and kwargs.get("retry_targets") is None)
        try:
            kwargs["_checkpoint_encoder"]=encoder
            return fn(*args,**kwargs)
        finally:
            encoder.shutdown()
    return wrapped
