"""Durable, non-destructive SQL-current -> TTS registration reconciliation.

The DB trigger records intent when an already verified TTS work changes. The
worker never synthesizes, rewrites a historical ID, retires, purges or reads an
unknown independent source. Registration is verified against the latest SQL
revision before a pending row is acknowledged. A crash leaves the row for retry.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import re
import sqlite3
import threading
import time
from urllib.parse import urlencode

from .errors import ApiError

logger=logging.getLogger(__name__)


def _target(server):
    target=server.local_speech.proxy_target()
    if not target:raise ApiError("合成服务未启动，当前正文登记待同步",503)
    return target


def _request(server,method,path,body=None,timeout=30):
    target=_target(server);conn=http.client.HTTPConnection(target[0],int(target[1]),timeout=timeout)
    try:
        conn.request(method,path,body=body,headers={"Content-Type":"application/octet-stream"} if body is not None else {})
        response=conn.getresponse();data=json.loads(response.read())
        if not isinstance(data,dict):raise ValueError("合成服务返回无效登记数据")
        if response.status>=400:raise ApiError(str(data.get("detail") or data.get("error") or "合成登记失败"),response.status)
        return data
    finally:conn.close()


def matches(row,snapshot):
    return bool(row and snapshot.get("complete") and not row.get("retired")
        and row.get("book_id")==snapshot.get("book_id")
        and (row.get("book_md5") or row.get("md5"))==snapshot.get("book_md5")
        and row.get("canonical_ref")==snapshot.get("work_id")
        and str(row.get("canonical_revision") or "")==str(snapshot.get("revision") or "")
        and row.get("id_version")==2)


def _confirm(server,snapshot,row):
    if not matches(row,snapshot):raise ApiError("合成登记未确认当前规范正文及分句版本",409)
    service=server.service;work=snapshot["work_id"]
    # Current check/alias/ack are serialized with normal SQL mutations. The
    # worker RPC was outside this lock, so rendering/registration cannot stall editing.
    with service._state_lock:
        current=service.canonical_summary(work)
        if not matches(row,current):raise ApiError("登记期间正文发生修改，将同步最新修订",409)
        service.canonical_bind_alias("tts:"+current["book_id"],work,source="tts")
        with service.db._connection() as db:
            # Also guard the cache revision in SQL: direct DB edits may not
            # acquire service._state_lock. A new invalidation retains its queue.
            db.execute("""DELETE FROM canonical_tts_sync WHERE work_id=? AND EXISTS(
                SELECT 1 FROM canonical_identity WHERE work_id=? AND revision=? AND book_md5=?)""",
                (work,work,current["revision"],current["book_md5"]))
    return row


def register_snapshot(server,snapshot,filename=None,*,timeout=1800,metadata_only=False):
    """The one gateway registration path, used by explicit upload and the sync worker."""
    if not snapshot.get("complete") or not snapshot.get("text"):
        raise ApiError("书籍章节未齐或正文为空，稍后同步",409)
    title=snapshot.get("title") or snapshot.get("name") or filename or "book"
    raw=snapshot["text"].encode("utf8")
    path="/api/v1/reader/import?"+urlencode({
        "filename":re.sub(r"\.(?:txt|text|md)$",".txt",filename,flags=re.I) if filename else title+".txt",
        "name":title,"origin":"clean","canonical_ref":snapshot["work_id"],
        "expected_md5":snapshot["book_md5"],"canonical_revision":snapshot["revision"],
        "expected_book_id":snapshot["book_id"],"content_sha256":hashlib.sha256(raw).hexdigest(),
        "metadata_only":str(bool(metadata_only)).lower()})
    row=_request(server,"POST",path,raw,timeout=timeout)
    return _confirm(server,snapshot,row)


def pending_states(service):
    try:
        with service.db._connection() as db:
            return {r["work_id"]:dict(state="pending",attempts=r["attempts"],last_error=r["last_error"],
                    requested_at=r["requested_at"],retry_at=r["retry_at"],generation=r["generation"])
                    for r in db.execute("SELECT * FROM canonical_tts_sync")}
    except (sqlite3.Error,AttributeError,TypeError):return {}


class RevisionRegistrationSync:
    """One low-frequency metadata reconciler per local gateway; no GPU/model calls."""
    def __init__(self,server,*,now=time.time,interval=1.5,timeout=120):
        self.server=server;self.now=now;self.interval=interval;self.timeout=timeout
        self.event=threading.Event();self.thread=None;self.lock=threading.Lock()

    def start(self):
        if self.thread is not None:return
        self.thread=threading.Thread(target=self._loop,name="canonical-tts-registration",daemon=True);self.thread.start()

    def stop(self):
        self.event.set()
        if self.thread is not None:self.thread.join(timeout=2)

    def _due(self):
        with self.server.service.db._connection() as db:
            row=db.execute("SELECT * FROM canonical_tts_sync WHERE retry_at<=? ORDER BY requested_at,work_id LIMIT 1",(self.now(),)).fetchone()
            if row is None:return None
            return dict(row)

    def _defer(self,item,error):
        attempts=int(item["attempts"])+1;delay=min(120,2**min(attempts,6))
        with self.server.service.db._connection() as db:
            db.execute("""UPDATE canonical_tts_sync SET attempts=?,retry_at=?,last_error=? WHERE work_id=? AND generation=?""",
                       (attempts,self.now()+delay,str(error)[:400],item["work_id"],item["generation"]))

    def process_once(self):
        if not self.lock.acquire(blocking=False):return False
        try:
            item=self._due()
            if item is None:return False
            service=self.server.service;work=item["work_id"]
            try:
                summary=service.canonical_summary(work)
                if not summary.get("complete") or service.db.active_tasks_for_book(work):
                    raise ApiError("正文尚未完整或仍在清洗/抓取，等待当前版本完成",409)
                # Only already bound SQL works may be synchronized automatically.
                with service.db._connection() as db:
                    bound=db.execute("SELECT 1 FROM canonical_aliases WHERE work_id=? AND source='tts' AND substr(alias,1,7)='tts:bk_' AND length(alias)=39 AND substr(alias,8) NOT GLOB '*[^0-9a-f]*' LIMIT 1",(work,)).fetchone()
                if not bound:raise ApiError("缺少已核实的原合成登记归属，不自动同步",409)
                try:
                    found=_request(self.server,"GET",f"/api/v1/reader/books/{summary['book_id']}/chapters",timeout=min(20,self.timeout))
                except ApiError as exc:
                    if exc.status_code!=404:raise
                    found=None
                if matches(found,summary):
                    # Identical current revision already exists: no duplicate worker POST.
                    _confirm(self.server,summary,found)
                else:
                    snapshot=service.canonical_snapshot(work)
                    if not snapshot.get("complete") or service.db.active_tasks_for_book(work):
                        raise ApiError("正文尚未完整或仍在清洗/抓取，等待当前版本完成",409)
                    register_snapshot(self.server,snapshot,timeout=self.timeout,metadata_only=True)
            except Exception as exc:
                # Preserve the durable queue and any old snapshot/asset. A
                # later edit increments generation, so stale errors cannot mark it.
                self._defer(item,exc)
            return True
        finally:self.lock.release()

    def _loop(self):
        while not self.event.is_set():
            try:worked=self.process_once()
            except (sqlite3.Error,OSError,RuntimeError,ValueError) as exc:
                logger.warning("规范正文同步待办暂不可读：%s",exc);worked=False
            self.event.wait(.3 if worked else self.interval)
