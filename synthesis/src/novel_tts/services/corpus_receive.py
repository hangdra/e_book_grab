"""Bounded shared SQLite receiver for independently compressed corpus transfers.

Transport is read-only until the validated request is admitted. One coordinator
owns the pool write connection across active Reader download jobs; a committed
transaction is followed by each request's durable local manifest publication.
"""
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import threading
import time
import zipfile

from . import corpus_transfer as tr

MIB=1024*1024
V2_FORMAT="reader-pool-transfer-v2"
V2_MAX_BUNDLE=128*MIB
V2_MAX_META=16*MIB
V2_MAX_CHAPTERS=64
V2_MAX_CHUNKS=512
GROUP_BYTES=32*MIB
GROUP_ITEMS=32
QUEUE_BYTES=192*MIB
PER_OWNER_BYTES=64*MIB
QUEUE_ITEMS=128
COALESCE_SECONDS=.06


ReceiveDeferred=tr.ReceiveDeferred
ReceivePartialError=tr.ReceivePartialError


@dataclass
class PreparedReceive:
    book_id:str
    remote_chapter:int
    md5:str
    voice:str
    local_chapter:int
    folder:Path
    write:object
    chunks:list
    assets:dict
    packs:dict
    blobs:dict
    size:int


def _prepared(book_id,remote_chapter,md5,voice,local_chapter,folder,write,chunks,assets,packs,blobs):
    if not chunks:return None
    # The same validated byte object can be referenced by multiple chapter
    # subsets; no copying, no PCM conversion, no untrusted path extraction.
    folder=Path(folder).resolve()
    size=sum(map(len,blobs.values()))+len(tr.dumps(chunks))
    if size>GROUP_BYTES:raise tr.TransferError("单个语料提交单元超过安全容量")
    return PreparedReceive(book_id,remote_chapter,md5,voice,local_chapter,folder,write,chunks,assets,packs,blobs,size)


def prepare_v1(data,book_id,remote_chapter,md5,voice,expected,local_chapter,folder,write):
    chunks,assets,packs,blobs=tr._load_bundle(data,book_id,remote_chapter,md5,voice,expected)
    return _prepared(book_id,remote_chapter,md5,voice,local_chapter,folder,write,chunks,assets,packs,blobs)


class _VerifiedArchive:
    """Keep the input ZIP seekable, without retaining its audio BLOBs in RAM."""
    def __init__(self,data):
        if isinstance(data,bytes):self.stream=io.BytesIO(data);self.owned=True
        elif hasattr(data,"read") and hasattr(data,"seek"):self.stream=data;self.owned=False
        else:self.stream=Path(data).open("rb");self.owned=True
        self.zip=None;self.lock=threading.Lock()
    def open(self,expected_sha):
        self.stream.seek(0,2);size=self.stream.tell();self.stream.seek(0)
        if not 0<size<=V2_MAX_BUNDLE:raise tr.TransferError("语料包文件大小异常")
        hasher=hashlib.sha256()
        while True:
            block=self.stream.read(MIB)
            if not block:break
            hasher.update(block)
        if hasher.hexdigest()!=expected_sha:raise tr.TransferError("语料包文件 SHA256 校验失败")
        self.stream.seek(0);self.zip=zipfile.ZipFile(self.stream)
        return self.zip
    def read(self,pk,size):
        try:
            with self.lock:b=self.zip.read("packs/"+pk+".bin")
        except (zipfile.BadZipFile,ValueError,OSError,AttributeError,KeyError) as exc:
            raise tr.TransferError("语料临时包已损坏、缺失或关闭") from exc
        if len(b)!=size or tr.digest(b)!=pk:raise tr.TransferError("压缩语料 SHA256 校验失败")
        return b
    def close(self):
        if self.zip is not None:self.zip.close();self.zip=None
        if self.owned:self.stream.close()
    def __del__(self):
        try:self.close()
        except Exception:pass


@dataclass(frozen=True)
class _PackSource:
    archive:_VerifiedArchive
    sha:str
    length:int
    def __len__(self):return self.length
    def read(self):return self.archive.read(self.sha,self.length)


def prepare_v2(data,book_id,book_md5,voice,revision,plans,*,write,expected_sha256):
    """Verify the whole immutable file, every accepted chapter and every pack.

    plans is the explicitly accepted subset already checked against the user's
    original request; exact chunk membership is required. File-backed verified
    descriptors keep BLOB bytes out of RAM until one bounded SQL batch needs
    them. Caller keeps its seekable input open until all receipts are returned.
    """
    expected_sha256=tr._sha(expected_sha256)
    if (not isinstance(plans,dict) or not 0<len(plans)<=V2_MAX_CHAPTERS
            or sum(len(p["expected"]) for p in plans.values())>V2_MAX_CHUNKS):
        raise tr.TransferError("语料包章节选择超出限制")
    archive=None
    try:
        archive=_VerifiedArchive(data);z=archive.open(expected_sha256)
        infos=z.infolist()
        if (not infos or len(infos)>65537 or len({i.filename for i in infos})!=len(infos)
                or any(i.compress_type!=zipfile.ZIP_STORED for i in infos)
                or sum(i.file_size for i in infos)>V2_MAX_BUNDLE
                or z.getinfo("manifest.json").file_size>V2_MAX_META):
            raise tr.TransferError("不支持的语料包结构")
        doc=json.loads(z.read("manifest.json"))
        if (doc.get("protocol"),doc.get("book_id"),doc.get("book_md5"),doc.get("variant"),doc.get("revision",""))!=(V2_FORMAT,book_id,book_md5,voice,revision or ""):
            raise tr.TransferError("语料包书籍、分句版本或音色身份不符")
        chapters=doc["chapters"];assets=doc["assets"];packs=doc["packs"]
        if not isinstance(chapters,list) or len(chapters)!=len(plans):
            raise tr.TransferError("语料包章数不符")
        used_assets=set();used_packs=set();seen=set();parsed=[]
        for chapter in chapters:
            remote=tr._int(chapter["chapter"])
            if remote in seen or remote not in plans:raise tr.TransferError("语料包含未选择的章")
            seen.add(remote);plan=plans[remote]
            if chapter["chapter_md5"]!=plan["md5"]:raise tr.TransferError("章节内容或分句已变化")
            chunks=chapter["chunks"];expected=plan["expected"]
            if not isinstance(chunks,list) or not chunks or len(chunks)!=len(expected):
                raise tr.TransferError("已接受分块数量不符")
            aa,pp=tr._validate_chunks(chunks,assets,packs,remote,voice,expected,max_chunks=V2_MAX_CHUNKS)
            if {m["chunk"] for m in chunks}!=set(expected):
                raise tr.TransferError("缺少已接受分块")
            used_assets.update(aa);used_packs.update(pp);parsed.append((remote,plan,chunks))
        if seen!=set(plans) or set(assets)!=used_assets or set(packs)!=used_packs or {i.filename for i in infos}!={"manifest.json",*("packs/"+p+".bin" for p in used_packs)}:
            raise tr.TransferError("语料包含无关或缺少已选的数据")
        blobs={}
        for pk,p in packs.items():
            # The transient BLOB is discarded immediately; only an archive
            # descriptor remains. Recheck bytes when admitting a SQL group.
            archive.read(pk,p["bytes"])
            blobs[pk]=_PackSource(archive,pk,p["bytes"])
        result=[]
        for remote,plan,chunks in parsed:
            current=[];aids=set();pids=set();n=0;meta_size=0
            def finish():
                p=_prepared(book_id,remote,plan["md5"],voice,plan["local_chapter"],plan["folder"],write,
                    current,{a:assets[a] for a in aids},{p:packs[p] for p in pids},{p:blobs[p] for p in pids})
                if p is not None:result.append(p)
            for m in chunks:
                aa={p["asset_id"] for p in m["pool"]["parts"]}
                pp={assets[a]["pack"] for a in aa}
                extra=sum(len(blobs[p]) for p in pp-pids);meta=len(tr.dumps(m))+4
                if current and (len(current)>=tr.MAX_CHUNKS or n+extra+meta_size+meta>GROUP_BYTES-1024):
                    finish();current=[];aids=set();pids=set();n=0;meta_size=0
                    extra=sum(len(blobs[p]) for p in pp)
                current.append(m);aids.update(aa);pids.update(pp);n+=extra;meta_size+=meta
            finish()
        return result
    except (zipfile.BadZipFile,KeyError,TypeError,OverflowError,AttributeError,UnicodeError,json.JSONDecodeError) as exc:
        if archive is not None:archive.close()
        raise tr.TransferError("语料包损坏") from exc
    except BaseException:
        if archive is not None:archive.close()
        raise


def _commit(pool,prepared,writer,metrics):
    """One verified batch, one FULL transaction. No filesystem publish in SQL."""
    started=time.perf_counter();packs={};sources={};requested_assets=set()
    try:
        for item in prepared:
            for pk,p in item.packs.items():
                p=tr._pack_dict(p);source=item.blobs[pk]
                if pk in packs:
                    if packs[pk]!=p or (isinstance(sources[pk],bytes) and isinstance(source,bytes) and sources[pk]!=source):
                        raise tr.TransferError("同 ID 原压缩语料冲突")
                    continue
                packs[pk]=p;sources[pk]=source
            requested_assets.update(item.assets)
        # Read/recheck original immutable ZIP members before taking the SQL
        # lock. The entire group is bounded at admission, not the full v2 file.
        blobs={pk:(source if isinstance(source,bytes) else source.read()) for pk,source in sources.items()}
    finally:tr._elapsed(metrics,"persist_group_blob_read_wall_ms",started)
    ctx=writer.transaction(pool,metrics) if writer is not None else pool._tx()
    started=time.perf_counter();entered=False;outputs=[]
    try:
        with ctx as db:
            tr._elapsed(metrics,"persist_sql_begin_wall_ms",started)
            entered=True;body_started=time.perf_counter()
            try:
                db.execute("""CREATE TABLE IF NOT EXISTS imported_asset_proof(
                    asset TEXT PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE,
                    pack TEXT NOT NULL,source_decoded_hash TEXT NOT NULL)""")
                existing={r[0]:tuple(r) for r in tr._existing_rows(db,"packs","id,blob,rate,count,format,bitrate,bytes",packs)}
                new=[]
                for pk,p in packs.items():
                    want=(pk,blobs[pk],p["rate"],p["count"],p["format"],p["bitrate"],p["bytes"])
                    old=existing.pop(pk,None)
                    if old is None:new.append(want)
                    elif old!=want:raise tr.TransferError("本地同 ID 压缩语料不一致")
                del existing
                if new:
                    new.sort(key=lambda r:r[0])
                    db.executemany("INSERT INTO packs VALUES(?,?,?,?,?,?,?)",new)
                columns="id,pack,start,count,raw_hash,decoded_hash,partial_hash"
                existing_assets={r[0]:tuple(r) for r in tr._existing_rows(db,"assets",columns,requested_assets)}
                new_assets={};proofs=[];remaps=[]
                for item in prepared:
                    remap={}
                    for aid,a in item.assets.items():
                        payload=tuple(a[k] for k in tr._ASSET_FIELDS)
                        row=new_assets.get(aid) or existing_assets.get(aid)
                        if row is not None and row!=payload:
                            local=tr.digest(tr.dumps(["imported",payload]))
                            payload=(local,*payload[1:])
                            row=new_assets.get(local) or existing_assets.get(local)
                            if row is None:
                                raw=db.execute("SELECT "+columns+" FROM assets WHERE id=?",(local,)).fetchone()
                                if raw is not None:
                                    row=tuple(raw);existing_assets[local]=row
                            if row is not None and row!=payload:raise tr.TransferError("本地语料冲突")
                        local=payload[0];remap[aid]=local
                        if row is None:
                            new_assets[local]=payload
                            proofs.append((local,a["pack"],a["decoded_hash"]))
                    remaps.append(remap)
                if new_assets:
                    db.executemany("INSERT INTO assets VALUES(?,?,?,?,?,?,?)",(new_assets[k] for k in sorted(new_assets)))
                    db.executemany("INSERT INTO imported_asset_proof VALUES(?,?,?)",sorted(proofs))
                new_refs=[];planned_refs={};planned_paths=set()
                for item,remap in zip(prepared,remaps):
                    receipts={};manifests=[]
                    for source in item.chunks:
                        # Do not mutate the verified input: failed multi-request
                        # transactions can safely retry single requests.
                        m=dict(source);i=m["chunk"];stem=f"c{item.local_chapter:04d}-{i:03d}";path=item.folder/(stem+".json")
                        if path in planned_paths:raise tr.TransferError("同一语料清单不能在同批重复发布")
                        planned_paths.add(path)
                        recipe=dict(m["pool"]);recipe["parts"]=[dict(p,asset_id=remap[p["asset_id"]]) for p in recipe["parts"]]
                        m["pool"]=recipe;owner=tr.owner_for(path)
                        gen=tr.digest(tr.dumps([item.book_id,item.remote_chapter,item.voice,i,m.pop("remote_generation",None),recipe]))
                        ident=(owner,gen);wanted=[(n,p["asset_id"]) for n,p in enumerate(recipe["parts"])]
                        prior=planned_refs.get(ident)
                        if prior is None:
                            prior=[tuple(r) for r in db.execute("SELECT position,asset FROM refs WHERE owner=? AND generation=? ORDER BY position",ident)]
                        if prior and prior!=wanted:raise tr.TransferError("本地语料索引冲突")
                        if not prior:
                            new_refs.extend((owner,gen,n,a) for n,a in wanted)
                            planned_refs[ident]=wanted
                        m.update(chapter=item.local_chapter,remote_chapter=item.remote_chapter,pool_owner=owner,pool_generation=gen,
                                 portable_pool_transfer=1,source_book_id=item.book_id,source_chapter_md5=item.md5,source_variant_id=item.voice)
                        fmt=recipe["format"];ext=".opus" if fmt=="opus" else "."+fmt
                        m.update(format=fmt,ext=ext[1:],bytes=int(m.get("logical_bytes") or m.get("bytes") or 0))
                        manifests.append((path,m))
                        segs=m.get("segments") or []
                        receipts[i]=dict(index=i,first=m["first"],count=m["count"],duration_ms=m["duration_ms"],bytes=m["bytes"],
                                        file=stem+ext,manifest=stem+".json",sample=str(segs[0].get("text",""))[:200] if segs else "")
                    outputs.append((receipts,manifests))
                if new_refs:
                    db.executemany("INSERT INTO refs VALUES(?,?,?,?)",sorted(new_refs))
            finally:
                tr._elapsed(metrics,"persist_sql_work_wall_ms",body_started)
                started=time.perf_counter()
    finally:
        tr._elapsed(metrics,"persist_sql_commit_wall_ms" if entered else "persist_sql_begin_wall_ms",started)
    return outputs


def _publish(pool,item,result,metrics):
    receipts,manifests=result;started=time.perf_counter()
    try:
        for path,m in manifests:
            old=None
            if path.is_file():
                try:old=json.loads(path.read_text(encoding="utf8"))
                except (ValueError,OSError):pass
            if old!=m:item.write(path,tr.dumps(m)+b"\n")
            if (isinstance(old,dict) and old.get("pool_owner")==m["pool_owner"]
                    and old.get("pool_generation") and old["pool_generation"]!=m["pool_generation"]):
                try:pool.release(old["pool_owner"],old["pool_generation"])
                except (OSError,ValueError,sqlite3.Error):pass
    finally:tr._elapsed(metrics,"persist_manifest_wall_ms",started)
    return receipts


@dataclass
class _Queued:
    item:PreparedReceive
    allowed:object
    future:Future
    at:float
    multi:bool
    owner:int


class _Coordinator:
    def __init__(self,pool):
        self.pool=pool;self.cv=threading.Condition();self.pending=deque();self.reserved=0
        self.inflight=0;self.owner_bytes={};self.users=0;self.stopping=False
        self.thread=threading.Thread(target=self._run,daemon=True,name="reader-pool-single-writer")
        self.thread.start()

    @staticmethod
    def _allowed(guard):
        if guard is not None and not guard():raise ReceiveDeferred("语料提交前任务已暂停或取消")

    def submit(self,item,allowed,multi=False,owner=0):
        if item.size>GROUP_BYTES:raise tr.TransferError("语料提交超过单批上限")
        began=time.perf_counter()
        while True:
            self._allowed(allowed)
            with self.cv:
                if self.stopping:raise tr.ReceiveWriterError("共享语料写入已结束")
                if (self.reserved+item.size<=QUEUE_BYTES and self.inflight<QUEUE_ITEMS
                        and self.owner_bytes.get(owner,0)+item.size<=PER_OWNER_BYTES):
                    f=Future();self.pending.append(_Queued(item,allowed,f,began,multi,owner))
                    self.reserved+=item.size;self.inflight+=1
                    self.owner_bytes[owner]=self.owner_bytes.get(owner,0)+item.size
                    self.cv.notify_all();return f
                self.cv.wait(.1)

    def _finish(self,q,*,result=None,error=None):
        # Future result is issued only after SQL commit and manifest publication.
        with self.cv:
            self.reserved-=q.item.size;self.inflight-=1
            remaining=self.owner_bytes[q.owner]-q.item.size
            if remaining:self.owner_bytes[q.owner]=remaining
            else:self.owner_bytes.pop(q.owner,None)
            self.cv.notify_all()
        if error is None:q.future.set_result(result)
        else:q.future.set_exception(error)

    def _take(self):
        with self.cv:
            while not self.pending and not self.stopping:self.cv.wait()
            if not self.pending:return []
            first=self.pending.popleft();group=[first];size=first.item.size
            deadline=time.monotonic()+(COALESCE_SECONDS if self.users>1 or first.multi else 0)
            while len(group)<GROUP_ITEMS:
                if self.pending:
                    nxt=self.pending[0]
                    if size+nxt.item.size>GROUP_BYTES:break
                    group.append(self.pending.popleft());size+=nxt.item.size;continue
                remain=deadline-time.monotonic()
                if remain<=0 or self.stopping:break
                self.cv.wait(remain)
            return group

    def _apply(self,writer,group):
        admitted=[];waits={};now=time.perf_counter()
        for q in group:
            try:self._allowed(q.allowed)
            except BaseException as exc:self._finish(q,error=exc)
            else:
                admitted.append(q);waits[id(q)]=(now-q.at)*1000
        if not admitted:return
        common={};start=time.perf_counter()
        try:results=_commit(self.pool,[q.item for q in admitted],writer,common)
        except tr.ReceiveWriterError as exc:
            exc.pool_receive_metrics=common
            for q in admitted:self._finish(q,error=exc)
            return
        except (tr.TransferError,sqlite3.IntegrityError) as exc:
            # A single payload conflict must not stop unrelated books.
            # Input was not mutated; rollback happened before publishing.
            if len(admitted)>1:
                for q in admitted:self._apply(writer,[q])
            else:
                exc.pool_receive_metrics=common
                self._finish(admitted[0],error=exc)
            return
        except BaseException as exc:
            exc.pool_receive_metrics=common
            for q in admitted:self._finish(q,error=exc)
            return
        common.update(persist_writer_transactions=1,persist_writer_group_members=len(admitted),
                      persist_writer_group_bytes=sum(q.item.size for q in admitted),
                      persist_writer_group_wall_ms=(time.perf_counter()-start)*1000)
        # common is shared by all group results; receive_prepared counts it
        # once per caller invocation, even if several chapters share a commit.
        for q,result in zip(admitted,results):
            metrics={"persist_writer_queue_wall_ms":waits[id(q)]}
            try:rows=_publish(self.pool,q.item,result,metrics)
            except BaseException as exc:self._finish(q,error=exc)
            else:self._finish(q,result=(q.item.local_chapter,rows,common,metrics))

    def _run(self):
        writer=tr.ReceiveWriter(cache_kib=256*1024,checkpoint_target_bytes=96*MIB,wal_retain_bytes=128*MIB)
        try:
            while True:
                group=self._take()
                if not group:break
                self._apply(writer,group)
        finally:
            try:writer.close()
            finally:
                with self.cv:
                    self.stopping=True
                    rest=list(self.pending);self.pending.clear()
                for q in rest:self._finish(q,error=tr.ReceiveWriterError("共享语料写入线程已结束"))

    def close(self):
        with self.cv:self.stopping=True;self.cv.notify_all()
        self.thread.join()


_REGISTRY={}
_REGISTRY_LOCK=threading.Lock()


class SharedReceiver:
    """Download-job lease; normal job exits release only this lease."""
    def __init__(self,pool):
        self._owner=threading.get_ident();self._key=pool.db_path.resolve();self._closed=False
        with _REGISTRY_LOCK:
            coord=_REGISTRY.get(self._key)
            if coord is None:
                coord=_Coordinator(pool);_REGISTRY[self._key]=coord
            with coord.cv:coord.users+=1
            self.coordinator=coord
    def _check(self):
        if self._closed or self._owner!=threading.get_ident():
            raise tr.ReceiveWriterError("语料写入租约不属于当前任务")
    def submit(self,item,allowed,multi=False):
        self._check();return self.coordinator.submit(item,allowed,multi,id(self))
    def close(self):
        if self._closed:return
        self._check();self._closed=True
        with _REGISTRY_LOCK:
            c=self.coordinator
            with c.cv:c.users-=1;last=c.users==0
            if last:
                try:c.close()
                finally:
                    if _REGISTRY.get(self._key) is c:_REGISTRY.pop(self._key,None)


def receive_prepared(pool,prepared,*,session=None,allowed=None,writer=None,metrics=None):
    if not prepared:return []
    if session is None:
        # Preserve the direct single-package API for tests/other callers;
        # a caller supplying several prepared units cannot bypass SQL bounds.
        out=[];group=[];size=0
        def direct(items):
            if allowed is not None and not allowed():raise ReceiveDeferred("语料提交前任务已暂停或取消")
            common={}
            try:results=_commit(pool,items,writer,common)
            finally:
                if metrics is not None:
                    for k,v in common.items():metrics[k]=metrics.get(k,0)+v
            for item,result in zip(items,results):
                out.append((item.local_chapter,_publish(pool,item,result,metrics)))
        try:
            for item in prepared:
                if item.size>GROUP_BYTES:raise tr.TransferError("语料提交超过单批上限")
                if group and (size+item.size>GROUP_BYTES or len(group)>=GROUP_ITEMS):
                    direct(group);group=[];size=0
                group.append(item);size+=item.size
            if group:direct(group)
        except Exception as exc:
            if out:raise ReceivePartialError(out,[exc]) from exc
            raise
        return out
    if session._key!=pool.db_path.resolve():raise tr.ReceiveWriterError("语料写入租约对应其他数据库")
    futures=[];errors=[];out=[];counted=[]
    for item in prepared:
        try:futures.append(session.submit(item,allowed,len(prepared)>1))
        except BaseException as exc:errors.append(exc);break
    # Even on cancellation/failed admission, drain every already submitted
    # Future. No background writes remain after the owning request returns.
    for f in futures:
        try:local,rows,common,extra=f.result()
        except BaseException as exc:
            errors.append(exc)
            common=getattr(exc,"pool_receive_metrics",None)
            if metrics is not None and common is not None and not any(previous is common for previous in counted):
                counted.append(common)
                for k,v in common.items():metrics[k]=metrics.get(k,0)+v
        else:
            out.append((local,rows))
            if metrics is not None:
                if not any(previous is common for previous in counted):
                    counted.append(common)
                    for k,v in common.items():metrics[k]=metrics.get(k,0)+v
                for k,v in extra.items():metrics[k]=metrics.get(k,0)+v
    if errors:
        if out:raise ReceivePartialError(out,errors)
        raise errors[0]
    return out
