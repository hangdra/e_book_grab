"""TEMP-only authoritative immutable shard catalogue; no production imports.

The mounted shard's signed manifest, not a second central sentence table, is
the content/geometry authority. Central durability is one file registration
and one compact scope binding per immutable file. The pack/owner lookup maps
are disposable derived memory; no source SQLite is ever SQLite ATTACH'ed.
"""
from __future__ import annotations

from collections import OrderedDict
import fcntl
import os
import sqlite3
import time
import uuid

from . import corpus_shard_store as s
from . import corpus_transfer as tr
from .corpus_shard_store import _require, _allowed, _json, _sha, _md5, _short

MARKER="reader-pool-direct-mount-experiment-v1"
SCHEMA="""
CREATE TABLE IF NOT EXISTS shards(id TEXT PRIMARY KEY,size INTEGER NOT NULL,dev INTEGER NOT NULL,ino INTEGER NOT NULL,mtime INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS file_meta(shard TEXT PRIMARY KEY REFERENCES shards(id),kind TEXT NOT NULL,doc_sha TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bindings(id TEXT PRIMARY KEY,shard TEXT NOT NULL REFERENCES shards(id),scope TEXT NOT NULL,book_md5 TEXT NOT NULL,revision TEXT NOT NULL,variant TEXT NOT NULL,book_id TEXT NOT NULL,mapping TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS binding_scope ON bindings(scope,book_md5,revision,variant);
CREATE INDEX IF NOT EXISTS binding_file ON bindings(shard);
CREATE TABLE IF NOT EXISTS binding_tokens(binding TEXT PRIMARY KEY REFERENCES bindings(id) ON DELETE CASCADE,token TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS binding_exclusions(binding TEXT PRIMARY KEY REFERENCES bindings(id) ON DELETE CASCADE,owners TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS scope_identity(scope TEXT PRIMARY KEY,book_id TEXT NOT NULL,revision TEXT NOT NULL,book_md5 TEXT NOT NULL,work_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS direct_catalog_meta(id INTEGER PRIMARY KEY CHECK(id=1),instance TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reservations(token TEXT PRIMARY KEY,scope TEXT NOT NULL,contract TEXT NOT NULL,catalog TEXT NOT NULL,created REAL NOT NULL,missing TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS journal_files(op TEXT PRIMARY KEY,token TEXT,kind TEXT NOT NULL,sha TEXT NOT NULL,size INTEGER NOT NULL,dev INTEGER NOT NULL,ino INTEGER NOT NULL,mtime INTEGER NOT NULL,phase TEXT NOT NULL,created REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS journal_token ON journal_files(token) WHERE token IS NOT NULL;
CREATE TABLE IF NOT EXISTS retired_shards(id TEXT PRIMARY KEY,size INTEGER NOT NULL,dev INTEGER NOT NULL,ino INTEGER NOT NULL,mtime INTEGER NOT NULL);
"""
TEMP_SCHEMA="""
CREATE TEMP TABLE claims(pack TEXT PRIMARY KEY,token TEXT NOT NULL);
CREATE TEMP TRIGGER release_claims AFTER DELETE ON main.reservations BEGIN DELETE FROM claims WHERE token=OLD.token; END;
"""


def _edition(value):
    return tuple(value[k] for k in ("scope","book_md5","revision","variant"))


def _owner(edition,ch,chunk):
    return tr.digest(tr.dumps([*edition,ch,chunk]))


def _docsha(doc):
    return tr.digest(tr.dumps(doc))


def _normalize(contract):
    plans={c["remote"]:dict(md5=c["md5"],local_chapter=c["local"],
              expected={r["index"]:r for r in c["chunks"]}) for c in contract["chapters"]}
    return s.selection_contract(contract["scope"],contract["book_id"],contract["book_md5"],contract["revision"],contract["variant"],plans)


class AuthoritativeShardCatalog(s.ExperimentalShardStore):
    MARKER=MARKER
    SCHEMA=SCHEMA

    def __init__(self,root,*,trusted_proof_key=None):
        self._locators={};self._files={};self._bindings={};self._owners={}
        self._chapters={};self._scope_source={};self._cache=OrderedDict()
        self._owner_lock=None;self._ready=False
        super().__init__(root,trusted_proof_key=trusted_proof_key)
        try:
            # Disposable in-process locators need exactly one live owner.
            # A second process/instance is rejected rather than stale-reading.
            self._owner_lock=os.open(self.root/"catalog-owner.lock",os.O_RDWR|os.O_CREAT|getattr(os,"O_NOFOLLOW",0),0o600)
            try:fcntl.flock(self._owner_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:raise s.ReservationBusy("权威目录已有活动进程")
            with self._locked() as db:
                db.execute("PRAGMA temp_store=MEMORY")
                db.executescript(TEMP_SCHEMA)
                for r in db.execute("SELECT token,missing FROM reservations"):
                    db.executemany("INSERT INTO claims VALUES(?,?)",((pk,r["token"]) for pk in _json(r["missing"])))
                # Restore exact final link from committed journal if a crash
                # left the sole durable file under its stage name.
                for j in db.execute("SELECT * FROM journal_files WHERE phase='committed_promoted'"):
                    if not self._final_path(j["sha"]).exists():
                        self._cleanup_committed(db,j)
                self._rebuild(db)
                self._ready=True
        except BaseException:
            self.close()
            raise

    def close(self):
        super().close()
        if self._owner_lock is not None:
            os.close(self._owner_lock);self._owner_lock=None

    def _rebuild(self,db):
        self._locators.clear();self._files.clear();self._bindings.clear()
        self._owners.clear();self._chapters.clear();self._scope_source.clear();self._cache.clear()
        for f in db.execute("SELECT s.id,m.kind,m.doc_sha FROM shards s JOIN file_meta m ON m.shard=s.id"):
            sid=f["id"];path,_=self._shard_row(db,sid)
            # Previously admitted immutable file: exact digest proves its
            # previously validated byte content, no repeated per-BLOB SHA.
            before=s._stamp_path(path)
            _require(s._file_hash(path)==sid and s._stamp_path(path)==before,"已登记分片完整性变化")
            with s._readonly(path) as src:
                doc=s._load_doc(src)
                _require(_docsha(doc)==f["doc_sha"],"已登记清单变化")
                rows={r["id"]:{k:r[k] for k in tr._PACK_FIELDS} for r in src.execute("SELECT "+s.PACK_COLS+" FROM packs")}
                if f["kind"]=="backing":
                    _require(set(doc)=={"protocol","source_sha","pack_ids"} and doc["protocol"]==s.LOCAL_COMPACTION
                             and doc["pack_ids"]==sorted(rows),"本机压实清单不符")
                else:
                    _require(f["kind"]=="source" and doc["protocol"]==s.PROTOCOL and doc["missing"]==sorted(rows),"分片目录类型不符")
                    _require(all(s._pack(doc["packs"][pk])==p for pk,p in rows.items()),"分片物理清单不符")
                s._rows_check(src,rows,verify_blobs=False)
            _require(s._stamp_path(path)==before,"重建期间分片变化")
            self._add_file(sid,f["kind"],f["doc_sha"],rows)
        _require(len(self._files)==db.execute("SELECT count(*) FROM shards").fetchone()[0],"存在未登记分片元数据")
        for b in db.execute("SELECT * FROM bindings ORDER BY id"):
            binding=dict(b);excluded=db.execute("SELECT owners FROM binding_exclusions WHERE binding=?",(binding["id"],)).fetchone()
            self._add_binding(binding,self._document(db,b["shard"]),excluded=frozenset(_json(excluded[0])) if excluded else frozenset())
        for b in self._bindings.values():
            self._check_binding_dependencies(db,b)

    def _check_binding_dependencies(self,db,binding):
        _require(all(pk in self._locators for pk in binding["deps"]),"已登记书籍共享包缺失")

    def _save_binding_aux(self,db,binding,staged,packs,claimed):
        pass

    def _removed_bindings(self,removed,updated):
        pass

    def _remember_doc(self,sid,doc):
        self._cache[sid]=doc;self._cache.move_to_end(sid)
        while len(self._cache)>4:self._cache.popitem(last=False)

    def _document(self,db,sid):
        _require(sid in self._files and self._files[sid]["kind"]=="source","缺少权威源清单")
        path,_=self._shard_row(db,sid)
        if sid not in self._cache:
            before=s._stamp_path(path)
            with s._readonly(path) as src:doc=s._load_doc(src)
            _require(_docsha(doc)==self._files[sid]["doc_sha"] and s._stamp_path(path)==before,"权威源清单身份变化")
            # Source JSON is the immutable proof, while playback recipe is
            # the validated canonical projection (e.g. gain 1 vs 1.0).
            for chapter in doc["chapters"]:
                for m in chapter["chunks"]:m["pool"]=tr._ordered(m["pool"])
            self._remember_doc(sid,doc)
        self._cache.move_to_end(sid)
        return self._cache[sid]

    def _add_file(self,sid,kind,doc_sha,rows):
        _require(sid not in self._files and not set(rows)&self._locators.keys(),"本机物理SHA重复")
        self._files[sid]=dict(kind=kind,doc_sha=doc_sha,physical=frozenset(rows))
        self._locators.update({pk:dict(shard=sid,**meta) for pk,meta in rows.items()})

    def _find_packs(self,db,packs):
        return (self._locators[pk] for pk in packs if pk in self._locators)

    def _positions(self,contract):
        ed=_edition(contract)
        for c in contract["chapters"]:
            for r in c["chunks"]:
                yield ed+(c["local"],),c["md5"],r["index"],r["first"],r["count"]

    @staticmethod
    def _overlap(a,b):
        return a[0]==b[0] or (a[1]<b[1]+b[2] and b[1]<a[1]+a[2])

    def _check_positions(self,db,contract,*,exclude=None):
        # Exact version+voice only, no overwrite, no source-ID rebinding.
        ed=_edition(contract);source=self._scope_source.get(ed)
        _require(source is None or source==contract["book_id"],"当前书作用域已绑定不同源书版本")
        checked={}
        for key,md5,ix,first,count in self._positions(contract):
            hit=self._chapters.get(key)
            if hit:
                _require(hit["md5"]==md5,"同一本书章分句不一致")
                _require(not any(self._overlap((ix,first,count),x) for x in hit["positions"].values()),"目标已有重叠位置；只请求缺失片段")
            own=checked.setdefault(key,(md5,[]))
            _require(own[0]==md5 and not any(self._overlap((ix,first,count),x) for x in own[1]),"请求内部句位重叠")
            own[1].append((ix,first,count))
        for r in db.execute("SELECT token,contract FROM reservations WHERE scope=?",(contract["scope"],)):
            if r["token"]==exclude:continue
            other=_json(r["contract"])
            if _edition(other)!=ed:continue
            _require(other["book_id"]==contract["book_id"],"同版书不同源预约")
            for key,md5,ix,first,count in self._positions(other):
                own=checked.get(key)
                if own and (own[0]!=md5 or any(self._overlap((ix,first,count),p) for p in own[1])):
                    raise s.ReservationBusy("目标句位已有其他预约")

    def _verify_reserve_known(self,db,rows,allowed=None):
        self._known(db,rows,allowed)

    def reserve(self,contract,catalog,*,source_missing=None,allowed=None):
        catalog=s._expected_catalog(catalog);contract=_normalize(contract)
        _allowed(allowed)
        with self._locked() as db:
            self._check_positions(db,contract)
            known={p["id"]:p for p in self._find_packs(db,catalog)}
            for pk,p in known.items():_require(catalog[pk] is None or catalog[pk]=={k:p[k] for k in tr._PACK_FIELDS},"本机同SHA元数据冲突")
            self._verify_reserve_known(db,known.values(),allowed)
            missing=set(catalog)-set(known)
            if source_missing is not None and list(source_missing)!=sorted(missing):raise s.ReprepareRequired(known)
            if any(db.execute("SELECT 1 FROM claims WHERE pack=?",(pk,)).fetchone() for pk in missing):
                raise s.ReservationBusy("共享缺包已预约，完成后重新请求")
            token=uuid.uuid4().hex
            with self._tx(db):
                db.execute("INSERT INTO reservations VALUES(?,?,?,?,?,?)",(token,contract["scope"],tr.dumps(contract).decode(),tr.dumps(catalog).decode(),time.time(),tr.dumps(sorted(missing)).decode()))
                db.executemany("INSERT INTO claims VALUES(?,?)",((pk,token) for pk in missing))
            return s.Reservation(token,tuple(sorted(known)),tuple(sorted(missing)))

    def _add_binding(self,b,doc,*,excluded=frozenset()):
        ed=_edition(b);mapping=_json(b["mapping"])
        _require(b["id"] not in self._bindings and (doc["book_id"],doc["book_md5"],doc["revision"],doc["variant"])==(b["book_id"],b["book_md5"],b["revision"],b["variant"]),"挂载身份不符")
        _require(self._scope_source.get(ed,b["book_id"])==b["book_id"],"同版本源书不同")
        self._scope_source[ed]=b["book_id"]
        remote_to_local={c[0]:c[1] for c in mapping}
        _require(len(mapping)==len(remote_to_local)==len(doc["chapters"]),"挂载章映射冲突")
        owned=[];deps=set();all_owners=set()
        for c in doc["chapters"]:
            remote=c["chapter"];local=remote_to_local[remote];key=ed+(local,);md5=c["chapter_md5"]
            entry=self._chapters.setdefault(key,dict(md5=md5,positions={}))
            _require(entry["md5"]==md5,"章分句身份变化")
            for m in c["chunks"]:
                ix=m["chunk"];first=m["first"];count=m["count"];oid=_owner(ed,local,ix);all_owners.add(oid)
                if oid in excluded:continue
                deps.update(doc["assets"][part["asset_id"]]["pack"] for part in m["pool"]["parts"])
                _require(oid not in self._owners and not any(self._overlap((ix,first,count),r) for r in entry["positions"].values()),"挂载位置重叠")
                entry["positions"][ix]=(ix,first,count)
                self._owners[oid]=(b["id"],remote,local,ix)
                owned.append((oid,local,ix))
            if not entry["positions"]:self._chapters.pop(key,None)
        _require(owned and set(excluded)<=all_owners,"挂载删除范围与源清单不符")
        self._bindings[b["id"]]=dict(row=b,owners=tuple(owned),deps=frozenset(deps),excluded=frozenset(excluded))
        return owned

    def _source_doc_sha(self,doc):return _docsha(doc)

    def _commit_verified(self,db,row,staged,contract,packs,assets,chapters,claimed,adopted,guard,allowed,fault,doc=None,doc_sha=None):
        # The base class has already checked source proof, immutable inode,
        # catalog/geometry and exact known local physical bytes.
        _require(doc is not None,"缺少已验证源分片清单")
        self._check_positions(db,contract,exclude=staged.token)
        sid=row["sha"];_require(doc_sha is not None,"缺少验收前源清单摘要");physical={pk:packs[pk] for pk in claimed}
        mapping=tr.dumps([[c["remote"],c["local"]] for c in contract["chapters"]]).decode()
        binding=dict(id=tr.digest(tr.dumps([*_edition(contract),sid,mapping])),shard=sid,scope=contract["scope"],book_md5=contract["book_md5"],revision=contract["revision"],variant=contract["variant"],book_id=contract["book_id"],mapping=mapping)
        already=sid in self._files
        if already:
            _require(not claimed and self._files[sid]["doc_sha"]==doc_sha and self._files[sid]["kind"]=="source","相同文件SHA目录冲突")
            self._shard_row(db,sid)
        else:
            self._promote(row)
            if adopted is not None:adopted.trusted=False;adopted.stamp=s._stamp_stat(os.fstat(guard))
            db.execute("UPDATE journal_files SET phase='promoted' WHERE op=?",(row["op"],))
            self._fault(fault,"after_promote")
        with self._tx(db):
            _allowed(allowed)
            if not already:
                db.execute("INSERT INTO shards VALUES(?,?,?,?,?)",(sid,*self._identity(row)))
                db.execute("INSERT INTO file_meta VALUES(?,?,?)",(sid,"source",doc_sha))
            db.execute("INSERT INTO bindings VALUES(?,?,?,?,?,?,?,?)",tuple(binding[k] for k in ("id","shard","scope","book_md5","revision","variant","book_id","mapping")))
            self._save_binding_aux(db,binding,staged,packs,claimed)
            db.execute("UPDATE journal_files SET phase=? WHERE op=?",("committed_metadata" if already else "committed_promoted",row["op"]))
            db.execute("DELETE FROM reservations WHERE token=?",(staged.token,))
            self._fault(fault,"before_commit")
        # Only after FULL commit publish derived memory while lock held.
        if not already:self._add_file(sid,"source",doc_sha,physical)
        self._remember_doc(sid,doc)
        return self._add_binding(binding,doc),None if already else sid

    def missing_contract(self,contract):
        """Return only missing exact positions; None means no remote GET.

        Coverage is verified against local current selection, not source
        total, percentage or same-name book. Partial overlap is a conflict,
        never an instruction to overwrite the existing mount.
        """
        contract=_normalize(contract);ed=_edition(contract)
        with self._locked():
            _require(self._scope_source.get(ed,contract["book_id"])==contract["book_id"],"同版本源书不同")
            missing=[]
            for ch in contract["chapters"]:
                hit=self._chapters.get(ed+(ch["local"],));rows=[]
                if hit:_require(hit["md5"]==ch["md5"],"目标章节分句不同")
                for r in ch["chunks"]:
                    ix=r["index"];position=(ix,r["first"],r["count"])
                    if hit and ix in hit["positions"]:
                        _require(hit["positions"][ix]==position,"现存目标句位不符")
                        continue
                    if hit:_require(not any(self._overlap(position,p) for p in hit["positions"].values()),"所选句位与现有索引重叠")
                    rows.append(r)
                if rows:missing.append(dict(ch,chunks=rows))
            return dict(contract,chapters=missing) if missing else None

    def coverage(self,scope,book_md5,revision,variant,chapter):
        with self._locked():
            entry=self._chapters.get((scope,book_md5,revision,variant,chapter))
            return tuple(sorted(entry["positions"])) if entry else ()

    def _owner_body(self,db,owner):
        hit=self._owners.get(owner);_require(hit is not None,"挂载中没有该位置")
        bid,remote,local,ix=hit;b=self._bindings[bid]["row"];doc=self._document(db,b["shard"])
        c=next(c for c in doc["chapters"] if c["chapter"]==remote)
        m=next(m for m in c["chunks"] if m["chunk"]==ix)
        body=dict(m,chapter=local,remote_chapter=remote,source_book_id=b["book_id"],source_chapter_md5=c["chapter_md5"])
        return body,doc

    def read_owner(self,owner):
        _sha(owner)
        with self._locked() as db:return _json(tr.dumps(self._owner_body(db,owner)[0]))

    def read_pack(self,pack):
        _sha(pack)
        with self._locked() as db:
            row=self._locators.get(pack);_require(row is not None,"本机没有该压缩包")
            path,_=self._shard_row(db,row["shard"])
            with s._readonly(path) as src:
                r=src.execute("SELECT rowid,"+s.PACK_COLS+" FROM packs WHERE id=?",(pack,)).fetchone()
                _require(r is not None and tuple(r)[1:]==tuple(row[k] for k in tr._PACK_FIELDS),"压缩包定位变化")
                meta={k:row[k] for k in tr._PACK_FIELDS};raw=s._blob_check(src,r["rowid"],pack,row["bytes"],return_bytes=True)
            return raw,meta

    def read_owner_asset(self,owner,position):
        # Asset ID is source/manifest scoped; two independent origins can
        # collide in ID without rewriting the immutable position index.
        _sha(owner)
        with self._locked() as db:
            m,doc=self._owner_body(db,owner)
            _require(type(position) is int and 0<=position<len(m["pool"]["parts"]),"无效位置")
            a=dict(doc["assets"][m["pool"]["parts"][position]["asset_id"]])
            p=self._locators.get(a["pack"]);_require(p is not None,"共享包缺失")
            path,_=self._shard_row(db,p["shard"])
            with s._readonly(path) as src:
                r=src.execute("SELECT rowid,"+s.PACK_COLS+" FROM packs WHERE id=?",(p["id"],)).fetchone()
                _require(r is not None and tuple(r)[1:]==tuple(p[k] for k in tr._PACK_FIELDS),"压缩包定位变化")
                raw=s._blob_check(src,r["rowid"],p["id"],p["bytes"],return_bytes=True)
            return raw,a,{k:p[k] for k in tr._PACK_FIELDS}

    def read_asset(self,*args):
        raise s.ShardError("直接挂载语料必须按owner及part位置读取，禁止无上下文asset ID")

    def _retire(self,db,row):
        sid=row["id"];path=self._final_path(sid)
        _require(db.execute("SELECT 1 FROM shards WHERE id=?",(sid,)).fetchone() is None and sid not in self._files,"分片仍被挂载")
        if os.path.lexists(path):
            _require(s._stat(path)==self._identity(row) and s._file_hash(path)==sid,"退役分片身份变化，保留")
            path.unlink();s._fsync_dir(self.shards_dir)
        db.execute("DELETE FROM retired_shards WHERE id=?",(sid,))

    def _subset_binding(self,db,b,removed):
        keep=tuple(x for x in b["owners"] if x[0] not in removed)
        if not keep:return None
        doc=self._document(db,b["row"]["shard"]);deps=set()
        for oid,local,ix in keep:
            m,_=self._owner_body(db,oid)
            deps.update(doc["assets"][part["asset_id"]]["pack"] for part in m["pool"]["parts"])
        return dict(row=dict(b["row"]),owners=keep,deps=frozenset(deps),excluded=frozenset(b["excluded"]|removed))

    def _delete_selected_locked(self,db,selected,*,fault=None):
        selected=set(selected);_require(selected<=self._owners.keys(),"目标挂载位置变化")
        if not selected:return dict(owners=0,packs=0,compacted=0,cleanup_pending=False)
        target_ids={self._owners[oid][0] for oid in selected}
        target={bid:self._bindings[bid] for bid in target_ids}
        survivors={bid:b for bid,b in self._bindings.items() if bid not in target_ids}
        updated={};removed_ids=set()
        for bid,b in target.items():
            removed={x[0] for x in b["owners"]}&selected
            sub=self._subset_binding(db,b,removed)
            if sub is None:removed_ids.add(bid)
            else:survivors[bid]=sub;updated[bid]=sub
        deps=set().union(*(b["deps"] for b in target.values()))
        scopes={b["row"]["scope"] for b in target.values()}
        reserved=set()
        for r in db.execute("SELECT scope,catalog FROM reservations"):
            catalog=set(_json(r["catalog"]))
            _require(r["scope"] not in scopes and not deps.intersection(catalog),"目标仍有活动语料预约")
            reserved.update(catalog)
        live=set().union(*(b["deps"] for b in survivors.values())) if survivors else set()
        live.update(reserved)
        bound={b["row"]["shard"] for b in survivors.values()}
        affected={b["row"]["shard"] for b in target.values()}|{self._locators[pk]["shard"] for pk in deps if pk in self._locators}
        tokens={r["binding"]:r["token"] for r in db.execute("SELECT binding,token FROM binding_tokens") if r["binding"] in target_ids}
        changes=[]
        for sid in sorted(affected):
            _,old=self._shard_row(db,sid)
            physical=self._files[sid]["physical"];keep=physical&live
            is_bound=sid in bound
            # Source file still hosts live authority. Its deleted positions
            # disappear from every binding; if it contains dead BLOBs, compact
            # the immutable file with identical original manifest/geometry
            # and reduced physical list. No audio decode, no central refs.
            if is_bound and keep==physical:continue
            if not is_bound and keep and self._files[sid]["kind"]=="backing" and keep==physical:continue
            rows=[self._locators[pk] for pk in sorted(keep)]
            if is_bound:
                doc=dict(self._document(db,sid),missing=sorted(keep));kind="source"
                j=self._new_compaction(db,sid,rows,document=doc)
            elif keep:
                doc=dict(protocol=s.LOCAL_COMPACTION,source_sha=sid,pack_ids=sorted(keep));kind="backing"
                j=self._new_compaction(db,sid,rows,document=doc)
            else:j=None;doc=None;kind=None
            changes.append((old,j,rows,doc,kind,len(physical)-len(keep)))
        self._fault(fault,"after_compaction_promote")
        with self._tx(db):
            db.executemany("DELETE FROM bindings WHERE id=?",((bid,) for bid in removed_ids))
            for bid,b in updated.items():
                db.execute("INSERT INTO binding_exclusions VALUES(?,?) ON CONFLICT(binding) DO UPDATE SET owners=excluded.owners",(bid,tr.dumps(sorted(b["excluded"])).decode()))
            for old,j,rows,doc,kind,dead in changes:
                if j:
                    db.execute("INSERT INTO shards VALUES(?,?,?,?,?)",(j["sha"],*self._identity(j)))
                    db.execute("INSERT INTO file_meta VALUES(?,?,?)",(j["sha"],kind,_docsha(doc)))
                    db.execute("UPDATE journal_files SET phase='committed_promoted' WHERE op=?",(j["op"],))
                    if kind=="source":db.execute("UPDATE bindings SET shard=? WHERE shard=?",(j["sha"],old["id"]))
                _require(db.execute("SELECT 1 FROM bindings WHERE shard=?",(old["id"],)).fetchone() is None,"旧源仍有活动挂载")
                db.execute("DELETE FROM file_meta WHERE shard=?",(old["id"],))
                db.execute("DELETE FROM shards WHERE id=?",(old["id"],))
                db.execute("INSERT INTO retired_shards VALUES(?,?,?,?,?)",tuple(old))
            self._fault(fault,"before_delete_commit")
        for oid in selected:
            bid,remote,local,ix=self._owners.pop(oid)
            ed=_edition(target[bid]["row"]);entry=self._chapters[ed+(local,)]
            entry["positions"].pop(ix)
            if not entry["positions"]:self._chapters.pop(ed+(local,))
        for bid in removed_ids:self._bindings.pop(bid)
        self._bindings.update(updated)
        for ed in {_edition(b["row"]) for b in target.values()}:
            if not any(_edition(b["row"])==ed for b in self._bindings.values()):self._scope_source.pop(ed,None)
        for old,j,rows,doc,kind,dead in changes:
            sid=old["id"];f=self._files.pop(sid);self._cache.pop(sid,None)
            for pk in f["physical"]:self._locators.pop(pk)
            if j:
                self._add_file(j["sha"],kind,_docsha(doc),{p["id"]:{k:p[k] for k in tr._PACK_FIELDS} for p in rows})
                if kind=="source":
                    for b in self._bindings.values():
                        if b["row"]["shard"]==sid:b["row"]["shard"]=j["sha"]
                    self._remember_doc(j["sha"],doc)
        self._fault(fault,"after_delete_commit")
        pending=False
        try:self._removed_bindings({bid:token for bid,token in tokens.items() if bid in removed_ids},
                {tokens[bid]:b["deps"] for bid,b in updated.items() if bid in tokens})
        except (OSError,ValueError,sqlite3.Error):pending=True
        for old,j,_rows,_doc,_kind,_dead in changes:
            try:
                if j:self._cleanup_committed(db,j)
                self._retire(db,old)
            except (OSError,s.ShardError):pending=True
        return dict(owners=len(selected),packs=sum(x[-1] for x in changes),compacted=sum(bool(x[1]) for x in changes),cleanup_pending=pending)

    def delete_scope(self,scope,book_md5,revision,variant,*,fault=None):
        _short(scope,"作用域无效");_md5(book_md5);_short(revision,"修订无效",True);_short(variant,"音色无效")
        ed=(scope,book_md5,revision,variant)
        with self._locked() as db:
            selected={oid for b in self._bindings.values() if _edition(b["row"])==ed for oid,_,_ in b["owners"]}
            return self._delete_selected_locked(db,selected,fault=fault)

    def stats(self):
        with self._locked() as db:
            return dict(files=len(self._files),bindings=len(self._bindings),packs=len(self._locators),owners=len(self._owners),reservations=db.execute("SELECT count(*) FROM reservations").fetchone()[0],claims=db.execute("SELECT count(*) FROM claims").fetchone()[0],central_rows=db.execute("SELECT count(*) FROM shards").fetchone()[0]+db.execute("SELECT count(*) FROM file_meta").fetchone()[0]+db.execute("SELECT count(*) FROM bindings").fetchone()[0])
