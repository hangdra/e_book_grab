"""Bounded in-process reader prefetch windows; one dispatcher, no GPU overlap."""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

logger = logging.getLogger(__name__)


class CapacityError(RuntimeError):
    pass


@dataclass
class Task:
    key: str
    text: str
    before: str
    after: str
    config: Any
    state: str = "queued"
    looked_up: bool = False
    prior_cache_hit: bool = False
    result: Any = None
    error: str | None = None
    touched: float = field(default_factory=time.monotonic)


@dataclass
class Window:
    window_id: str
    session_id: str
    items: list[tuple[str, str]]
    created: float
    touched: float
    sequence: int
    cancelled: bool = False
    prior_ready: set[str] = field(default_factory=set)


class LivePrefetch:
    """State is a small capability index, not an audio store. Results are durable recipes."""
    def __init__(self, lookup: Callable, generate: Callable, busy: Callable, *,
                 ttl=180.0, hard_ttl=1800.0, max_windows=12, max_tasks=384,
                 lookup_many=None):
        self.lookup, self.generate, self.busy = lookup, generate, busy
        self.lookup_many=lookup_many
        self.ttl, self.hard_ttl = ttl, hard_ttl
        self.max_windows, self.max_tasks = max_windows, max_tasks
        self.tasks: dict[str, Task] = {}
        self.windows: dict[str, Window] = {}
        self.cv = threading.Condition(threading.RLock())
        self.worker = None
        self.closed = False
        self.sequence = 0
        self.submissions: list[float] = []

    def _purge(self, now):
        for wid, win in list(self.windows.items()):
            if now - win.touched > self.ttl or now - win.created > self.hard_ttl:
                self.windows.pop(wid)
        referenced = {key for win in self.windows.values() for _, key in win.items}
        for key, task in list(self.tasks.items()):
            if key not in referenced and task.state != "running":
                self.tasks.pop(key)
        self.submissions[:] = [t for t in self.submissions if now-t < 60]

    def _active_refs(self):
        return {key for win in self.windows.values() if not win.cancelled for _, key in win.items}

    def create(self, session_id: str, items: list[tuple[str,str]], config: Any,
               config_key: str, before="", after="") -> dict:
        now = time.monotonic()
        specs = []
        for i, (item_id, text) in enumerate(items):
            prev = items[i-1][1] if i else before
            nxt = items[i+1][1] if i+1 < len(items) else after
            key = hashlib.sha256(json.dumps([config_key,text,prev,nxt],ensure_ascii=False,
                                             separators=(",",":")).encode()).hexdigest()
            specs.append((item_id, Task(key,text,prev,nxt,config)))
        with self.cv:
            self._purge(now)
            if self.closed:
                raise CapacityError("prefetch dispatcher unavailable")
            if len(self.submissions) >= 120:
                raise CapacityError("too many prefetch requests; retry in one minute")
            older = [win for win in self.windows.values() if win.session_id == session_id]
            # Never evict active unrelated user windows; expire old cancelled handles first.
            for win in sorted(older,key=lambda w:w.sequence)[:-2]:
                self.windows.pop(win.window_id,None)
            for win in sorted(self.windows.values(),key=lambda w:w.touched):
                if len(self.windows) < self.max_windows:
                    break
                if win.cancelled:
                    self.windows.pop(win.window_id,None)
            self._purge(now)
            if len(self.windows) >= self.max_windows:
                raise CapacityError("prefetch windows full; stop an old window or retry")
            if len(self.tasks.keys() | {t.key for _,t in specs}) > self.max_tasks:
                raise CapacityError("prefetch capacity exhausted; retry later")
            for win in older:
                win.cancelled = True
            for _,task in specs:
                old = self.tasks.get(task.key)
                if old is None or old.state == "failed":
                    self.tasks[task.key] = task
            prior_ready={t.key for _,t in specs if self.tasks[t.key].state=="ready"}
            self.sequence += 1
            win = Window(uuid.uuid4().hex,session_id,[(i,t.key) for i,t in specs],now,now,self.sequence,
                         prior_ready=prior_ready)
            self.windows[win.window_id] = win
            self.submissions.append(now)
            if self.worker is None or not self.worker.is_alive():
                self.worker = threading.Thread(target=self._loop,name="reader-prefetch",daemon=True)
                self.worker.start()
            self.cv.notify_all()
            return self._snapshot(win)

    def _window(self, wid, session):
        now=time.monotonic()
        self._purge(now)
        win=self.windows.get(wid)
        if win is None or win.session_id != session:
            raise KeyError("window not found or expired")
        win.touched=now
        return win

    def _snapshot(self, win):
        items=[]
        for item_id,key in win.items:
            task=self.tasks[key]
            state=task.state
            if win.cancelled and state not in ("ready","failed"):
                state="cancelled"
            row={"id":item_id,"status":state}
            if state=="ready":
                row["cached"]=task.prior_cache_hit or bool(getattr(task.result,"cached",False))
                row["available_immediately"]=row["cached"] or key in win.prior_ready
            elif state=="failed":
                row["error"]=task.error
            items.append(row)
        complete=not win.cancelled and all(i["status"] in ("ready","failed") for i in items)
        state=("cancelled" if win.cancelled else "done" if complete else
               "waiting" if self.busy() else "active")
        return {"window_id":win.window_id,"status":state,"complete":complete,"items":items}

    def status(self,wid,session):
        with self.cv:
            return self._snapshot(self._window(wid,session))

    def cancel(self,wid,session):
        with self.cv:
            win=self._window(wid,session)
            win.cancelled=True
            self.cv.notify_all()
            return self._snapshot(win)

    def get_result(self,wid,session,item_id,*,with_config=False):
        with self.cv:
            win=self._window(wid,session)
            key=next((k for i,k in win.items if i==item_id),None)
            if key is None:
                raise KeyError("item not found")
            task=self.tasks[key]
            if task.state!="ready":
                raise LookupError("audio not ready")
            return (task.result,task.config) if with_config else task.result

    def _pick(self):
        # One complete current window per dispatch, never a separate first
        # sentence GPU round. Prefer windows whose current sentence is missing
        # before windows whose current sentence is already ready.
        wins=sorted((w for w in self.windows.values() if not w.cancelled),
                    key=lambda w:(self.tasks[w.items[0][1]].state=="queued",w.sequence),
                    reverse=True)
        for win in wins:
            unique={}
            for _,key in win.items:
                task=self.tasks[key]
                if task.state=="queued":
                    unique[key]=task
            if unique:
                return list(unique.values())[:32]
        return []

    def _state(self,task,state,result=None,error=None,*,prior_cache_hit=False):
        with self.cv:
            if self.tasks.get(task.key) is task:
                task.state,task.result,task.error=state,result,error
                task.prior_cache_hit=prior_cache_hit
                task.touched=time.monotonic()
            self.cv.notify_all()

    def _loop(self):
        while True:
            with self.cv:
                self._purge(time.monotonic())
                if self.closed:
                    return
                picked=self._pick()
                if not picked:
                    self.cv.wait(2)
                    continue
            # The real batch core already looks up durable assets. Do not repeat
            # all frontend work per sentence before normal inference. Cache-only
            # probes run only while formal or older interactive work owns the GPU.
            if self.busy():
                with self.cv:
                    refs=self._active_refs()
                    probes=[t for t in picked if not t.looked_up and t.key in refs]
                    for task in probes:
                        task.looked_up=True
                if probes:
                    try:
                        if self.lookup_many is not None and len(probes)>1:
                            self.lookup_many(probes,lambda i,r:self._state(probes[i],"ready",r,prior_cache_hit=True))
                        else:
                            for task in probes:
                                result=self.lookup(task)
                                if result is not None:
                                    self._state(task,"ready",result,prior_cache_hit=True)
                    except Exception:
                        logger.exception("reader prefetch lookup failed")
                with self.cv:
                    if self.busy():
                        self.cv.wait(.5)
                continue
            with self.cv:
                self._purge(time.monotonic())
                # Re-pick because a newer foreground request may have arrived.
                candidates=self._pick()
                if not candidates:
                    continue
                if self.busy():
                    continue
                running=candidates
                dispatch_sequence=self.sequence
                for task in running:
                    task.state="running"
            stop_requested=False
            def should_stop():
                nonlocal stop_requested
                with self.cv:
                    self._purge(time.monotonic())
                    refs=self._active_refs()
                    # A newly queued foreground gets the next safe engine turn.
                    # The core tests this at batch boundaries, not by truncating
                    # an in-flight sample. A stop is sticky for this invocation.
                    foreground_waiting=any(
                        w.sequence>dispatch_sequence and self.tasks[w.items[0][1]].state=="queued"
                        for w in self.windows.values() if not w.cancelled)
                    stop_requested = (stop_requested or self.closed or self.busy()
                                      or (len(running)>1 and foreground_waiting)
                                      or not any(t.key in refs and t.state=="running" for t in running))
                    return stop_requested
            def on_result(index,result):
                self._state(running[index],"ready",result)
            def on_failed(index,detail):
                message = str(detail.get("reason") or "quality_failed") if isinstance(detail,dict) else str(detail)
                self._state(running[index],"failed",error=message[:256])
            try:
                self.generate(running,on_result,on_failed,should_stop)
            except Exception:
                logger.exception("reader prefetch generation failed")
                for task in running:
                    if task.state=="running":
                        self._state(task,"failed",error="synthesis_failed")
            finally:
                # Safe stops do not imply failed QC. Leave unfinished work queued
                # only while it still has a current owner, and never drop persisted audio.
                with self.cv:
                    refs=self._active_refs()
                    for task in running:
                        if task.state=="running":
                            if task.key in refs and stop_requested:
                                task.state="queued"
                            elif task.key in refs:
                                task.state,task.error="failed","no_result"
                            else:
                                task.state="queued"
                    self.cv.notify_all()

    def close(self):
        with self.cv:
            self.closed=True
            self.cv.notify_all()
        if self.worker is not None:
            self.worker.join(timeout=5)
