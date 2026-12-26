"""Versioned multi-chapter, immutable original-pack export (no codec).

Each finished package is an OS-owned anonymous temporary file, not a corpus
backup. The source read lock and SQLite read transaction are released before
HTTP delivery; the file lease then supports byte-exact Range resumption.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
import hashlib
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile

from . import corpus_transfer as v1

FORMAT = "reader-pool-transfer-v2"
MAX_BYTES = 128 * 1024 * 1024
TARGET_BYTES = 96 * 1024 * 1024
MAX_META = 16 * 1024 * 1024
MAX_CHAPTERS = 64
MAX_CHUNKS = 512
MAX_PACKS = 32768
MAX_COMMIT_UNIT_BYTES = 32 * 1024 * 1024
MAX_DETAIL_CHUNKS = 65536
MAX_PACKAGES = 4
TTL = 300
STREAM_BYTES = 1024 * 1024
_MD5 = re.compile(r"[0-9a-f]{32}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


class PackageBusy(v1.TransferError):
    pass


class PackageMissing(v1.TransferError):
    pass


class PackageExpired(v1.TransferError):
    pass


class BadRange(v1.TransferError):
    def __init__(self, size):
        self.size = size
        super().__init__("请求的续传字节范围无效")


def capabilities():
    return dict(protocol=FORMAT, max_bytes=MAX_BYTES, target_bytes=TARGET_BYTES,
                max_chapters=MAX_CHAPTERS, max_chunks=MAX_CHUNKS, range=True,
                max_meta=MAX_META, ttl=TTL)


def _md5(value):
    if not isinstance(value, str) or not _MD5.fullmatch(value):
        raise v1.TransferError("无效书籍或章节MD5")
    return value


def _request(payload):
    if not isinstance(payload, dict):
        raise v1.TransferError("语料请求必须是对象")
    if set(payload)-{"voice", "book_md5", "revision", "chapters"}:
        raise v1.TransferError("不支持的语料请求字段")
    voice = payload.get("voice")
    if not isinstance(voice, str) or not 0 < len(voice) <= 160:
        raise v1.TransferError("必须选择准确的音色版本")
    md5 = _md5(payload.get("book_md5"))
    revision = payload.get("revision")
    if revision is not None and (not isinstance(revision, str) or len(revision)>256):
        raise v1.TransferError("无效书籍修订版本")
    rows = payload.get("chapters")
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_CHAPTERS:
        raise v1.TransferError("选中章节数量超限")
    chapters, seen, total = [], set(), 0
    for row in rows:
        if not isinstance(row, dict) or set(row)!={"chapter", "md5", "chunks"}:
            raise v1.TransferError("无效章节选择")
        ci = v1._int(row["chapter"])
        if ci in seen:
            raise v1.TransferError("重复选择章节")
        seen.add(ci)
        digest = _md5(row["md5"])
        ids = row["chunks"]
        if not isinstance(ids,list) or not ids or len(ids)>MAX_CHUNKS:
            raise v1.TransferError("无效语料块选择")
        ids = [v1._int(i) for i in ids]
        if len(set(ids))!=len(ids):
            raise v1.TransferError("重复选择语料块")
        total += len(ids)
        if total>MAX_CHUNKS:
            raise v1.TransferError("选中语料块数量超限")
        chapters.append((ci,digest,ids))
    return voice,md5,revision,chapters


def _source(lib,book_id,voice,md5,revision):
    meta = lib._read_book(book_id)
    if not meta:
        raise FileNotFoundError("书籍不存在")
    if meta.get("md5")!=md5:
        raise v1.TransferError("书籍正文或分句合同已变化，请重新加载")
    if meta.get("canonical_ref"):
        lib._validate_canonical_snapshot_header(meta)
    actual = str(meta.get("canonical_revision") or "")
    if revision is not None and revision!=actual:
        raise v1.TransferError("书籍修订版本已变化，请重新加载")
    if voice not in (lib._load_voices(book_id).get("voices") or {}):
        raise v1.TransferError("音色版本已变化，请重新加载")
    return meta,actual


def describe(lib,book_id,payload):
    """One bounded metadata request for multiple exactly selected chapters."""
    if not isinstance(payload,dict) or not isinstance(payload.get("chapters"),list):
        raise v1.TransferError("无效大包章节请求")
    rows=payload["chapters"]
    if any(not isinstance(r,dict) or set(r)!={"chapter","md5"} for r in rows):
        raise v1.TransferError("无效大包章节请求")
    # Reuse the exact identity/selection schema, omitting the dummy chunk IDs.
    checked=dict(payload,chapters=[dict(r,chunks=[0]) for r in rows])
    voice,md5,expected_revision,chapters=_request(checked)
    book_id=lib.validate_id(book_id)
    out=[]
    detail_chunks=0
    actual=None
    for ci,digest,_ in chapters:
        with lib._POOL_AUDIO_READ_LOCK:
            meta,revision=_source(lib,book_id,voice,md5,expected_revision if actual is None else actual)
            actual=revision
            cm=(meta.get("chapters") or {}).get(str(ci)) or {}
            if cm.get("md5")!=digest or not cm.get("sentences"):
                raise v1.TransferError("源章节正文或分句已变化")
            entry=lib._load_voices(book_id)["voices"][voice]
            chunk_size=lib._entry_chunk_sentences(entry,meta)
            total=lib._chunk_count(lib._chapter_sentence_count(cm),chunk_size)
            detail_chunks+=total
            if detail_chunks>MAX_DETAIL_CHUNKS:raise v1.TransferError("章节块目录超过大包核验上限")
            valid=lib._valid_chunks(cm,lib._read_summary(book_id,voice,ci))
            chunks=[]
            for i in range(total):
                first=i*chunk_size;count=min(chunk_size,lib._chapter_sentence_count(cm)-first)
                item=valid.get(i)
                chunks.append(dict(index=i,first=first,count=count,ready=item is not None,
                    duration_ms=item["duration_ms"] if item else 0,bytes=item["bytes"] if item else 0,
                    **({"storage_kind":"pool_manifest_v1","format":item.get("format","opus")}
                       if item and item.get("storage_kind")=="pool_manifest_v1" else {})))
            out.append(dict(book_id=book_id,chapter=ci,title=cm.get("title",""),md5=digest,
                variant_id=voice,sentences=lib._chapter_sentence_count(cm),chunk_sentences=chunk_size,
                chunks_total=total,chunks_done=len(valid),ready=total>0 and len(valid)>=total,chunks=chunks))
    return dict(protocol=FORMAT,book_id=book_id,book_md5=md5,revision=actual,variant=voice,details=out)


def _zip_info(name):
    # Stable metadata makes identical snapshot selections byte-identical.
    info = zipfile.ZipInfo(name,date_time=(1980,1,1,0,0,0))
    info.compress_type = zipfile.ZIP_STORED
    info.create_system = 0
    return info


def _rows(db,table,columns,ids):
    ids = sorted(ids)
    for start in range(0,len(ids),400):
        batch=ids[start:start+400]
        yield from db.execute(f"SELECT {columns} FROM {table} WHERE id IN ({','.join('?' for _ in batch)}) ORDER BY id",batch)


def _chunk(lib,db,book_id,voice,chapter,cm,i,summary_row,first,count,assets,packs):
    from . import pool_corpus
    mp = lib.chunk_manifest_path(book_id,voice,chapter,i)
    m = pool_corpus.read_manifest(mp)
    if (not pool_corpus.is_virtual(summary_row) or not pool_corpus.is_virtual(m)
            or (m.get("chapter"),m.get("chunk"),m.get("variant_id"),m.get("first"),m.get("count"))!=(chapter,i,voice,first,count)
            or m.get("hash")!=lib._hash_sentences(cm["sentences"][first:first+count])
            or m.get("pool_owner")!=v1.owner_for(mp)
            or not m.get("pool_generation")
            or any(m.get(k)!=summary_row.get(k) for k in ("pool_owner","pool_generation","pool","hash","first","count"))):
        raise v1.TransferError("源语料块未发布、旧式或身份不一致；请先修复源语料")
    recipe = v1._ordered(m["pool"])
    actual = [tuple(r) for r in db.execute("SELECT position,asset FROM refs WHERE owner=? AND generation=? ORDER BY position",
                                           (m["pool_owner"],m["pool_generation"]))]
    if actual!=[(n,p["asset_id"]) for n,p in enumerate(recipe["parts"])]:
        raise v1.TransferError("源语料已发布引用不一致")
    if m.get("sample_rate")!=recipe["sample_rate"]:
        raise v1.TransferError("源语料采样时间轴不一致")
    duration=round(recipe["count"]*1000/recipe["sample_rate"])
    if abs(duration-v1._int(m.get("duration_ms"),1))>1 or not isinstance(m.get("segments"),list):
        raise v1.TransferError("源语料时间轴不一致")
    for seg in m["segments"]:
        if not first<=v1._int(seg.get("index"))<first+count or v1._int(seg.get("start_ms"))+v1._int(seg.get("duration_ms"))>duration+2:
            raise v1.TransferError("源语料句子时间轴不一致")
    aids={p["asset_id"] for p in recipe["parts"]}-assets.keys()
    aa={r["id"]:v1._asset_dict(r) for r in _rows(db,"assets",",".join(v1._ASSET_FIELDS),aids)}
    if set(aa)!=aids:
        raise v1.TransferError("源语料资产不存在")
    def asset(aid):
        return aa.get(aid) or assets[aid]
    pids={asset(p["asset_id"])["pack"] for p in recipe["parts"]}-packs.keys()
    pp={r["id"]:v1._pack_dict(r) for r in _rows(db,"packs",",".join(v1._PACK_FIELDS),pids)}
    if set(pp)!=pids:
        raise v1.TransferError("源压缩语料不存在")
    for part in recipe["parts"]:
        a=asset(part["asset_id"]);pid=a["pack"]
        v1._check_full(a,pp.get(pid) or packs[pid],part,recipe)
    public={k:v for k,v in m.items() if k not in
            ("pool","pool_owner","pool_generation","pending_checkpoint","reusable_parts")}
    public.update(pool=recipe,remote_generation=m["pool_generation"])
    # Receiver enforces a 32MiB durable commit unit. Even a fully deduped
    # chunk must fit by its logical independent-pack bytes, not just its
    # incremental wire bytes.
    chunk_pids={asset(part["asset_id"])["pack"] for part in recipe["parts"]}
    if sum((pp.get(pid) or packs[pid])["bytes"] for pid in chunk_pids)+len(v1.dumps(public))>MAX_COMMIT_UNIT_BYTES:
        raise v1.TransferError("单个语料块超过本机安全提交容量，请先修复源分块")
    return public,aa,pp


def export_file(lib,book_id,payload,file):
    """Write bounded deterministic ZIP into a caller-owned fresh temp file.

    The source lock is per chapter; the exact immutable book/voice is checked
    each time. No source lock/SQLite snapshot survives export_file returning.
    """
    from . import pool_corpus
    book_id=lib.validate_id(book_id)
    voice,md5,expected_revision,chapters=_request(payload)
    with lib._POOL_AUDIO_READ_LOCK:
        meta,revision=_source(lib,book_id,voice,md5,expected_revision)
        # Validate ALL requested chapter identities before any package assembly,
        # including the suffix that may have to be requested in the next ZIP.
        for ci,digest,ids in chapters:
            cm=(meta.get("chapters") or {}).get(str(ci)) or {}
            if cm.get("md5")!=digest or not cm.get("sentences"):
                raise v1.TransferError("源章节正文或分句已变化，请重新加载")
    path=pool_corpus.root()/"pool.sqlite3"
    if not path.is_file():
        raise FileNotFoundError("共享语料池不存在")
    doc=dict(protocol=FORMAT,book_id=book_id,book_md5=md5,revision=revision,variant=voice,
             chapters=[],assets={},packs={})
    selected=[]
    assets,packs=doc["assets"],doc["packs"]
    # Conservative incremental JSON/central-directory budget. The final exact
    # ZIP and JSON lengths are checked as well; never advertise oversize files.
    meta_est=2048
    stop=False
    with zipfile.ZipFile(file,"w",compression=zipfile.ZIP_STORED,allowZip64=False) as z:
        for ci,digest,ids in chapters:
            chapter=dict(chapter=ci,chapter_md5=digest,chunks=[])
            choice=dict(chapter=ci,md5=digest,chunks=[])
            with lib._POOL_AUDIO_READ_LOCK:
                current,_=_source(lib,book_id,voice,md5,revision)
                cm=(current.get("chapters") or {}).get(str(ci)) or {}
                if cm.get("md5")!=digest or not cm.get("sentences"):
                    raise v1.TransferError("源章节正文已变化")
                summary=lib._read_summary(book_id,voice,ci)
                candidates={i:(item,first,count) for i,item,first,count in lib._chunk_candidates(cm,summary)}
                with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=20)) as db:
                    db.row_factory=sqlite3.Row;db.execute("BEGIN")
                    for i in ids:
                        if i not in candidates:
                            raise v1.TransferError("选中的源语料块尚未发布或已更新")
                        item,first,count=candidates[i]
                        public,aa,pp=_chunk(lib,db,book_id,voice,ci,cm,i,item,first,count,assets,packs)
                        extra_meta=len(v1.dumps(public))+len(v1.dumps(aa))+len(v1.dumps(pp))+128
                        predicted_meta=meta_est+extra_meta
                        new_packs=len(packs)+len(pp)
                        # Each entry's local & central ZIP header is <256B
                        # (fixed 74-byte pack name). Current offset includes
                        # existing local headers; this deliberately overcounts.
                        est=file.tell()+sum(p["bytes"]+256 for p in pp.values())+new_packs*256+predicted_meta+1024
                        fits=(predicted_meta<=MAX_META and new_packs<=MAX_PACKS and est<=MAX_BYTES)
                        if not fits or ((selected or choice["chunks"]) and est>TARGET_BYTES):
                            if not selected and not choice["chunks"]:
                                raise v1.TransferError("单个语料块超过大包上限，无法安全直接下载")
                            stop=True;break
                        got=set()
                        for row in _rows(db,"packs","id,blob",pp):
                            pk,b=row
                            if pk not in pp or pk in got or len(b)!=pp[pk]["bytes"] or v1.digest(b)!=pk:
                                raise v1.TransferError("源压缩包 SHA256 校验失败")
                            z.writestr(_zip_info("packs/"+pk+".bin"),b);got.add(pk)
                        if got!=set(pp):
                            raise v1.TransferError("源压缩包缺失")
                        chapter["chunks"].append(public);choice["chunks"].append(i)
                        assets.update(aa);packs.update(pp);meta_est=predicted_meta
            if choice["chunks"]:
                selected.append(choice);doc["chapters"].append(chapter)
            if stop:break
        if not selected:
            raise v1.TransferError("没有可直接传输的语料块")
        # Recheck exact book version before signing package. Source audio may
        # later change/delete; the independently verified snapshot is immutable.
        with lib._POOL_AUDIO_READ_LOCK:
            _source(lib,book_id,voice,md5,revision)
        raw=v1.dumps(doc)
        if len(raw)>MAX_META:
            raise v1.TransferError("大包索引超过上限")
        z.writestr(_zip_info("manifest.json"),raw)
    size=file.tell()
    if not 0<size<=MAX_BYTES:
        raise v1.TransferError("大包超过实际字节上限")
    file.seek(0)
    sha=hashlib.sha256()
    for block in iter(lambda:file.read(STREAM_BYTES),b""):
        sha.update(block)
    file.seek(0)
    return dict(protocol=FORMAT,book_id=book_id,book_md5=md5,revision=revision,variant=voice,
                selected=selected,bytes=size,sha256=sha.hexdigest())


@dataclass
class _Package:
    token: str
    file: object
    public: dict
    expires: float
    readers: int=0
    retired: bool=False
    lock: threading.Lock=field(default_factory=threading.Lock)


def range_headers(size,sha,header=None,if_range=None):
    etag='"'+sha+'"'
    start,end=0,size-1
    status=200
    if header and (not if_range or if_range==etag):
        match=re.fullmatch(r"bytes=(\d*)-(\d*)",header.strip())
        if not match or not any(match.groups()):
            raise BadRange(size)
        a,b=match.groups()
        # Long digit headers can't be used to force arbitrary integer parsing.
        if len(a)>20 or len(b)>20:
            raise BadRange(size)
        if a:
            start=int(a);end=min(int(b),size-1) if b else size-1
        else:
            n=int(b)
            if n<=0:raise BadRange(size)
            start=max(0,size-n)
        if start>=size or start>end:
            raise BadRange(size)
        status=206
    headers={"Cache-Control":"no-store","Accept-Ranges":"bytes","ETag":etag,
             "X-Pool-Package-SHA256":sha,"Content-Length":str(end-start+1)}
    if status==206:
        headers["Content-Range"]=f"bytes {start}-{end}/{size}"
    return status,headers,start,end


class FileLease:
    def __init__(self,store,package,start,end,status,headers):
        self.store=store;self.package=package
        self.start=start;self.end=end;self.status=status;self.headers=headers
        self.closed=False

    def close(self):
        with self.store.lock:
            if self.closed:return
            self.closed=True
            self.package.readers-=1
            if not self.package.retired:
                self.package.expires=self.store.clock()+self.store.ttl
            self.store._reap_locked();self.store._schedule_locked()

    def chunks(self):
        pos=self.start
        try:
            while pos<=self.end:
                n=min(STREAM_BYTES,self.end-pos+1)
                with self.package.lock:
                    self.package.file.seek(pos)
                    data=self.package.file.read(n)
                if len(data)!=n:
                    raise OSError("temporary package was truncated")
                pos+=len(data)
                yield data
        finally:self.close()


class PackageStore:
    """Process-lifetime bounded transient storage; no stale cache directory."""
    def __init__(self,*,slots=MAX_PACKAGES,ttl=TTL,clock=time.monotonic):
        self.slots=slots;self.ttl=ttl;self.clock=clock
        self.lock=threading.Lock();self.packages={};self.building=0;self.timer=None

    def _reap_locked(self):
        now=self.clock()
        for token,p in list(self.packages.items()):
            if (p.retired or p.expires<=now) and not p.readers:
                p.file.close()
                del self.packages[token]

    def _schedule_locked(self):
        if self.timer:self.timer.cancel();self.timer=None
        expires=[p.expires for p in self.packages.values() if not p.readers and not p.retired]
        if expires:
            self.timer=threading.Timer(max(.05,min(expires)-self.clock()),self._reap)
            self.timer.daemon=True;self.timer.start()

    def _reap(self):
        with self.lock:self._reap_locked();self._schedule_locked()

    def prepare(self,lib,book_id,payload):
        _request(payload)
        with self.lock:
            self._reap_locked()
            if self.building+len(self.packages)>=self.slots:
                raise PackageBusy("源服务大包暂存已满，请稍后重试")
            if shutil.disk_usage(tempfile.gettempdir()).free<self.slots*MAX_BYTES+256*1024*1024:
                raise PackageBusy("源服务暂存磁盘空间不足，请释放空间后重试")
            self.building+=1
        file=None
        try:
            # TemporaryFile is anonymous/unlinked on POSIX and delete-on-close
            # on Windows; a process crash cannot leave permanent corpus copies.
            file=tempfile.TemporaryFile(mode="w+b")
            result=export_file(lib,book_id,payload,file)
            token=secrets.token_urlsafe(32)
            with self.lock:
                self.packages[token]=_Package(token,file,dict(result),self.clock()+self.ttl)
                file=None
                self._schedule_locked()
            return dict(result,package_id=token,expires_in=self.ttl)
        finally:
            if file is not None:file.close()
            with self.lock:self.building-=1

    def _get_locked(self,book_id,token):
        if not isinstance(token,str) or not _TOKEN.fullmatch(token):
            raise PackageMissing("语料包不存在")
        p=self.packages.get(token)
        if p is None:
            raise PackageExpired("语料包已过期，请重新准备")
        if p.public["book_id"]!=book_id:
            raise PackageMissing("语料包不属于此书")
        if p.retired or (p.expires<=self.clock() and not p.readers):
            raise PackageExpired("语料包已过期，请重新准备")
        return p

    def lease(self,book_id,token,range_header=None,if_range=None):
        with self.lock:
            self._reap_locked()
            p=self._get_locked(book_id,token)
            if p.readers>=2:
                raise PackageBusy("同一大包已有并发读取，请稍后重试")
            status,headers,start,end=range_headers(p.public["bytes"],p.public["sha256"],range_header,if_range)
            p.readers+=1
            p.expires=self.clock()+self.ttl
            self._schedule_locked()
            return FileLease(self,p,start,end,status,headers)

    def release(self,book_id,token):
        with self.lock:
            self._reap_locked()
            try:p=self._get_locked(book_id,token)
            except PackageExpired:return {"released":True}
            p.retired=True
            self._reap_locked();self._schedule_locked()
            return {"released":True}


store=PackageStore()
