"""Reader-only production candidate: one logical corpus, two physical providers.

Explicit opt-in and controlled root creation. Existing central SQLite BLOBs
are never migrated/rewritten; a mounted source can borrow them by exact
durable per-pack pin. New BLOBs remain in immutable received SQLite files.
"""
from __future__ import annotations
from collections import OrderedDict
from pathlib import Path
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
from contextlib import closing, contextmanager

try:
    from novel_tts.services import corpus_shard_catalog as dc, corpus_shard_store as s, corpus_transfer as tr
    from novel_tts.services.legacy_shard_pins import LegacyPoolPins
except ImportError:
    from synthesis.src.novel_tts.services import corpus_shard_catalog as dc, corpus_shard_store as s, corpus_transfer as tr
    from synthesis.src.novel_tts.services.legacy_shard_pins import LegacyPoolPins

KIND="pool_shard_mount_v1"
PRODUCTION_MARKER="reader-authoritative-shards-production-v1"
CHUNK_RE=re.compile(r"^c(\d+)-(\d+)\.(?:json|wav|ogg|opus|mp3|m4a|flac|aac)$",re.I)
LEGACY="@central"
_guard=threading.RLock()
_handles={}

def _need(condition,message):
    if not condition:raise s.ShardError(message)

def enabled():
    # User chose the existing single central SQL structure instead.
    # Direct-mount candidate is retained solely for TEMP experiments.
    return False

def _fmt_ext(fmt):
    return {"opus":".opus","wav":".wav","flac":".flac","mp3":".mp3","m4a":".m4a"}.get(str(fmt),".wav")


class _PCMDecoder:
    """Same bounded old PCM decode cache without opening a central database."""
    def __init__(self,root):
        self.root=root;self._cache_limit=64*1024*1024
        self._pcm_cache=OrderedDict();self._pcm_cache_bytes=0;self._pcm_cache_lock=threading.RLock()
    def _decode(self,*args):
        try:from novel_tts.services.asset_pool import AssetPool
        except ImportError:from synthesis.src.novel_tts.services.asset_pool import AssetPool
        return AssetPool._decode(self,*args)
    def decode(self,*args):
        try:from novel_tts.services.asset_pool import AssetPool
        except ImportError:from synthesis.src.novel_tts.services.asset_pool import AssetPool
        return AssetPool._cached_decode(self,*args)


class ProductionShardCatalog(dc.AuthoritativeShardCatalog):
    MARKER=PRODUCTION_MARKER
    def __init__(self,pool_root,scope_root):
        root=Path(pool_root).expanduser();scope_root=Path(scope_root).expanduser()
        _need(root.is_absolute() and scope_root.is_absolute(),"必须由本机Reader配置提供绝对语料目录")
        _need(not root.is_symlink() and not scope_root.is_symlink(),"拒绝符号链接语料根")
        self.pool_root=root.resolve();self.scope_root=scope_root.resolve()
        self._allowed_root=self.pool_root/"direct-shards"
        _need(not self._allowed_root.is_symlink(),"拒绝符号链接挂载目录")
        # Namespace remains stable for exactly this configured directory.
        self._legacy=LegacyPoolPins(self.pool_root/"pool.sqlite3","direct:"+hashlib.sha256(str(self._allowed_root).encode()).hexdigest()[:32]+":")
        self._dep_cache={}
        super().__init__(self._allowed_root)
        self.spool_dir=self.root/"transport"
        self.spool_dir.mkdir(mode=0o700,exist_ok=True)
        _need(not self.spool_dir.is_symlink() and self.spool_dir.is_dir(),"传输暂存目录不安全")
        self._pcm_decoder=_PCMDecoder(self.spool_dir)

    def _assert_root(self,root):
        import tempfile
        temp=Path(tempfile.gettempdir()).resolve()
        _need(root==self._allowed_root and root.parent==self.pool_root and root.name=="direct-shards" and root.is_relative_to(temp),"直接挂载候选已退役，仅允许系统TEMP实验目录")

    def _assert_adopt_source(self,source):
        _need(source.parent==self.spool_dir.resolve() and not source.is_symlink(),"只接收当前直接挂载目录专属暂存文件")

    def _scope(self,scope):
        p=Path(scope)
        _need(p.is_absolute() and p.resolve()==p and p!=self.scope_root and p.is_relative_to(self.scope_root),"挂载音色目录不在Reader真实书库根")
        for a in (p,*p.parents):
            if a==self.scope_root:break
            _need(not a.is_symlink(),"挂载音色目录不允许链接")
        return str(p)

    def register_scope(self,scope,local_book_id,local_revision,local_book_md5,work_id=""):
        scope=self._scope(scope);s._short(local_book_id,"本地书ID");s._short(local_revision,"本地修订");s._md5(local_book_md5)
        val=(scope,local_book_id,local_revision,local_book_md5,str(work_id or ""))
        with self._locked() as db:
            old=db.execute("SELECT * FROM scope_identity WHERE scope=?",(scope,)).fetchone()
            if old:_need(tuple(old)==val,"本地书/分句已改变，旧挂载保留")
            else:
                with self._tx(db):db.execute("INSERT INTO scope_identity VALUES(?,?,?,?,?)",val)
        return scope

    def _source_scope_ok(self,db,contract):
        scope=self._scope(contract["scope"]);identity=db.execute("SELECT * FROM scope_identity WHERE scope=?",(scope,)).fetchone()
        _need(identity is not None and identity["book_md5"]==contract["book_md5"],"本地书作用域没有权威正文MD5登记")
        ed=dc._edition(contract)
        _need(not any(b["row"]["scope"]==scope and dc._edition(b["row"])!=ed for b in self._bindings.values()),"该音色目录存在另一分句/音色版本")

    def _find_packs(self,db,packs):
        ids=set(packs);legacy=self._legacy.metadata(ids)
        # A pack may be physically in exactly one provider. If an old or
        # unsupported writer illegally adds a second copy, stop new mounts.
        _need(not legacy.keys()&self._locators.keys(),"检测到同SHA跨池重复，拒绝继续挂载")
        for pk in ids:
            if pk in self._locators:yield self._locators[pk]
            elif pk in legacy:yield dict(shard=LEGACY,**legacy[pk])

    def _known(self,db,rows,allowed=None):
        internal=[];external=[]
        for row in rows:
            if row["shard"]==LEGACY:external.append({k:row[k] for k in tr._PACK_FIELDS})
            else:internal.append(row)
        super()._known(db,internal,allowed)
        s._allowed(allowed);self._legacy.verify(external)

    def _verify_reserve_known(self,db,rows,allowed=None):
        # Mounted originals are verified as usual. Central known originals
        # are verified exactly once in the atomic pin transaction below,
        # before known IDs can leave reserve().
        super()._known(db,(r for r in rows if r["shard"]!=LEGACY),allowed)

    def reserve(self,contract,catalog,*,source_missing=None,allowed=None):
        with self._locked() as db:self._source_scope_ok(db,contract)
        res=super().reserve(contract,catalog,source_missing=source_missing,allowed=allowed)
        try:
            with self._locked() as db:
                self._source_scope_ok(db,contract)
                external=set(res.known)-self._locators.keys()
                meta=self._legacy.metadata(external)
                _need(set(meta)==external,"已知中央包在预约时变化")
                self._legacy.pin(res.token,list(meta.values()))
            return res
        except BaseException:
            self.cancel(res);raise

    def _save_binding_aux(self,db,binding,staged,packs,claimed):
        self._source_scope_ok(db,binding)
        external=set(packs)-set(claimed)-self._locators.keys()
        _need(self._legacy.pins(staged.token)==external,"跨池共享包缺少持久pin")
        db.execute("INSERT INTO binding_tokens VALUES(?,?)",(binding["id"],staged.token))

    def _check_binding_dependencies(self,db,binding):
        b=binding["row"]
        self._source_scope_ok(db,b)
        external=set(binding["deps"])-self._locators.keys()
        token=db.execute("SELECT token FROM binding_tokens WHERE binding=?",(b["id"],)).fetchone()
        _need(token is not None and external<=self._legacy.pins(token[0]) and set(self._legacy.metadata(external))==external,"已登记挂载跨池pin遗失")

    def cancel(self,reservation):
        super().cancel(reservation)
        with self._locked() as db:
            _need(db.execute("SELECT 1 FROM binding_tokens WHERE token=?",(reservation.token,)).fetchone() is None,"已提交挂载不可取消")
            self._legacy.release(reservation.token)

    def _removed_bindings(self,removed,updated):
        for token in removed.values():self._legacy.release(token,collect=True)
        for token,deps in updated.items():self._legacy.release(token,deps,collect=True)

    def _commit_verified(self,*args,**kwargs):
        try:return super()._commit_verified(*args,**kwargs)
        finally:self._dep_cache.clear()

    def _delete_selected_locked(self,*args,**kwargs):
        try:return super()._delete_selected_locked(*args,**kwargs)
        finally:self._dep_cache.clear()

    def recover(self):
        out=super().recover()
        if out["blocked"]:return out
        with self._locked() as db:
            keep={r[0] for r in db.execute("SELECT token FROM reservations")}
            bound={r["token"]:self._bindings[r["binding"]]["deps"] for r in db.execute("SELECT * FROM binding_tokens")}
            for token in self._legacy.owned_tokens():
                if token in bound:self._legacy.release(token,bound[token])
                elif token not in keep:self._legacy.release(token)
        return out

    def _read_pack_locked(self,db,pack):
        _need(isinstance(pack,str),"非法语料包")
        row=self._locators.get(pack)
        if row is None:
            _need(any(pack in b["deps"] for b in self._bindings.values()),"中央压缩包不属于已登记挂载")
            p=self._legacy.metadata({pack}).get(pack);_need(p is not None,"中央挂载已知包缺失")
            return self._legacy.read_pack(pack,p),p
        path,_=self._shard_row(db,row["shard"])
        with s._readonly(path) as src:
            r=src.execute("SELECT rowid,"+s.PACK_COLS+" FROM packs WHERE id=?",(pack,)).fetchone()
            _need(r is not None and tuple(r)[1:]==tuple(row[k] for k in tr._PACK_FIELDS),"挂载压缩包定位变化")
            return s._blob_check(src,r["rowid"],pack,row["bytes"],return_bytes=True),{k:row[k] for k in tr._PACK_FIELDS}

    def read_pack(self,pack):
        with self._locked() as db:return self._read_pack_locked(db,pack)

    def _read_packs_locked(self,db,ids,*,expected=None):
        by_file={};external=set();ids=set(ids)
        for pk in ids:
            if pk in self._locators:by_file.setdefault(self._locators[pk]["shard"],[]).append(pk)
            else:external.add(pk)
        result={}
        for sid,keys in by_file.items():
            path,_=self._shard_row(db,sid)
            with s._readonly(path) as src:
                for row in tr._existing_rows(src,"packs","rowid,"+s.PACK_COLS,keys):
                    pk=row["id"];meta={k:row[k] for k in tr._PACK_FIELDS}
                    _need(meta=={k:self._locators[pk][k] for k in tr._PACK_FIELDS},"挂载压缩包定位变化")
                    result[pk]=(s._blob_check(src,row["rowid"],pk,meta["bytes"],return_bytes=True),meta)
        if external:
            # One bounded central read snapshot and one SHA per pack, not a
            # new SQLite connection and schema inspection per sentence.
            if expected is None:
                allowed=set().union(*(b["deps"] for b in self._bindings.values())) if self._bindings else set()
                _need(external<=allowed,"中央包不属于任何挂载")
            meta=self._legacy.metadata(external);_need(set(meta)==external,"中央挂载压缩包缺失")
            with self._legacy._read() as src:
                for pk,value in meta.items():result[pk]=(self._legacy._verify(src,value,return_bytes=True),value)
        _need(set(result)==ids and (expected is None or all(result[p][1]==expected[p] for p in ids)),"原语料包几何或字节目录变化")
        return result

    def read_packs(self,ids):
        with self._locked() as db:return self._read_packs_locked(db,ids)

    def recipe_bytes(self,owner,generation):
        with self._locked() as db:
            record=self._manifest_record(db,owner)
            _need(record["manifest"]["pool_generation"]==generation,"当前挂载朗读位置变化")
            return record,self._read_packs_locked(db,record["packs"],expected=record["packs"])

    def read_owner_asset(self,owner,position):
        with self._locked() as db:
            m,doc=self._owner_body(db,owner);parts=m["pool"]["parts"]
            _need(type(position) is int and 0<=position<len(parts),"无效句子语料位置")
            a=dict(doc["assets"][parts[position]["asset_id"]]);raw,meta=self._read_pack_locked(db,a["pack"])
            _need(meta==doc["packs"][a["pack"]],"挂载包已知元数据变化")
            return raw,a,meta

    def _manifest_record(self,db,owner):
        m,doc=self._owner_body(db,owner);bid,remote,local,ix=self._owners[owner]
        b=self._bindings[bid]["row"];source=doc["packs"];parts=[];assets={};packs={}
        for part in m["pool"]["parts"]:
            a=doc["assets"][part["asset_id"]];p=source[a["pack"]];assets[a["id"]]=a;packs[p["id"]]=p
            parts.append(dict(asset_id=a["id"],pack=p["id"],bytes=p["bytes"],full_pack=(a["start"]==0 and a["count"]==p["count"])))
        generation=tr.digest(tr.dumps([owner,m.get("remote_generation",""),m["pool"],m["source_chapter_md5"]]))
        identity=db.execute("SELECT * FROM scope_identity WHERE scope=?",(b["scope"],)).fetchone()
        _need(identity is not None,"挂载本地书籍身份缺失")
        m=dict(m,storage_kind=KIND,pool_owner=owner,pool_generation=generation,source_book_id=b["book_id"],source_book_md5=b["book_md5"],source_variant_id=b["variant"],mount_scope=b["scope"],mount_revision=b["revision"],variant_id=b["variant"])
        return s._json(tr.dumps(dict(owner=owner,manifest=m,parts=parts,assets=assets,packs=packs,local_identity=dict(identity))))

    def manifest_record(self,scope,chapter,chunk):
        scope=self._scope(str(scope))
        with self._locked() as db:
            editions=[ed for ed in self._scope_source if ed[0]==scope]
            _need(len(editions)<=1,"音色目录挂载版本冲突")
            if not editions:return None
            oid=dc._owner(editions[0],chapter,chunk)
            return self._manifest_record(db,oid) if oid in self._owners else None

    def manifest_at(self,scope,chapter,chunk):
        rec=self.manifest_record(scope,chapter,chunk)
        return rec["manifest"] if rec else None

    def list_scope(self,scope):
        scope=self._scope(str(scope))
        with self._locked() as db:
            bindings=[b for b in self._bindings.values() if b["row"]["scope"]==scope]
            for b in bindings:self._check_binding_dependencies(db,b)
            owned=[(local,ix,oid) for b in bindings for oid,local,ix in b["owners"]]
            return [self._manifest_record(db,oid) for _,_,oid in sorted(owned)]

    def _stamp_locked(self,db,scope,*,delete=False):
        bindings=[b for b in self._bindings.values() if b["row"]["scope"]==scope]
        if not bindings:return None
        saved=self._dep_cache.get(scope)
        if saved is None:
            data=[];files={b["row"]["shard"] for b in bindings};external=False
            for b in bindings:
                row=b["row"];data.append((row["id"],row["shard"],sorted(b["excluded"])))
                for pk in b["deps"]:
                    if pk in self._locators:files.add(self._locators[pk]["shard"])
                    else:external=True
            saved=(data,files,external);self._dep_cache[scope]=saved
        data,files,external=saved
        file_stamps=[]
        for sid in sorted(files):
            path,_=self._shard_row(db,sid);file_stamps.append((sid,s._stamp_path(path)))
        central=[]
        if external:
            _need(self._legacy.exists(),"挂载依赖的中央包数据库缺失")
            if delete:
                # Ordinary old reference deletion may alter the WAL while
                # every pinned BLOB survives; only exact pins and metadata
                # belong to this confirmation stamp, not global DB mtime.
                for b in bindings:
                    token=db.execute("SELECT token FROM binding_tokens WHERE binding=?",(b["row"]["id"],)).fetchone()
                    deps=set(b["deps"])-self._locators.keys()
                    if deps:
                        _need(token is not None and deps<=self._legacy.pins(token[0]),"中央挂载pin变化")
                        meta=self._legacy.metadata(deps);_need(set(meta)==deps,"中央挂载包变化")
                        central.append((b["row"]["id"],token[0],tr.digest(tr.dumps(meta))))
            else:
                for p in (self._legacy.path,Path(str(self._legacy.path)+"-wal")):
                    try:
                        st=p.stat()
                        if st.st_size:central.append((p.name,st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns))
                    except FileNotFoundError:pass
        return tr.digest(tr.dumps([sorted(data),file_stamps,central]))

    def scope_stamp(self,scope):
        scope=self._scope(str(scope))
        with self._locked() as db:return self._stamp_locked(db,scope)

    def _preview_locked(self,db,scope,chapters):
        stamp=self._stamp_locked(db,scope,delete=True);chosen=None if chapters is None else set(chapters)
        if chosen is not None:_need(all(type(c) is int and c>=0 for c in chosen),"无效删除章节")
        target={oid for b in self._bindings.values() if b["row"]["scope"]==scope for oid,ch,ix in b["owners"] if chosen is None or ch in chosen}
        pack_ids=set();refs=0;survivor=set()
        for b in self._bindings.values():
            if not any(x[0] in target for x in b["owners"]):
                survivor.update(b["deps"]);continue
            for oid,ch,ix in b["owners"]:
                rec=self._manifest_record(db,oid);p=set(rec["packs"])
                if oid in target:pack_ids.update(p);refs+=len(rec["parts"])
                else:survivor.update(p)
        # Central pinned packs are shared with the old provider until its
        # own references are gone; never promise physical byte reclamation.
        dead=(pack_ids-survivor)&self._locators.keys()
        shared=pack_ids-dead
        token=tr.digest(tr.dumps([scope,stamp,None if chosen is None else sorted(chosen),sorted(target),sorted(pack_ids),sorted(shared)]))
        return dict(scope=scope,stamp=stamp,token=token,owners=sorted(target),owner_count=len(target),refs=refs,packs=len(pack_ids),shared_packs=len(shared),reclaimable_bytes=sum(self._locators[pk]["bytes"] for pk in dead),pack_ids=sorted(pack_ids),shared_pack_ids=sorted(shared),chapters=None if chosen is None else sorted(chosen))

    def preview_delete(self,scope,chapters=None):
        scope=self._scope(str(scope))
        with self._locked() as db:return self._preview_locked(db,scope,chapters)

    def _union_preview_locked(self,db,scopes):
        scopes=sorted({self._scope(str(x)) for x in scopes})
        selected={oid for b in self._bindings.values() if b["row"]["scope"] in scopes for oid,_,_ in b["owners"]}
        deps=set();live=set();refs=0
        for b in self._bindings.values():
            if b["row"]["scope"] in scopes:
                deps.update(b["deps"])
                for oid,_,_ in b["owners"]:refs+=len(self._manifest_record(db,oid)["parts"])
            else:live.update(b["deps"])
        dead=(deps-live)&self._locators.keys();shared=deps-dead
        stamps={x:self._stamp_locked(db,x,delete=True) for x in scopes}
        token=tr.digest(tr.dumps([stamps,sorted(selected),sorted(deps),sorted(shared)]))
        return dict(scopes=scopes,token=token,stamps=stamps,owners=sorted(selected),owner_count=len(selected),refs=refs,packs=len(deps),shared_packs=len(shared),reclaimable_bytes=sum(self._locators[p]["bytes"] for p in dead),pack_ids=sorted(deps),shared_pack_ids=sorted(shared))

    def preview_delete_scopes(self,scopes):
        with self._locked() as db:return self._union_preview_locked(db,scopes)

    def delete_scopes(self,scopes,token):
        with self._locked() as db:
            plan=self._union_preview_locked(db,scopes);_need(plan["token"]==token,"挂载范围已变化，请重新预览")
            result=self._delete_selected_locked(db,plan["owners"])
            for scope in plan["scopes"]:
                if not any(b["row"]["scope"]==scope for b in self._bindings.values()):db.execute("DELETE FROM scope_identity WHERE scope=?",(scope,))
            return dict(result,refs=plan["refs"],shared_packs=plan["shared_packs"],reclaimable_bytes=plan["reclaimable_bytes"])

    def delete_positions(self,scope,token,chapters=None):
        scope=self._scope(str(scope))
        with self._locked() as db:
            plan=self._preview_locked(db,scope,chapters);_need(plan["token"]==token,"挂载数据已变化，请重新预览")
            result=self._delete_selected_locked(db,plan["owners"])
            if not any(b["row"]["scope"]==scope for b in self._bindings.values()):
                db.execute("DELETE FROM scope_identity WHERE scope=?",(scope,))
            return dict(result,refs=plan["refs"],shared_packs=plan["shared_packs"],reclaimable_bytes=plan["reclaimable_bytes"])

    def scope_identity(self,scope):
        scope=self._scope(str(scope))
        with self._locked() as db:
            row=db.execute("SELECT * FROM scope_identity WHERE scope=?",(scope,)).fetchone()
            return dict(row) if row else None

    def scopes_under(self,root):
        root=Path(root).resolve()
        _need(root==self.scope_root or root.is_relative_to(self.scope_root),"作用域根不在Reader范围")
        with self._locked():
            return sorted({b["row"]["scope"] for b in self._bindings.values() if Path(b["row"]["scope"]).is_relative_to(root)})

    def index_for_scope(self,scope,index=None,*,records=None):
        records=self.list_scope(scope) if records is None else records
        _need(all(r["manifest"]["mount_scope"]==str(Path(scope).resolve()) for r in records),"传入挂载元数据范围错误")
        if not records:
            if index is None:return None
            return dict(index,chapters=[dict(c,chunks=rows) for c in index.get("chapters") or []
                if (rows:=[x for x in c.get("chunks") or [] if x.get("storage_kind")!=KIND])])
        source=records[0]["manifest"]
        doc=dict(index or {})
        for k,v in (("book_id",source["source_book_id"]),("book_md5",source["source_book_md5"]),("variant_id",source["source_variant_id"])):
            _need(not doc.get(k) or doc[k]==v,"旧兼容目录索引与权威挂载身份不同")
            doc[k]=v
        doc.setdefault("version",1);doc.setdefault("voice_id",source.get("voice_id") or source["source_variant_id"]);doc.setdefault("voice_name",source.get("voice_name") or "默认音色")
        alive={(r["manifest"]["chapter"],r["manifest"]["chunk"]) for r in records}
        chapters={r["index"]:dict(r,chunks=[x for x in r.get("chunks") or [] if x.get("storage_kind")!=KIND or (r["index"],x.get("index")) in alive]) for r in doc.get("chapters") or []}
        for rec in records:
            m=rec["manifest"];ch=m["chapter"];ix=m["chunk"]
            c=chapters.setdefault(ch,dict(index=ch,title="第%d章"%(ch+1),md5=m["source_chapter_md5"],remote_index=m["remote_chapter"],chunks=[]))
            _need(c.get("md5")==m["source_chapter_md5"],"目录章节MD5冲突")
            stem=f"c{ch:04d}-{ix:03d}";row=dict(index=ix,first=m["first"],count=m["count"],duration_ms=m["duration_ms"],bytes=m.get("bytes") or m.get("logical_bytes") or 0,file=stem+_fmt_ext(m.get("format") or "opus"),manifest=stem+".json",sample=str((m.get("segments") or [{}])[0].get("text",""))[:200],storage_kind=KIND,format=m.get("format") or "opus")
            old=next((x for x in c["chunks"] if x.get("index")==ix),None)
            if old:
                _need((old.get("first"),old.get("count"))==(row["first"],row["count"]),"已有目录句位重叠")
                c["chunks"].remove(old)
            c["chunks"].append(row)
        doc["chapters"]=sorted((dict(c,chunks=sorted(c["chunks"],key=lambda x:x["index"])) for c in chapters.values() if c["chunks"]),key=lambda x:x["index"])
        return doc


def _configured():
    from .server import _reader_pool_roots
    root=_reader_pool_roots()[0].resolve()
    data=Path(os.environ.get("EBOOK_DATA_DIR") or Path(__file__).resolve().parent.parent/"data").expanduser().resolve()
    # Reader's data root is data/reader in unified service.
    return root,data/"reader"/"readaloud"


def open_catalog(create=False):
    pool,scope_root=_configured();path=pool/"direct-shards"
    marker=path/".ebook-shard-experiment"
    if not marker.is_file():
        if not create:return None
        _need(enabled(),"直接挂载生产功能尚未通过启用门槛")
    # Existing mounts remain readable even after disabling *new* downloads.
    with _guard:
        key=str(path)
        if key not in _handles:
            cat=ProductionShardCatalog(pool,scope_root)
            out=cat.recover()
            _need(not out["blocked"],"直接挂载日志恢复存在阻塞")
            _handles[key]=cat
        return _handles[key]


def _get_scope(scope):
    pool,root=_configured()
    try:
        p=Path(scope).resolve()
        if p==root or not p.is_relative_to(root):return None
    except (OSError,ValueError):return None
    return open_catalog()


def scope_stamp(scope):
    cat=_get_scope(scope)
    return cat.scope_stamp(str(Path(scope).resolve())) if cat else None

def list_scope(scope):
    cat=_get_scope(scope)
    return cat.list_scope(str(Path(scope).resolve())) if cat else []

def manifest_at(scope,chapter,chunk):
    cat=_get_scope(scope)
    return cat.manifest_at(str(Path(scope).resolve()),chapter,chunk) if cat else None

def read_manifest(path):
    p=Path(path);m=CHUNK_RE.fullmatch(p.name)
    return manifest_at(p.parent,int(m.group(1)),int(m.group(2))) if m else None

def index_for_scope(scope,index=None,*,records=None):
    cat=_get_scope(scope)
    if cat:return cat.index_for_scope(str(Path(scope).resolve()),index,records=records)
    if index and any(x.get("storage_kind")==KIND for ch in index.get("chapters") or [] for x in ch.get("chunks") or []):
        raise s.ShardError("目录声明存在直接挂载但权威目录缺失")
    return index

def scope_identity(scope):
    cat=_get_scope(scope)
    return cat.scope_identity(str(Path(scope).resolve())) if cat else None

def scopes_under(root):
    _,scope_root=_configured();p=Path(root).resolve()
    if p!=scope_root and not p.is_relative_to(scope_root):return []
    cat=open_catalog()
    return cat.scopes_under(p) if cat else []

@contextmanager
def central_write_guard(poolroot):
    """Serialize local central inserts against new missing-pack claims.
    The transient callback is installed only when a direct catalogue exists.
    No per-pack persistent central locator/duplicate is created.
    """
    root=Path(poolroot).resolve();path=root/"direct-shards"/".ebook-shard-experiment"
    if not path.is_file():
        yield None;return
    configured,_=_configured()
    _need(root==configured,"未配置的直接挂载目录拒绝中央写入")
    cat=open_catalog();_need(cat is not None,"直属挂载目录不可用")
    with cat._locked() as db:
        def conflict(pk):
            return int(pk in cat._locators or db.execute("SELECT 1 FROM claims WHERE pack=?",(pk,)).fetchone() is not None)
        yield conflict

def preview_delete(scope,chapters=None):
    cat=_get_scope(scope)
    return cat.preview_delete(str(Path(scope).resolve()),chapters) if cat else None

def delete_positions(scope,token,chapters=None):
    cat=_get_scope(scope)
    _need(cat is not None,"挂载目录不可用")
    return cat.delete_positions(str(Path(scope).resolve()),token,chapters)

def preview_delete_scopes(scopes):
    cat=open_catalog()
    return cat.preview_delete_scopes(scopes) if cat else None

def delete_scopes(scopes,token):
    cat=open_catalog();_need(cat is not None,"挂载目录不可用")
    return cat.delete_scopes(scopes,token)

def materialize(manifest,dest):
    """Read context-owned bytes in bounded batches, preserve source gap/gain."""
    cat=open_catalog();_need(cat is not None,"挂载目录不可用")
    try:from novel_tts.platform import audio
    except ImportError:from synthesis.src.novel_tts.platform import audio
    import numpy as np
    record,raws=cat.recipe_bytes(manifest["pool_owner"],manifest["pool_generation"])
    current=record["manifest"];recipe=current["pool"]
    _need((current["mount_scope"],current["chapter"],current["chunk"])==(manifest["mount_scope"],manifest["chapter"],manifest["chunk"]),"挂载读取位置变化")
    out=np.zeros(recipe["count"],dtype=np.float32);decoded={}
    for pk,(raw,p) in raws.items():
        decoded[pk]=cat._pcm_decoder.decode(pk,raw,p["rate"],p["count"],p["format"])
    for part in recipe["parts"]:
        a=record["assets"][part["asset_id"]];n=part["count"]
        piece=decoded[a["pack"]][a["start"]:a["start"]+a["count"]]
        _need(len(piece)==n,"原语料样本位置不符")
        out[part["start"]:part["start"]+n]=piece
    dest=Path(dest);dest.parent.mkdir(parents=True,exist_ok=True)
    temp=dest.with_name(dest.name+".mount-"+os.urandom(8).hex()+".wav")
    try:
        temp.write_bytes(audio.to_wav_bytes(out*np.float32(recipe["gain"]),recipe["sample_rate"]))
        os.replace(temp,dest)
    finally:
        if temp.exists():temp.unlink()
    return dest
