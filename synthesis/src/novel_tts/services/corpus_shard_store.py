"""TEMP-only experiment: immutable SQLite corpus shards and a locator index.

Nothing in the production Reader/TTS imports this module. Its constructor
refuses a project/user data path. SQLite files received from another process
are always treated as untrusted read-only data, never ATTACH'ed to the index.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import threading
import time
import uuid

from . import corpus_transfer as tr
from . import corpus_shard_proof as signed

PROTOCOL="reader-pool-shard-v1"
LOCAL_COMPACTION="reader-pool-shard-compaction-v1"
APPLICATION_ID=0x45534231
USER_VERSION=1
PAGE_SIZE=4096
MAX_FILE=128*1024*1024
MAX_META=16*1024*1024
MAX_PACKS=4096
MAX_CHAPTERS=64
MAX_CHUNKS=512
IO_BLOCK=1024*1024
PACKS_SQL="CREATE TABLE packs(id TEXT PRIMARY KEY,blob BLOB NOT NULL,rate INTEGER NOT NULL,count INTEGER NOT NULL,format TEXT NOT NULL,bitrate INTEGER NOT NULL,bytes INTEGER NOT NULL)"
MANIFEST_SQL="CREATE TABLE manifest(doc BLOB NOT NULL)"
PACK_COLS="id,rate,count,format,bitrate,bytes"
ASSET_COLS=",".join(tr._ASSET_FIELDS)
HEX32=re.compile(r"[0-9a-f]{32}")
TOKEN=re.compile(r"[0-9a-f]{32}")
SOURCE_TABLES={"packs","manifest","sqlite_master","sqlite_schema"}
CENTRAL_SCHEMA="""
CREATE TABLE IF NOT EXISTS shards(id TEXT PRIMARY KEY,size INTEGER NOT NULL,dev INTEGER NOT NULL,ino INTEGER NOT NULL,mtime INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS packs(id TEXT PRIMARY KEY,shard TEXT NOT NULL REFERENCES shards(id),rate INTEGER NOT NULL,count INTEGER NOT NULL,format TEXT NOT NULL,bitrate INTEGER NOT NULL,bytes INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS packs_shard ON packs(shard,id);
CREATE INDEX IF NOT EXISTS packs_bytes ON packs(bytes);
CREATE TABLE IF NOT EXISTS assets(id TEXT PRIMARY KEY,pack TEXT NOT NULL REFERENCES packs(id),start INTEGER NOT NULL,count INTEGER NOT NULL,raw_hash TEXT NOT NULL,decoded_hash TEXT NOT NULL,partial_hash TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS assets_pack_id ON assets(pack,id);
CREATE INDEX IF NOT EXISTS asset_raw ON assets(raw_hash,count);
CREATE INDEX IF NOT EXISTS asset_decoded ON assets(decoded_hash,count);
CREATE INDEX IF NOT EXISTS asset_partial ON assets(partial_hash,count);
CREATE TABLE IF NOT EXISTS imported_asset_proof(asset TEXT PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE,pack TEXT NOT NULL,source_decoded_hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS owners(id TEXT PRIMARY KEY,scope TEXT NOT NULL,book_md5 TEXT NOT NULL,revision TEXT NOT NULL,variant TEXT NOT NULL,chapter INTEGER NOT NULL,chunk INTEGER NOT NULL,source_book_id TEXT NOT NULL,chapter_md5 TEXT NOT NULL,body TEXT NOT NULL,UNIQUE(scope,book_md5,revision,variant,chapter,chunk));
CREATE TABLE IF NOT EXISTS refs(owner TEXT NOT NULL REFERENCES owners(id) ON DELETE CASCADE,position INTEGER NOT NULL,asset TEXT NOT NULL REFERENCES assets(id),PRIMARY KEY(owner,position));
CREATE INDEX IF NOT EXISTS refs_asset ON refs(asset);
CREATE TABLE IF NOT EXISTS reservations(token TEXT PRIMARY KEY,scope TEXT NOT NULL,contract TEXT NOT NULL,catalog TEXT NOT NULL,created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS reservation_packs(token TEXT NOT NULL REFERENCES reservations(token) ON DELETE CASCADE,pack TEXT NOT NULL,needed INTEGER NOT NULL,PRIMARY KEY(token,pack));
CREATE INDEX IF NOT EXISTS reservation_by_pack ON reservation_packs(pack,token);
CREATE TABLE IF NOT EXISTS claims(pack TEXT PRIMARY KEY,token TEXT NOT NULL REFERENCES reservations(token) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS journal_files(op TEXT PRIMARY KEY,token TEXT,kind TEXT NOT NULL,sha TEXT NOT NULL,size INTEGER NOT NULL,dev INTEGER NOT NULL,ino INTEGER NOT NULL,mtime INTEGER NOT NULL,phase TEXT NOT NULL,created REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS journal_token ON journal_files(token) WHERE token IS NOT NULL;
CREATE TABLE IF NOT EXISTS retired_shards(id TEXT PRIMARY KEY,size INTEGER NOT NULL,dev INTEGER NOT NULL,ino INTEGER NOT NULL,mtime INTEGER NOT NULL);
"""


class ShardError(ValueError):pass
class ShardDeferred(ShardError):pass
class ReservationBusy(ShardError):pass
class ReprepareRequired(ShardError):
    def __init__(self,known):
        self.known=tuple(sorted(known))
        super().__init__("源分片缺包清单与本地已核验状态不符；必须用精确known_packs重新准备")


def _require(condition,message):
    if not condition:raise ShardError(message)


def _json(raw):
    def pairs(rows):
        result={}
        for key,value in rows:
            if key in result:raise ShardError("JSON含重复键")
            result[key]=value
        return result
    try:return json.loads(raw,object_pairs_hook=pairs)
    except (ValueError,TypeError,RecursionError,UnicodeError) as exc:
        raise ShardError("语料清单JSON无效") from exc


def _md5(value):
    _require(isinstance(value,str) and HEX32.fullmatch(value),"无效正文MD5")
    return value


def _short(value,label,allow_empty=False):
    _require(isinstance(value,str) and (allow_empty or bool(value)) and len(value)<=512,label)
    return value


def _allowed(check):
    if check is not None and not check():raise ShardDeferred("已暂停或取消，未接入新的语料事务")


def _pack(p):
    try:
        _require(isinstance(p,dict) and set(p)==set(tr._PACK_FIELDS),"压缩包元数据字段不符")
        return tr._pack_dict(p)
    except (KeyError,TypeError,tr.TransferError) as exc:raise ShardError("压缩包元数据错误") from exc


def _asset(a):
    try:
        _require(isinstance(a,dict) and set(a)==set(tr._ASSET_FIELDS),"语料元数据字段不符")
        return tr._asset_dict(a)
    except (KeyError,TypeError,tr.TransferError) as exc:raise ShardError("语料元数据错误") from exc


def _sha(value):
    try:return tr._sha(value)
    except tr.TransferError as exc:raise ShardError("无效SHA256") from exc


def _integer(value,label,low=0,high=1_000_000_000):
    _require(type(value) is int and low<=value<=high,label)
    return value


def selection_contract(scope,book_id,book_md5,revision,variant,plans):
    """plans: remote chapter -> {'md5','local_chapter','expected':{chunk:row}}."""
    _short(scope,"无效本地书作用域");_short(book_id,"无效源书ID");_md5(book_md5)
    _short(revision,"无效修订",True);_short(variant,"无效音色")
    _require(isinstance(plans,dict) and 0<len(plans)<=MAX_CHAPTERS,"章节选择超限")
    chapters=[];targets=set();n=0
    for remote,item in plans.items():
        _integer(remote,"无效远端章号")
        local=_integer(item["local_chapter"],"无效本地章号")
        md5=_md5(item["md5"]);expected=item["expected"]
        _require(isinstance(expected,dict) and expected,"空分块选择")
        chunks=[]
        for ix,row in expected.items():
            _integer(ix,"无效分块")
            _require((local,ix) not in targets,"本地分块重复")
            targets.add((local,ix))
            first=_integer(row["first"],"无效句子位置")
            count=_integer(row["count"],"无效句子数量",1)
            chunks.append(dict(index=ix,first=first,count=count))
        n+=len(chunks);chapters.append(dict(remote=remote,local=local,md5=md5,chunks=sorted(chunks,key=lambda x:x["index"])))
    _require(n<=MAX_CHUNKS,"分块选择超限")
    return dict(scope=scope,book_id=book_id,book_md5=book_md5,revision=revision,variant=variant,chapters=sorted(chapters,key=lambda x:x["remote"]))


def _expected_catalog(catalog):
    if isinstance(catalog,dict):
        result={}
        for pk,meta in catalog.items():
            _sha(pk);p=_pack(meta);_require(p["id"]==pk,"目录SHA与元数据不符");result[pk]=p
    else:
        _require(isinstance(catalog,(list,tuple)),"压缩包目录无效")
        result={}
        for pk in catalog:
            _sha(pk);_require(pk not in result,"压缩包目录重复");result[pk]=None
    _require(0<len(result)<=MAX_PACKS,"压缩包目录超限")
    return result


def _stat(path):
    s=Path(path).lstat()
    _require(stat.S_ISREG(s.st_mode),"拒绝非普通文件或符号链接")
    return (s.st_size,s.st_dev,s.st_ino,s.st_mtime_ns)


def _file_hash(path,allowed=None):
    h=hashlib.sha256()
    with Path(path).open("rb") as f:
        while True:
            _allowed(allowed);b=f.read(IO_BLOCK)
            if not b:break
            h.update(b)
    return h.hexdigest()


def _fsync_dir(path):
    fd=os.open(path,os.O_RDONLY)
    try:os.fsync(fd)
    finally:os.close(fd)


def _normalize_sql(sql):
    return re.sub(r"\s+","",sql or "").rstrip(";").lower()


def _authorizer(op,arg1,arg2,_db,_source):
    if op==sqlite3.SQLITE_SELECT:return sqlite3.SQLITE_OK
    if op==sqlite3.SQLITE_READ and arg1 in SOURCE_TABLES:return sqlite3.SQLITE_OK
    if op==sqlite3.SQLITE_PRAGMA and arg1 in {"application_id","user_version","page_size","page_count","quick_check","integrity_check","journal_mode"} and arg2 is None:
        return sqlite3.SQLITE_OK
    if op==sqlite3.SQLITE_FUNCTION and str(arg2).lower() in {"length","typeof","count"}:return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


@contextmanager
def _readonly(path,*,deep=False,allowed=None):
    """Fixed queries on whitelisted rollback-journal SQLite schema only."""
    path=Path(path);size,dev,ino,mtime=_stat(path)
    _require(0<size<=MAX_FILE and size%PAGE_SIZE==0,"分片容量/页边界不符")
    with path.open("rb") as f:header=f.read(100)
    _require(len(header)==100 and header[:16]==b"SQLite format 3\0" and int.from_bytes(header[16:18],"big")==PAGE_SIZE and header[18:20]==b"\1\1","拒绝非标准DELETE SQLite文件")
    for suffix in ("-wal","-shm","-journal"):
        _require(not os.path.lexists(path.with_name(path.name+suffix)),"拒绝SQLite旁路文件")
    db=None
    try:
        db=sqlite3.connect(path.resolve().as_uri()+"?mode=ro&immutable=1",uri=True,timeout=1)
        db.row_factory=sqlite3.Row
        db.enable_load_extension(False)
        db.execute("PRAGMA trusted_schema=OFF")
        _require(db.execute("PRAGMA trusted_schema").fetchone()[0]==0,"本机SQLite不支持trusted_schema隔离")
        db.execute("PRAGMA query_only=ON")
        if hasattr(db,"setlimit"):
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH,MAX_FILE)
            db.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH,16384)
            db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN,64)
            db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED,0)
        deadline=time.monotonic()+30
        db.set_progress_handler(lambda: int(time.monotonic()>deadline or (allowed is not None and not allowed())),10000)
        db.set_authorizer(_authorizer)
        for sql,value in (("PRAGMA application_id",APPLICATION_ID),("PRAGMA user_version",USER_VERSION),("PRAGMA page_size",PAGE_SIZE),("PRAGMA page_count",size//PAGE_SIZE),("PRAGMA journal_mode","delete")):
            _require(db.execute(sql).fetchone()[0]==value,"分片SQLite版本、页或应用标识不符")
        schema=[tuple(r) for r in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name")]
        expected=[("index","sqlite_autoindex_packs_1","packs",None),
                  ("table","manifest","manifest",MANIFEST_SQL),("table","packs","packs",PACKS_SQL)]
        _require(len(schema)==len(expected),"分片含未授权的表、触发器、索引或视图")
        for row,want in zip(schema,expected):
            _require(row[:3]==want[:3] and _normalize_sql(row[3])==_normalize_sql(want[3]),"分片SQLite schema不属于白名单")
        if deep:
            _require([r[0] for r in db.execute("PRAGMA quick_check")]==["ok"],"分片SQLite完整性失败")
        _require(_stat(path)==(size,dev,ino,mtime),"核验过程中分片变化")
        yield db
        _require(_stat(path)==(size,dev,ino,mtime),"读取过程中分片变化")
    except sqlite3.Error as exc:
        if allowed is not None and not allowed():raise ShardDeferred("分片核验已暂停/取消") from exc
        raise ShardError("分片SQLite只读安全核验失败") from exc
    finally:
        if db is not None:db.close()


def _blob_check(db,rowid,pk,size,*,return_bytes=False,allowed=None):
    h=hashlib.sha256();parts=[];n=0
    if hasattr(db,"blobopen"):
        with db.blobopen("packs","blob",int(rowid),readonly=True) as fp:
            _require(len(fp)==size,"SQLite BLOB长度不符")
            while True:
                _allowed(allowed);b=fp.read(IO_BLOCK)
                if not b:break
                h.update(b);n+=len(b)
                if return_bytes:parts.append(b)
    else:
        b=db.execute("SELECT blob FROM packs WHERE rowid=?",(int(rowid),)).fetchone()[0]
        _require(isinstance(b,bytes) and len(b)==size,"SQLite BLOB长度不符")
        h.update(b);n=len(b)
        if return_bytes:parts.append(b)
    _require(n==size and h.hexdigest()==pk,"原压缩BLOB SHA256不符")
    return b"".join(parts) if return_bytes else None


def _rows_check(db,expected,allowed=None,*,verify_blobs=True):
    seen={}
    for row in db.execute("SELECT rowid,id,rate,count,format,bitrate,bytes,length(blob),typeof(blob) FROM packs ORDER BY rowid"):
        _allowed(allowed);rowid,pk,rate,count,fmt,bitrate,n,actual,typ=tuple(row)
        _require(pk in expected and pk not in seen,"分片压缩行未知/重复")
        p=expected[pk];want=(p["rate"],p["count"],p["format"],p["bitrate"],p["bytes"])
        _require((rate,count,fmt,bitrate,n)==want and actual==n and typ=="blob","分片压缩行元数据不符")
        if verify_blobs:_blob_check(db,rowid,pk,n,allowed=allowed)
        seen[pk]=rowid
    _require(set(seen)==set(expected),"分片缺少已选择压缩行")
    return seen


def _load_doc(db,*,manifest_sha256=None):
    rows=list(db.execute("SELECT rowid,length(doc),typeof(doc) FROM manifest"))
    _require(len(rows)==1 and rows[0][2]=="blob" and 0<rows[0][1]<=MAX_META,"分片清单大小/数量错误")
    raw=db.execute("SELECT doc FROM manifest WHERE rowid=?",(rows[0][0],)).fetchone()[0]
    if manifest_sha256 is not None:
        _require(isinstance(raw,bytes) and tr.digest(raw)==manifest_sha256,"签名清单SHA不符")
    doc=_json(raw);_require(isinstance(doc,dict),"分片清单结构不符")
    return doc


def _validate_doc(doc,contract,catalog,missing):
    try:
        _require(set(doc)=={"protocol","book_id","book_md5","revision","variant","chapters","assets","packs","missing"},"分片清单字段错误")
        _require((doc["protocol"],doc["book_id"],doc["book_md5"],doc["revision"],doc["variant"])==(PROTOCOL,contract["book_id"],contract["book_md5"],contract["revision"],contract["variant"]),"书、修订、音色或协议不同")
        _require(isinstance(doc["assets"],dict) and isinstance(doc["packs"],dict),"语料目录类型不符")
        packs={pk:_pack(p) for pk,p in doc["packs"].items()}
        _require(set(packs)==set(catalog) and all(pk==p["id"] and (catalog[pk] is None or catalog[pk]==p) for pk,p in packs.items()),"源压缩包目录变化")
        assets={aid:_asset(a) for aid,a in doc["assets"].items()}
        _require(all(aid==a["id"] for aid,a in assets.items()),"源asset ID不符")
        _require(doc["missing"]==sorted(missing),"分片缺包列表不是本次精确预约")
        plans={c["remote"]:c for c in contract["chapters"]}
        used_a=set();used_p=set();seen=set();parsed=[]
        _require(isinstance(doc["chapters"],list) and len(doc["chapters"])==len(plans),"章数不符")
        for chapter in doc["chapters"]:
            _require(set(chapter)=={"chapter","chapter_md5","chunks"},"分片章节字段不符")
            remote=chapter["chapter"];_integer(remote,"源章号无效")
            _require(remote in plans and remote not in seen,"未知或重复源章")
            seen.add(remote);plan=plans[remote]
            _require(chapter["chapter_md5"]==plan["md5"],"章节MD5变化")
            expected={c["index"]:c for c in plan["chunks"]};chunks=chapter["chunks"]
            _require(isinstance(chunks,list) and len(chunks)==len(expected),"接受分块数量不符")
            aa,pp=tr._validate_chunks(chunks,assets,packs,remote,contract["variant"],expected,max_chunks=MAX_CHUNKS)
            _require({m["chunk"] for m in chunks}==set(expected),"接受分块缺失")
            used_a.update(aa);used_p.update(pp)
            parsed.append((plan,chunks))
        _require(seen==set(plans) and used_a==set(assets) and used_p==set(packs),"分片含无关/缺失资产")
        return packs,assets,parsed
    except (KeyError,TypeError,AttributeError,OverflowError,tr.TransferError) as exc:raise ShardError("分片源身份或句位证明不符") from exc


@dataclass(frozen=True)
class Reservation:
    token:str
    known:tuple
    missing:tuple


@dataclass(frozen=True)
class Staged:
    op:str
    token:str
    sha:str
    size:int


@dataclass
class _AdoptedGuard:
    fd:int
    stamp:tuple
    receipt:bytes|None
    trusted:bool
    key:bytes|None=None


def _stamp_stat(st):
    return (st.st_size,st.st_dev,st.st_ino,st.st_mtime_ns,st.st_ctime_ns)


def _stamp_path(path):
    st=Path(path).lstat();_require(stat.S_ISREG(st.st_mode),"拒绝非普通暂存")
    return _stamp_stat(st)


def _bind_proof(receipt,key,contract,catalog,claimed,sha,size):
    try:p=signed.verify_receipt(receipt,key)
    except (ValueError,TypeError,KeyError) as exc:raise ShardError("分片源验证证明签名或身份不符") from exc
    _require((p["sha256"],p["bytes"],p["book_id"],p["book_md5"],p["revision"],p["variant"])==
             (sha,size,contract["book_id"],contract["book_md5"],contract["revision"],contract["variant"]),"证明未绑定当前书、分片或字节数")
    _require(p["pack_ids"]==sorted(catalog) and p["missing"]==sorted(claimed),"证明缺包目录与预约不符")
    wanted={c["remote"]:(c["md5"],sorted(x["index"] for x in c["chunks"])) for c in contract["chapters"]}
    seen={}
    try:
        for c in p["selected"]:
            remote=c["chapter"]
            _require(type(remote) is int and remote not in seen and isinstance(c["chunks"],list)
                     and all(type(i) is int for i in c["chunks"]),"签名章块目录无效")
            seen[remote]=(c["md5"],sorted(c["chunks"]))
    except (KeyError,TypeError) as exc:raise ShardError("签名章块目录错误") from exc
    _require(seen==wanted,"签名选章/分块与本地预约不符")
    return p


class ExperimentalShardStore:
    """Isolated, persistent, crash-recoverable metadata index and shard files."""
    MARKER=PROTOCOL
    SCHEMA=CENTRAL_SCHEMA

    def __init__(self,root,*,trusted_proof_key=None):
        if trusted_proof_key is not None:signed.validate_key(trusted_proof_key)
        self._trusted_proof_key=trusted_proof_key;self._adopted={}
        self.root=Path(root).expanduser().resolve()
        self._assert_root(self.root)
        self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
        marker=self.root/".ebook-shard-experiment"
        if not marker.exists():
            _require(not any(self.root.iterdir()),"实验目录不空，拒绝接管")
            with marker.open("x",encoding="utf8") as f:f.write(self.MARKER);f.flush();os.fsync(f.fileno())
        _require(marker.read_text()==self.MARKER and marker.is_file() and not marker.is_symlink(),"实验目录标识不符")
        self.incoming=self.root/"incoming";self.shards_dir=self.root/"shards"
        self.incoming.mkdir(mode=0o700,exist_ok=True);self.shards_dir.mkdir(mode=0o700,exist_ok=True)
        _require(not self.incoming.is_symlink() and not self.shards_dir.is_symlink(),"拒绝符号链接目录")
        self.path=self.root/"index.sqlite3";self.lock_path=self.root/"index.lock"
        _require(not self.path.is_symlink() and not self.lock_path.is_symlink(),"拒绝符号链接索引")
        self._mutex=threading.RLock();self._closed=False;self._active=set()
        self.db=sqlite3.connect(self.path,timeout=30,isolation_level=None,check_same_thread=False)
        self.db.row_factory=sqlite3.Row
        with self._locked() as db:
            db.execute("PRAGMA journal_mode=WAL");db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA foreign_keys=ON");db.execute("PRAGMA cache_size=-262144")
            db.execute("PRAGMA wal_autocheckpoint=24576")
            db.executescript(self.SCHEMA)

    def _assert_root(self,root):
        temp=Path(tempfile.gettempdir()).resolve()
        _require(root!=temp and root.is_relative_to(temp),"实验存储只允许系统TEMP独立目录")

    def _assert_adopt_source(self,source):
        temp=Path(tempfile.gettempdir()).resolve()
        _require(source.is_relative_to(temp) and not source.is_relative_to(self.root),"只接收隔离传输TEMP文件")

    @contextmanager
    def _locked(self):
        with self._mutex:
            _require(not self._closed,"实验索引已关闭")
            with self.lock_path.open("a+b") as f:
                fcntl.flock(f,fcntl.LOCK_EX)
                try:yield self.db
                finally:fcntl.flock(f,fcntl.LOCK_UN)

    @staticmethod
    @contextmanager
    def _tx(db):
        db.execute("BEGIN IMMEDIATE")
        try:yield;db.commit()
        except BaseException:db.rollback();raise

    def close(self):
        with self._mutex:
            if self._closed:return
            _require(not self._active,"仍有网络暂存任务，请先等待")
            # A reopened store cannot trust a previously streamed inode's
            # live lock; it will use strict disk verification on retry.
            for held in self._adopted.values():os.close(held.fd)
            self._adopted.clear()
            self.db.close();self._closed=True

    def _stage_path(self,op):
        _require(isinstance(op,str) and TOKEN.fullmatch(op),"临时操作ID不符")
        return self.incoming/(op+".sqlite3.part")

    def _final_path(self,sha):return self.shards_dir/(_sha(sha)+".sqlite3")

    @staticmethod
    def _identity(row):
        return (row["size"],row["dev"],row["ino"],row["mtime"])

    def _shard_row(self,db,sha):
        r=db.execute("SELECT * FROM shards WHERE id=?",(sha,)).fetchone()
        _require(r is not None,"本机共享分片登记缺失")
        p=self._final_path(sha);_require(_stat(p)==self._identity(r),"本机共享分片身份变化")
        return p,r

    def _known(self,db,rows,allowed=None):
        """Verify exact reusable local compressed bytes, one RO connection/shard."""
        grouped={}
        for row in rows:
            grouped.setdefault(row["shard"],[]).append(row)
        for sha,items in grouped.items():
            path,_=self._shard_row(db,sha)
            with _readonly(path) as sd:
                for p in items:
                    _allowed(allowed)
                    row=sd.execute("SELECT rowid,id,rate,count,format,bitrate,bytes FROM packs WHERE id=?",(p["id"],)).fetchone()
                    want=tuple(p[k] for k in tr._PACK_FIELDS)
                    _require(row is not None and tuple(row)[1:]==want,"本机已知pack定位或元数据不符")
                    _blob_check(sd,row["rowid"],p["id"],p["bytes"],allowed=allowed)

    def reserve(self,contract,catalog,*,source_missing=None,allowed=None):
        catalog=_expected_catalog(catalog);_allowed(allowed)
        # Round-trip normalize caller's already trusted local selection.
        plans={c["remote"]:dict(md5=c["md5"],local_chapter=c["local"],expected={r["index"]:r for r in c["chunks"]}) for c in contract["chapters"]}
        contract=selection_contract(contract["scope"],contract["book_id"],contract["book_md5"],contract["revision"],contract["variant"],plans)
        with self._locked() as db:
            known={}
            for r in tr._existing_rows(db,"packs","id,shard,rate,count,format,bitrate,bytes",catalog):
                row=dict(r);p={k:row[k] for k in tr._PACK_FIELDS}
                _require(catalog[p["id"]] is None or catalog[p["id"]]==p,"本机同SHA元数据冲突")
                known[p["id"]]=row
            self._known(db,known.values(),allowed)
            missing=set(catalog)-set(known)
            if source_missing is not None:
                _require(isinstance(source_missing,(tuple,list)),"源缺包列表格式无效")
                if list(source_missing)!=sorted(missing):raise ReprepareRequired(known)
            for pk in missing:
                if db.execute("SELECT 1 FROM claims WHERE pack=?",(pk,)).fetchone():
                    raise ReservationBusy("其他下载正在预约同一缺包；等待其完成后重新准备")
            token=uuid.uuid4().hex
            with self._tx(db):
                # File lock serializes prototype instances; PK claims also
                # makes an accidental duplicate reservation fail atomically.
                db.execute("INSERT INTO reservations VALUES(?,?,?,?,?)",(token,contract["scope"],tr.dumps(contract).decode(),tr.dumps(catalog).decode(),time.time()))
                db.executemany("INSERT INTO reservation_packs VALUES(?,?,?)",((token,pk,int(pk in missing)) for pk in catalog))
                db.executemany("INSERT INTO claims VALUES(?,?)",((pk,token) for pk in missing))
            return Reservation(token,tuple(sorted(known)),tuple(sorted(missing)))

    def stage(self,reservation,stream,sha,size,*,allowed=None):
        """Stream directly once to an owned file, hash before any SQLite use."""
        token=reservation.token;sha=_sha(sha);_integer(size,"文件大小超限",1,MAX_FILE)
        _require(size%PAGE_SIZE==0,"SQLite大小不是完整页")
        op=uuid.uuid4().hex;path=self._stage_path(op);fd=None
        with self._locked() as db:
            _require(db.execute("SELECT 1 FROM reservations WHERE token=?",(token,)).fetchone() is not None,"预约已失效")
            _require(db.execute("SELECT 1 FROM journal_files WHERE token=?",(token,)).fetchone() is None,"预约已有暂存文件，先继续或恢复")
            fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,"O_NOFOLLOW",0),0o600)
            try:
                fcntl.flock(fd,fcntl.LOCK_EX)
                st=os.fstat(fd)
                db.execute("INSERT INTO journal_files VALUES(?,?,?,?,?,?,?,?,?,?)",(op,token,"ingest",sha,size,st.st_dev,st.st_ino,st.st_mtime_ns,"receiving",time.time()))
                self._active.add(op)
            except BaseException:
                os.close(fd);fd=None;path.unlink();raise
        try:
            with os.fdopen(fd,"wb") as f:
                fd=None;h=hashlib.sha256();n=0
                while n<size:
                    _allowed(allowed);block=stream.read(min(IO_BLOCK,size-n))
                    _require(isinstance(block,bytes) and block,"分片流提前中断")
                    _require(n+len(block)<=size,"分片流超过已声明长度")
                    _require(f.write(block)==len(block),"分片暂存短写")
                    h.update(block);n+=len(block)
                _allowed(allowed)
                _require(not stream.read(1) and h.hexdigest()==sha,"分片字节数/SHA不符")
                f.flush();os.fsync(f.fileno());os.fchmod(f.fileno(),0o400)
                st=os.fstat(f.fileno());_fsync_dir(self.incoming)
                with self._locked() as db:
                    db.execute("UPDATE journal_files SET phase='ready',mtime=? WHERE op=?",(st.st_mtime_ns,op))
            return Staged(op,token,sha,size)
        except BaseException:
            if fd is not None:os.close(fd)
            with self._locked() as db:
                row=db.execute("SELECT * FROM journal_files WHERE op=?",(op,)).fetchone()
                if row is not None:
                    self._cleanup_stage(row,partial=True)
                    db.execute("DELETE FROM journal_files WHERE op=?",(op,))
            raise
        finally:
            with self._mutex:self._active.discard(op)


    def adopt(self,reservation,source,sha,size,*,allowed=None):
        """Claim one already streamed TEMP file by exclusive hardlink, no copy.

        The transport retains ownership of its original name and may unlink
        it after import. Only our private staged name enters the journal.
        """
        _allowed(allowed);sha=_sha(sha);_integer(size,"文件大小超限",1,MAX_FILE)
        _require(size%PAGE_SIZE==0,"SQLite大小不是完整页")
        source=Path(source)
        _require(not source.is_symlink(),"拒绝符号链接暂存源")
        source=source.resolve();self._assert_adopt_source(source)
        before=_stat(source);_require(before[0]==size,"传输文件长度变化")
        op=uuid.uuid4().hex;target=self._stage_path(op)
        with self._locked() as db:
            _require(db.execute("SELECT 1 FROM reservations WHERE token=?",(reservation.token,)).fetchone() is not None,"预约已失效")
            _require(db.execute("SELECT 1 FROM journal_files WHERE token=?",(reservation.token,)).fetchone() is None,"预约已有暂存")
            _allowed(allowed)
            os.link(source,target,follow_symlinks=False)
            try:
                _require(_stat(target)==before and _stat(source)==before,"建立暂存链接时源文件变化")
                os.chmod(target,0o400);size,dev,ino,mtime=_stat(target)
                _fsync_dir(self.incoming)
                db.execute("INSERT INTO journal_files VALUES(?,?,?,?,?,?,?,?,?,?)",(op,reservation.token,"ingest",sha,size,dev,ino,mtime,"ready",time.time()))
            except BaseException:
                if os.path.lexists(target) and _stat(target)[1:3]==before[1:3]:
                    target.unlink();_fsync_dir(self.incoming)
                raise
        return Staged(op,reservation.token,sha,size)

    def adopt_download(self,reservation,downloaded,*,allowed=None,trusted_proof_key=None):
        """Authenticate local streamed receipt, relay the same private flock.

        Only a valid out-of-band source HMAC and the live, verified transport
        handoff can enable reduced disk verification. Unauthenticated,
        unsigned or fd-less paths remain the original strict path.
        """
        _allowed(allowed)
        _require(not getattr(downloaded,"closed",True),"传输暂存已经关闭")
        source=Path(downloaded.path)
        sha=_sha(downloaded.sha256);size=_integer(downloaded.bytes,"文件大小超限",1,MAX_FILE)
        receipt=getattr(downloaded,"proof",None);fd=getattr(downloaded,"guard_fd",None)
        signature_present=isinstance(receipt,dict) and "proof" in receipt
        trusted_key=trusted_proof_key if trusted_proof_key is not None else self._trusted_proof_key
        if trusted_key is not None:signed.validate_key(trusted_key)
        with self._locked() as db:
            r=db.execute("SELECT * FROM reservations WHERE token=?",(reservation.token,)).fetchone()
            _require(r is not None,"预约已失效")
            contract=_json(r["contract"]);catalog=_json(r["catalog"])
            claimed={x[0] for x in db.execute("SELECT pack FROM claims WHERE token=?",(reservation.token,))}
            if trusted_key is not None and signature_present:
                _bind_proof(receipt,trusted_key,contract,catalog,claimed,sha,size)
            if fd is None:
                # No continuous verified same-inode guard. Even a correctly
                # signed receipt alone does not attest local disk bytes.
                pass
            else:
                from reader_app.pool_shard_transport import is_verified_download
                _require(is_verified_download(downloaded),"流式摘要回执非本机已验证下载，拒绝采用")
                _require(type(fd) is int and not source.is_symlink(),"拒绝非私有传输暂存")
                source=source.resolve();self._assert_adopt_source(source)
                guard=os.dup(fd);target=None;adopted=False
                try:
                    fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    before=_stamp_stat(os.fstat(guard))
                    _require(before==tuple(downloaded.stream_identity) and before==_stamp_path(source)
                             and before[0]==size and os.fstat(guard).st_nlink==1,"流式验证之后的文件身份变化")
                    _require(db.execute("SELECT 1 FROM journal_files WHERE token=?",(reservation.token,)).fetchone() is None,"预约已有暂存")
                    op=uuid.uuid4().hex;target=self._stage_path(op)
                    os.link(source,target,follow_symlinks=False)
                    # Hardlink and chmod legitimately change ctime, not the
                    # original inode, size or mtime. Hold the same flock
                    # acquired during the stream across these operations.
                    os.chmod(target,0o400);after=_stamp_stat(os.fstat(guard))
                    _require(after[:4]==before[:4] and _stamp_path(target)==after and _stamp_path(source)==after
                             and os.fstat(guard).st_nlink==2,"无拷贝采用时文件变化")
                    _fsync_dir(self.incoming)
                    size,dev,ino,mtime,ctime=after
                    trusted=trusted_key is not None and signature_present
                    db.execute("INSERT INTO journal_files VALUES(?,?,?,?,?,?,?,?,?,?)",(op,reservation.token,"ingest",sha,size,dev,ino,mtime,"ready",time.time()))
                    self._adopted[op]=_AdoptedGuard(guard,after,tr.dumps(receipt) if trusted else None,trusted,trusted_key if trusted else None)
                    adopted=True
                    return Staged(op,reservation.token,sha,size)
                finally:
                    if not adopted:
                        try:
                            if target is not None and os.path.lexists(target) and _stat(target)[1:3]==(os.fstat(guard).st_dev,os.fstat(guard).st_ino):
                                target.unlink();_fsync_dir(self.incoming)
                        finally:os.close(guard)
        return self.adopt(reservation,source,sha,size,allowed=allowed)

    def _release_adopted(self,op):
        held=self._adopted.pop(op,None)
        if held is not None:os.close(held.fd)

    def _cleanup_stage(self,row,*,partial=False,guard_fd=None):
        path=self._stage_path(row["op"])
        if not os.path.lexists(path):return
        size,dev,ino,mtime=_stat(path)
        _require((dev,ino)==(row["dev"],row["ino"]),"暂存文件身份变化，保留")
        _require(size<=row["size"] if partial else (size,mtime)==(row["size"],row["mtime"]),"暂存文件长度/时间变化，保留")
        if guard_fd is not None:
            fs=os.fstat(guard_fd)
            _require((fs.st_dev,fs.st_ino)==(dev,ino),"本机暂存锁身份不符")
            path.unlink();_fsync_dir(self.incoming)
        else:
            with path.open("rb") as f:
                try:fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:raise ReservationBusy("暂存仍在写入")
                path.unlink();_fsync_dir(self.incoming)

    def _promote(self,row):
        src=self._stage_path(row["op"]);target=self._final_path(row["sha"])
        _require(_stat(src)==self._identity(row),"暂存源身份变化")
        try:os.link(src,target,follow_symlinks=False)
        except FileExistsError:
            # Retry a crash immediately after linking the same verified inode.
            _require(_stat(target)==self._identity(row),"目标分片已存在且身份不符")
        _fsync_dir(self.shards_dir)
        return target

    @staticmethod
    def _fault(fault,point):
        if fault is not None:fault(point)

    def _cleanup_committed(self,db,row,guard_fd=None):
        row=db.execute("SELECT * FROM journal_files WHERE op=?",(row["op"],)).fetchone()
        if row is None:return
        _require(row["phase"] in {"committed_promoted","committed_metadata"},"暂存尚未提交")
        if row["phase"]=="committed_promoted":
            registered=db.execute("SELECT * FROM shards WHERE id=?",(row["sha"],)).fetchone()
            _require(registered is not None and self._identity(registered)==self._identity(row),"提交分片登记变化，保留暂存")
            target=self._final_path(row["sha"])
            if not os.path.lexists(target):
                # Preserve the last exact copy: reconstruct a lost final
                # link from the still-journaled staging inode, never overwrite.
                stage=self._stage_path(row["op"])
                _require(_stat(stage)==self._identity(row) and _file_hash(stage)==row["sha"],"最后分片源不符，保留")
                self._promote(row)
            _require(_stat(target)==self._identity(row),"提交分片文件变化，保留暂存")
        held=self._adopted.get(row["op"])
        self._cleanup_stage(row,guard_fd=guard_fd if guard_fd is not None else (held.fd if held is not None else None))
        db.execute("DELETE FROM journal_files WHERE op=?",(row["op"],))
        self._release_adopted(row["op"])

    def _find_packs(self,db,packs):
        return tr._existing_rows(db,"packs","id,shard,rate,count,format,bitrate,bytes",packs)

    def _source_doc_sha(self,doc):return None

    def _commit_verified(self,db,row,staged,contract,packs,assets,chapters,claimed,adopted,guard,allowed,fault,doc=None,doc_sha=None):
        if claimed:
            _require(db.execute("SELECT 1 FROM shards WHERE id=?",(row["sha"],)).fetchone() is None,"该分片已注册，需重新准备缺包")
            self._promote(row)
            if adopted is not None:
                # If the current transaction rolls back or crashes,
                # the next attempt uses full strict verification.
                adopted.trusted=False;adopted.stamp=_stamp_stat(os.fstat(guard))
            db.execute("UPDATE journal_files SET phase='promoted' WHERE op=?",(row["op"],))
            self._fault(fault,"after_promote")
        out=[]
        with self._tx(db):
            _allowed(allowed)
            if claimed:
                db.execute("INSERT INTO shards VALUES(?,?,?,?,?)",(row["sha"],*self._identity(row)))
                db.executemany("INSERT INTO packs VALUES(?,?,?,?,?,?,?)",((pk,row["sha"],packs[pk]["rate"],packs[pk]["count"],packs[pk]["format"],packs[pk]["bitrate"],packs[pk]["bytes"]) for pk in sorted(claimed)))
            remap={};existing={r[0]:tuple(r) for r in tr._existing_rows(db,"assets",ASSET_COLS,assets)}
            new={}
            for aid,a in assets.items():
                payload=tuple(a[k] for k in tr._ASSET_FIELDS)
                hit=new.get(aid) or existing.get(aid)
                if hit is not None and hit!=payload:
                    local_id=tr.digest(tr.dumps(["imported",payload]));payload=(local_id,*payload[1:])
                    hit=new.get(local_id) or existing.get(local_id)
                    if hit is None:
                        r=db.execute("SELECT "+ASSET_COLS+" FROM assets WHERE id=?",(local_id,)).fetchone()
                        if r is not None:hit=tuple(r)
                    _require(hit is None or hit==payload,"本地asset冲突")
                remap[aid]=payload[0]
                if hit is None:new[payload[0]]=payload
            db.executemany("INSERT INTO assets VALUES(?,?,?,?,?,?,?)",(new[k] for k in sorted(new)))
            db.executemany("INSERT INTO imported_asset_proof VALUES(?,?,?)",((a[0],a[1],a[5]) for a in new.values()))
            for plan,chunks in chapters:
                local_chapter=plan["local"]
                for original in chunks:
                    m=dict(original);i=m["chunk"]
                    owner=tr.digest(tr.dumps([contract["scope"],contract["book_md5"],contract["revision"],contract["variant"],local_chapter,i]))
                    rec=dict(m["pool"]);rec["parts"]=[dict(p,asset_id=remap[p["asset_id"]]) for p in rec["parts"]]
                    m.update(pool=rec,chapter=local_chapter,remote_chapter=plan["remote"],source_book_id=contract["book_id"],source_chapter_md5=plan["md5"])
                    body=tr.dumps(m).decode()
                    values=(owner,contract["scope"],contract["book_md5"],contract["revision"],contract["variant"],local_chapter,i,contract["book_id"],plan["md5"],body)
                    prior=db.execute("SELECT * FROM owners WHERE id=?",(owner,)).fetchone()
                    wanted=[(n,p["asset_id"]) for n,p in enumerate(rec["parts"])]
                    if prior is not None:
                        _require(tuple(prior)==values and [tuple(r) for r in db.execute("SELECT position,asset FROM refs WHERE owner=? ORDER BY position",(owner,))]==wanted,"目标语料已存在不同版本，拒绝覆盖")
                    else:
                        db.execute("INSERT INTO owners VALUES(?,?,?,?,?,?,?,?,?,?)",values)
                        db.executemany("INSERT INTO refs VALUES(?,?,?)",((owner,n,aid) for n,aid in wanted))
                    out.append((owner,local_chapter,i))
            db.execute("UPDATE journal_files SET phase=? WHERE op=?",("committed_promoted" if claimed else "committed_metadata",row["op"]))
            db.execute("DELETE FROM reservations WHERE token=?",(staged.token,))
            self._fault(fault,"before_commit")
        return out,row["sha"] if claimed else None

    def ingest(self,staged,*,allowed=None,fault=None):
        """Source proof off the index lock; atomically publish exact locator."""
        _allowed(allowed);guard=None;registered_active=False;authenticated=None
        started=time.perf_counter()
        try:
            with self._locked() as db:
                row=db.execute("SELECT * FROM journal_files WHERE op=? AND token=?",(staged.op,staged.token)).fetchone()
                reservation=db.execute("SELECT * FROM reservations WHERE token=?",(staged.token,)).fetchone()
                _require(row is not None and reservation is not None and row["phase"] in {"ready","promoted"},"暂存预约无效")
                _require((staged.sha,staged.size)==(row["sha"],row["size"]),"暂存回执不符")
                _require(staged.op not in self._active,"暂存正在核验")
                path=self._stage_path(row["op"])
                adopted=self._adopted.get(staged.op)
                guard=os.dup(adopted.fd) if adopted is not None else os.open(path,os.O_RDONLY|getattr(os,"O_NOFOLLOW",0))
                try:fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:raise ReservationBusy("暂存正在核验/接收")
                fs=os.fstat(guard);proof_ctime=fs.st_ctime_ns
                _require(stat.S_ISREG(fs.st_mode) and (fs.st_size,fs.st_dev,fs.st_ino,fs.st_mtime_ns)==self._identity(row)
                         and _stat(path)==self._identity(row),"暂存身份变化")
                self._active.add(staged.op);registered_active=True
                contract=_json(reservation["contract"]);catalog=_json(reservation["catalog"])
                claimed={r[0] for r in db.execute("SELECT pack FROM claims WHERE token=?",(staged.token,))}
                if adopted is not None:
                    _require(_stamp_stat(fs)==adopted.stamp==_stamp_path(path),"采用后的私有inode发生变化")
                    if adopted.trusted:
                        _require(adopted.key is not None and adopted.receipt is not None,"可信流式证明已失效")
                        authenticated=_bind_proof(_json(adopted.receipt),adopted.key,contract,catalog,claimed,row["sha"],row["size"])
            # Expensive whole-file SHA, quick_check and each original pack
            # SHA are independent read-only proofs. Holding only this
            # file's flock allows unrelated books to stage/verify meanwhile.
            verify_start=time.perf_counter()
            _require(_stat(path)==self._identity(row),"暂存身份变化")
            if authenticated is None:
                _require(_file_hash(path,allowed)==row["sha"],"暂存完整文件SHA变化")
            # Every byte of the authenticated immutable file is already
            # bound by the sender HMAC and streamed SHA. Do not read those
            # new BLOBs or run quick_check again; schema and geometry remain
            # locally validated and their row identities/lengths are exact.
            with _readonly(path,deep=authenticated is None,allowed=allowed) as source:
                if authenticated is None:doc=_load_doc(source)
                else:doc=_load_doc(source,manifest_sha256=authenticated["manifest_sha256"])
                doc_sha=self._source_doc_sha(doc)  # before validation normalizes recipe floats/fields
                packs,assets,chapters=_validate_doc(doc,contract,catalog,claimed)
                _rows_check(source,{pk:packs[pk] for pk in claimed},allowed,verify_blobs=authenticated is None)
            verification_ms=(time.perf_counter()-verify_start)*1000
            _allowed(allowed)
            with self._locked() as db:
                current=db.execute("SELECT * FROM journal_files WHERE op=? AND token=?",(staged.op,staged.token)).fetchone()
                current_reservation=db.execute("SELECT * FROM reservations WHERE token=?",(staged.token,)).fetchone()
                _require(current is not None and tuple(current)==tuple(row) and current_reservation is not None and tuple(current_reservation)==tuple(reservation)
                         and {r[0] for r in db.execute("SELECT pack FROM claims WHERE token=?",(staged.token,))}==claimed,"核验期间暂存或预约身份变化")
                fs=os.fstat(guard)
                _require((fs.st_size,fs.st_dev,fs.st_ino,fs.st_mtime_ns)==self._identity(row) and fs.st_ctime_ns==proof_ctime
                         and _stat(path)==self._identity(row) and self._adopted.get(staged.op) is adopted,"核验期间文件身份变化")
                known_rows=[];local=set()
                for p in self._find_packs(db,packs):
                    r=dict(p);pk=r["id"];local.add(pk)
                    _require({k:r[k] for k in tr._PACK_FIELDS}==packs[pk],"本地目录已变化")
                    known_rows.append(r)
                if local & claimed or set(packs)-local!=claimed:raise ReprepareRequired(local)
                known_start=time.perf_counter();self._known(db,known_rows,allowed)
                known_ms=(time.perf_counter()-known_start)*1000
                _allowed(allowed)
                sql_start=time.perf_counter()
                out,new_shard=self._commit_verified(db,row,staged,contract,packs,assets,chapters,claimed,adopted,guard,allowed,fault,doc=doc,doc_sha=doc_sha)
                sql_ms=(time.perf_counter()-sql_start)*1000
                self._fault(fault,"after_commit")
                # Keep the same staged-file guard through post-commit
                # cleanup, including a still-open transport's duplicate fd.
                cleanup=False
                try:self._cleanup_committed(db,row,guard_fd=guard)
                except (OSError,ShardError):cleanup=True
                self._active.discard(staged.op);registered_active=False
                return dict(owners=out,missing_packs=len(claimed),reused_packs=len(local),new_shard=new_shard,
                            cleanup_pending=cleanup,verification="trusted" if authenticated is not None else "strict",
                            source_verify_ms=verification_ms,known_verify_ms=known_ms,central_sql_ms=sql_ms,
                            ingest_wall_ms=(time.perf_counter()-started)*1000)
        finally:
            if guard is not None:os.close(guard)
            if registered_active:
                with self._mutex:self._active.discard(staged.op)

    def cancel(self,reservation):
        """Explicit cancellation of an uncommitted reservation, no live refs."""
        token=reservation.token
        with self._locked() as db:
            row=db.execute("SELECT * FROM journal_files WHERE token=?",(token,)).fetchone()
            if row is not None:
                _require(not row["phase"].startswith("committed"),"已提交部分不能取消")
                _require(row["op"] not in self._active,"正在写暂存，请先暂停网络")
                self._discard_uncommitted(db,row)
            db.execute("DELETE FROM reservations WHERE token=?",(token,))

    def _discard_uncommitted(self,db,row):
        stage=self._stage_path(row["op"]);guard=None
        try:
            if os.path.lexists(stage):
                held=self._adopted.get(row["op"])
                guard=os.dup(held.fd) if held is not None else os.open(stage,os.O_RDONLY|getattr(os,"O_NOFOLLOW",0))
                try:fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:raise ReservationBusy("暂存仍在写入或核验")
                fs=os.fstat(guard);size,dev,ino,mtime=_stat(stage)
                _require((fs.st_dev,fs.st_ino)==(dev,ino)==(row["dev"],row["ino"]),"暂存文件身份变化，保留")
                _require(size<=row["size"] if row["phase"]=="receiving" else (size,mtime)==(row["size"],row["mtime"]),"暂存文件长度/时间变化，保留")
            target=self._final_path(row["sha"])
            if row["phase"]!="receiving" and os.path.lexists(target):
                registered=db.execute("SELECT 1 FROM shards WHERE id=?",(row["sha"],)).fetchone()
                if not registered:
                    _require(_stat(target)==self._identity(row) and _file_hash(target)==row["sha"],"未知孤立分片，保留")
                    target.unlink();_fsync_dir(self.shards_dir)
            if guard is not None:
                stage.unlink();_fsync_dir(self.incoming)
            db.execute("DELETE FROM journal_files WHERE op=?",(row["op"],))
            self._release_adopted(row["op"])
        finally:
            if guard is not None:os.close(guard)

    def read_pack(self,pack):
        _sha(pack)
        with self._locked() as db:
            row=db.execute("SELECT * FROM packs WHERE id=?",(pack,)).fetchone()
            _require(row is not None,"分片索引无该pack")
            path,_=self._shard_row(db,row["shard"])
            with _readonly(path) as sd:
                r=sd.execute("SELECT rowid,id,rate,count,format,bitrate,bytes FROM packs WHERE id=?",(pack,)).fetchone()
                _require(r is not None and tuple(r)[1:]==tuple(row[k] for k in tr._PACK_FIELDS),"分片定位/元数据不符")
                return _blob_check(sd,r["rowid"],pack,row["bytes"],return_bytes=True),{k:row[k] for k in tr._PACK_FIELDS}

    def read_owner(self,owner):
        _sha(owner)
        with self._locked() as db:
            r=db.execute("SELECT body FROM owners WHERE id=?",(owner,)).fetchone()
            _require(r is not None,"索引无此朗读位置")
            return _json(r["body"])

    def read_asset(self,asset):
        _sha(asset)
        with self._locked() as db:
            r=db.execute("SELECT * FROM assets WHERE id=?",(asset,)).fetchone()
            _require(r is not None,"索引无此语料")
            row=dict(r);p=db.execute("SELECT * FROM packs WHERE id=?",(row["pack"],)).fetchone()
            _require(p is not None,"语料pack不存在")
            path,_=self._shard_row(db,p["shard"])
            with _readonly(path) as sd:
                rr=sd.execute("SELECT rowid,id,rate,count,format,bitrate,bytes FROM packs WHERE id=?",(p["id"],)).fetchone()
                _require(rr is not None and tuple(rr)[1:]==tuple(p[k] for k in tr._PACK_FIELDS),"语料pack定位不同")
                raw=_blob_check(sd,rr["rowid"],p["id"],p["bytes"],return_bytes=True)
            return raw,row,{k:p[k] for k in tr._PACK_FIELDS}

    def _retire(self,db,row):
        sha=row["id"];path=self._final_path(sha)
        _require(db.execute("SELECT 1 FROM shards WHERE id=?",(sha,)).fetchone() is None and db.execute("SELECT 1 FROM packs WHERE shard=?",(sha,)).fetchone() is None,"分片仍被引用")
        if os.path.lexists(path):
            _require(_stat(path)==self._identity(row) and _file_hash(path)==sha,"退役分片身份变化，保留")
            path.unlink();_fsync_dir(self.shards_dir)
        db.execute("DELETE FROM retired_shards WHERE id=?",(sha,))

    def _new_compaction(self,db,old,live,document=None):
        op=uuid.uuid4().hex;path=self._stage_path(op)
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,"O_NOFOLLOW",0),0o600)
        try:
            st=os.fstat(fd)
            db.execute("INSERT INTO journal_files VALUES(?,?,?,?,?,?,?,?,?,?)",(op,None,"compact","0"*64,MAX_FILE,st.st_dev,st.st_ino,st.st_mtime_ns,"receiving",time.time()))
        finally:os.close(fd)
        old_path,_=self._shard_row(db,old)
        source_meta={r["id"]:{k:r[k] for k in tr._PACK_FIELDS} for r in live}
        doc=document if document is not None else dict(protocol=LOCAL_COMPACTION,source_sha=old,pack_ids=sorted(source_meta))
        # Dedicated locally created file. Never ATTACH the imported source.
        with _readonly(old_path) as sd,closing(sqlite3.connect(path)) as out:
            out.execute("PRAGMA journal_mode=DELETE");out.execute("PRAGMA synchronous=FULL");out.execute(f"PRAGMA page_size={PAGE_SIZE}")
            out.execute(f"PRAGMA application_id={APPLICATION_ID}");out.execute(f"PRAGMA user_version={USER_VERSION}")
            out.execute(PACKS_SQL);out.execute(MANIFEST_SQL)
            out.execute("BEGIN IMMEDIATE")
            for pk,p in sorted(source_meta.items()):
                r=sd.execute("SELECT rowid,id,rate,count,format,bitrate,bytes FROM packs WHERE id=?",(pk,)).fetchone()
                _require(r is not None and tuple(r)[1:]==tuple(p[k] for k in tr._PACK_FIELDS),"待压实分片元数据不符")
                b=_blob_check(sd,r["rowid"],pk,p["bytes"],return_bytes=True)
                out.execute("INSERT INTO packs VALUES(?,?,?,?,?,?,?)",(pk,b,p["rate"],p["count"],p["format"],p["bitrate"],p["bytes"]))
            out.execute("INSERT INTO manifest VALUES(?)",(tr.dumps(doc),))
            out.commit()
        os.chmod(path,0o400);size,dev,ino,mtime=_stat(path)
        with path.open("rb") as f:os.fsync(f.fileno())
        _fsync_dir(self.incoming);sha=_file_hash(path)
        with _readonly(path,deep=True) as check:
            _require(_load_doc(check)==doc,"压实清单不符")
            _rows_check(check,source_meta)
        db.execute("UPDATE journal_files SET sha=?,size=?,dev=?,ino=?,mtime=?,phase='ready' WHERE op=?",(sha,size,dev,ino,mtime,op))
        journal=db.execute("SELECT * FROM journal_files WHERE op=?",(op,)).fetchone()
        _require(db.execute("SELECT 1 FROM shards WHERE id=?",(sha,)).fetchone() is None,"压实目标分片已存在")
        self._promote(journal);db.execute("UPDATE journal_files SET phase='promoted' WHERE op=?",(op,))
        return journal

    def delete_scope(self,scope,book_md5,revision,variant,*,fault=None):
        """Remove exact owner scope, compact only its now-dead packs."""
        _short(scope,"作用域不符");_md5(book_md5);_short(revision,"修订不符",True);_short(variant,"音色不符")
        with self._locked() as db:
            # Local trusted TEMP tables only; no dynamic SQL from source bytes.
            db.execute("CREATE TEMP TABLE IF NOT EXISTS erase_owners(id TEXT PRIMARY KEY)")
            db.execute("CREATE TEMP TABLE IF NOT EXISTS erase_assets(id TEXT PRIMARY KEY)")
            db.execute("CREATE TEMP TABLE IF NOT EXISTS erase_packs(id TEXT PRIMARY KEY)")
            for t in ("erase_owners","erase_assets","erase_packs"):db.execute("DELETE FROM "+t)
            db.execute("INSERT INTO erase_owners SELECT id FROM owners WHERE scope=? AND book_md5=? AND revision=? AND variant=?",(scope,book_md5,revision,variant))
            n=db.execute("SELECT count(*) FROM erase_owners").fetchone()[0]
            if not n:return dict(owners=0,assets=0,packs=0,compacted=0,cleanup_pending=False)
            _require(not db.execute("SELECT 1 FROM reservations WHERE scope=? LIMIT 1",(scope,)).fetchone(),"作用域仍有下载预约")
            _require(not db.execute("""SELECT 1 FROM refs r JOIN erase_owners d ON r.owner=d.id JOIN assets a ON a.id=r.asset JOIN reservation_packs q ON q.pack=a.pack LIMIT 1""").fetchone(),"目标语料仍被同步预约，暂不清理")
            db.execute("""INSERT INTO erase_assets SELECT DISTINCT r.asset FROM refs r JOIN erase_owners x ON x.id=r.owner WHERE NOT EXISTS(SELECT 1 FROM refs y WHERE y.asset=r.asset AND NOT EXISTS(SELECT 1 FROM erase_owners z WHERE z.id=y.owner))""")
            db.execute("""INSERT INTO erase_packs SELECT DISTINCT a.pack FROM assets a JOIN erase_assets e ON e.id=a.id WHERE NOT EXISTS(SELECT 1 FROM assets b WHERE b.pack=a.pack AND NOT EXISTS(SELECT 1 FROM erase_assets z WHERE z.id=b.id))""")
            old=list(db.execute("SELECT DISTINCT s.* FROM shards s JOIN packs p ON p.shard=s.id JOIN erase_packs e ON e.id=p.id"))
            for r in old:self._shard_row(db,r["id"])
            changes=[]
            for s in old:
                live=list(db.execute("SELECT p.* FROM packs p WHERE p.shard=? AND NOT EXISTS(SELECT 1 FROM erase_packs e WHERE e.id=p.id) ORDER BY p.id",(s["id"],)))
                j=self._new_compaction(db,s["id"],live) if live else None
                changes.append((s,j,len(live)))
            self._fault(fault,"after_compaction_promote")
            na=db.execute("SELECT count(*) FROM erase_assets").fetchone()[0];npacks=db.execute("SELECT count(*) FROM erase_packs").fetchone()[0]
            with self._tx(db):
                db.execute("DELETE FROM owners WHERE id IN(SELECT id FROM erase_owners)")
                db.execute("DELETE FROM assets WHERE id IN(SELECT id FROM erase_assets)")
                db.execute("DELETE FROM packs WHERE id IN(SELECT id FROM erase_packs)")
                for s,j,live in changes:
                    if j:
                        db.execute("INSERT INTO shards VALUES(?,?,?,?,?)",(j["sha"],*self._identity(j)))
                        db.execute("UPDATE packs SET shard=? WHERE shard=?",(j["sha"],s["id"]))
                        db.execute("UPDATE journal_files SET phase='committed_promoted' WHERE op=?",(j["op"],))
                    _require(db.execute("SELECT 1 FROM packs WHERE shard=?",(s["id"],)).fetchone() is None,"退役分片仍有存活定位")
                    db.execute("DELETE FROM shards WHERE id=?",(s["id"],))
                    db.execute("INSERT INTO retired_shards VALUES(?,?,?,?,?)",tuple(s))
                self._fault(fault,"before_delete_commit")
            self._fault(fault,"after_delete_commit")
            cleanup=False
            for s,j,_live in changes:
                try:
                    if j:self._cleanup_committed(db,j)
                    self._retire(db,s)
                except (OSError,ShardError):cleanup=True
            return dict(owners=n,assets=na,packs=npacks,compacted=sum(bool(j) for _,j,_ in changes),cleanup_pending=cleanup)

    def recover(self):
        """Explicit idle recovery; only exact journal-proven files are removed."""
        with self._locked() as db:
            _require(not self._active,"仍有本机暂存任务")
            repaired=[];blocked=[]
            for row in list(db.execute("SELECT * FROM journal_files ORDER BY created")):
                try:
                    if row["phase"].startswith("committed"):
                        # A committed file may also be metadata-only. Never
                        # touch its registered final link during cleanup.
                        self._cleanup_committed(db,row)
                    else:
                        self._discard_uncommitted(db,row)
                        if row["token"] is not None:db.execute("DELETE FROM reservations WHERE token=?",(row["token"],))
                    repaired.append(row["op"])
                except (OSError,ShardError) as exc:blocked.append((row["op"],str(exc)))
            for row in list(db.execute("SELECT * FROM retired_shards")):
                try:self._retire(db,row);repaired.append(row["id"])
                except (OSError,ShardError) as exc:blocked.append((row["id"],str(exc)))
            # An orphan reservation with no file rows is safe to release
            # only through explicit idle recovery/cancel, never during download.
            db.execute("DELETE FROM reservations WHERE token NOT IN(SELECT token FROM journal_files WHERE token IS NOT NULL)")
            tracked={self._stage_path(r["op"]).name for r in db.execute("SELECT op FROM journal_files")}
            unknown=sorted(p.name for p in self.incoming.iterdir() if p.name not in tracked)
            expected_names={r[0]+".sqlite3" for r in db.execute("SELECT id FROM shards")}
            expected_names.update(r[0]+".sqlite3" for r in db.execute("SELECT id FROM retired_shards"))
            expected_names.update(r[0]+".sqlite3" for r in db.execute("SELECT sha FROM journal_files WHERE phase<>'receiving'"))
            unknown_shards=sorted(p.name for p in self.shards_dir.iterdir() if p.name not in expected_names)
            return dict(repaired=repaired,blocked=blocked,unknown=unknown,unknown_shards=unknown_shards)
