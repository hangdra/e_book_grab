"""Explicit, identity-pinned deletion of a Reader's historical local audio scope.

Never use the current-version chapter deletion API or a directory-wide removal.
Preview is read only; delete stages exactly authorized paths and releases only
their proven owner/generation occurrences and newly unreferenced assets.
"""
from __future__ import annotations

from contextlib import contextmanager, closing, ExitStack
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
import threading
import time
from collections import OrderedDict

from .server import ApiError, AUDIO_EXTENSIONS, _reader_pool_roots, atomic_write_bytes, is_within, read_json_file
from . import historical_audio as history
from .local_pool_migration import _safe_file, _json, _owner, MD5, KIND
from .manage_catalog import reader_row
from synthesis.src.novel_tts.services.identity import book_md5

_TTL=300
_MAX_TOKENS=64


def _encode(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode("utf8")


def _digest(value):return hashlib.sha256(_encode(value)).hexdigest()


def _sha(path):
    h=hashlib.sha256()
    with path.open("rb") as f:
        for data in iter(lambda:f.read(1024*1024),b""):h.update(data)
    return h.hexdigest()


def _stamp(path):
    try:st=path.lstat()
    except FileNotFoundError:return None
    if path.is_symlink() or not path.is_file() or st.st_nlink!=1:
        raise ValueError("历史文件是链接、共享硬链接或非普通文件")
    return st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns


def _file(path,role):
    before=_stamp(path)
    if before is None:return dict(path=str(path),role=role,stamp=None,sha256=None)
    sha=_sha(path)
    if _stamp(path)!=before:raise ValueError("历史文件在预览期间变化")
    return dict(path=str(path),role=role,stamp=list(before),sha256=sha)


def _check_files(files,*,hashes=False):
    for item in files:
        p=Path(item["path"]);stamp=_stamp(p)
        if (list(stamp) if stamp is not None else None)!=item["stamp"]:
            raise ValueError("历史文件在预览后变化，请重新预览")
        if hashes and stamp is not None and _sha(p)!=item["sha256"]:
            raise ValueError("历史文件内容在预览后变化，请重新预览")


def _current(shelf,work_id):
    row,header,_=reader_row(shelf,work_id)
    if (not header or not header.get("complete") or not header.get("revision") or
        not MD5.fullmatch(str(header.get("book_md5") or "")) or not header.get("book_id")):
        raise ApiError(409,"当前权威电子书身份尚未核验，无法删除历史语料")
    row=dict(row,book_id=header["book_id"],book_md5=header["book_md5"],revision=header["revision"])
    row["content"]=dict(row.get("content") or {},book_md5=header["book_md5"])
    return row,dict(work_id=header["work_id"],book_id=header["book_id"],
                    book_md5=header["book_md5"],revision=header["revision"])


def _no_other_owners(shelf,book,folder):
    doc=read_json_file(shelf.books_file,{})
    for row in [*(doc.get("books") or []),*(doc.get("legacy_audio_views") or [])]:
        if not isinstance(row,dict):continue
        if str(row.get("canonical_ref") or row.get("id"))==str(book["id"]):continue
        for value in [row.get("audio_dir"),*(row.get("previous_audio_dirs") or [])]:
            root=shelf.resolve_user_path(value)
            if root and (is_within(folder,root) or is_within(root,folder)):
                raise ValueError("其他电子书仍引用同一历史目录，不自动删除")


def _voice_key(shelf,book,folder):
    root=shelf.resolve_audio(book)
    if root and folder==root.resolve():return "legacy"
    if folder.parent.name=="voices":return "voices/"+folder.name
    # A previous owned audio root; scope_id, not this display label, selects it.
    return "legacy/"+folder.name


def _candidate(shelf,book,scope_id):
    if not isinstance(scope_id,str) or len(scope_id)!=64:raise ApiError(404,"历史语料范围不存在")
    row=next((v for v in history._candidates(shelf,book) if v[0]==scope_id),None)
    if row is None:raise ApiError(404,"历史语料已变化、已删除或不属于该书")
    _,folder,index,_=row
    if index.get("book_id")==book["book_id"] or index.get("book_md5")==book["book_md5"]:
        raise ApiError(409,"此范围属于当前电子书，不允许作为历史删除")
    _no_other_owners(shelf,book,folder)
    if any(p.is_dir() and p.name.startswith(".historical-delete-") for p in folder.iterdir()):
        raise ApiError(409,"发现待核验的中断删除目录，保留所有剩余数据")
    return folder,index


def _manifest_paths(folder,index):
    """Validate names and precise ownership before touching file or DB state."""
    rows=[];used=set();chapters=set()
    for ch in index.get("chapters") or []:
        ci=ch.get("index")
        if type(ci) is not int or ci<0 or ci in chapters or not MD5.fullmatch(str(ch.get("md5") or "")):
            raise ValueError("旧章位置或章 MD5 无效")
        chapters.add(ci);positions=set();end=0
        for ck in sorted(ch.get("chunks") or [],key=lambda c:c.get("first",-1)):
            n=ck.get("count");first=ck.get("first");pos=ck.get("index")
            if (type(n) is not int or n<=0 or type(first) is not int or first<end or
                type(pos) is not int or pos<0 or pos in positions):
                raise ValueError("旧块分句位置或计数无效")
            positions.add(pos);end=first+n
            mp=_safe_file(folder,ck.get("manifest"),manifest=True,required=False)
            ap=_safe_file(folder,ck.get("file"),required=False)
            if mp.stem!=ap.stem or ap.suffix.lower() not in AUDIO_EXTENSIONS or mp in used or ap in used:
                raise ValueError("旧索引块文件名不唯一")
            # Names must correspond to the exact indexed chapter and chunk.
            from .server import CHUNK_JSON_RE
            parsed=CHUNK_JSON_RE.fullmatch(mp.name)
            if not parsed or (int(parsed.group(1)),int(parsed.group(2)))!=(ci,pos):
                raise ValueError("旧块文件名与章节/块位置不同")
            used.update((mp,ap));rows.append((ch,ck,mp,ap))
    if not rows:raise ValueError("旧索引没有可核验的块")
    # An alternate same-stem audio file not named in the index is ambiguous.
    for _,_,mp,ap in rows:
        for ext in AUDIO_EXTENSIONS:
            alt=mp.with_suffix(ext)
            if alt!=ap and (alt.exists() or alt.is_symlink()):
                raise ValueError("存在未在旧索引声明的同名音频，保留原件")
    return rows


def listing(shelf,work_id):
    book,identity=_current(shelf,work_id);out=[]
    for token,folder,index,_ in history._candidates(shelf,book):
        row=dict(scope_id=token,book_id=index["book_id"],book_md5=index["book_md5"],
                 voice_key=_voice_key(shelf,book,folder),voice_id=index.get("voice_id") or "",
                 voice_name=index.get("voice_name") or index.get("voice_id") or "旧音色",
                 variant_id=index.get("variant_id"),chapters=len(index["chapters"]),chunks=0,
                 physical_bytes=0,virtual_chunks=0,missing_chunks=0,residual_only=False,can_preview=False,reason="")
        try:
            _candidate(shelf,book,token)
            rows=_manifest_paths(folder,index);row["chunks"]=len(rows)
            for _,_,mp,ap in rows:
                ast=_stamp(ap);mst=_stamp(mp)
                if ast:row["physical_bytes"]+=ast[1]
                if mst and _json(mp).get("storage_kind")==KIND:row["virtual_chunks"]+=1
                elif not ast:row["missing_chunks"]+=1
            row["residual_only"]=row["missing_chunks"]==len(rows) and all(not mp.exists() and not ap.exists() for _,_,mp,ap in rows)
            row["can_preview"]=True
            if row["missing_chunks"] and not row["residual_only"]:
                row.update(can_preview=False,reason="部分旧语料文件缺失，无法安全核验完整历史范围")
        except (OSError,ValueError,TypeError,KeyError,ApiError) as exc:
            row["reason"]=str(getattr(exc,"message",exc))
        out.append(row)
    pending=[]
    for folder in history._root_folders(shelf,book):
        for p in folder.iterdir():
            if not p.name.startswith(".historical-delete-") or not p.is_dir() or p.is_symlink():continue
            try:
                journal=_json(p/"journal.json")
                pending.append(dict(scope_id=journal.get("scope"),phase=journal.get("phase"),
                                    remaining_files=sum(isinstance(v,dict) and (p/Path(v.get("path") or "").name).is_file() for v in journal.get("files") or []),
                                    reason="发现中断的历史删除暂存，未自动清理；请核验后处理"))
            except (ValueError,OSError,TypeError):
                pending.append(dict(phase="unknown",reason="旧删除暂存记录不完整，保留全部原件"))
    return dict(scopes=out,current=identity,pending_cleanup=pending)


def _pools():
    roots=[]
    for root in _reader_pool_roots():
        p=(Path(root)/"pool.sqlite3").resolve()
        if p.is_file() and p not in roots:roots.append(p)
    return roots


def _connect(path,readonly=True):
    db=sqlite3.connect(path.as_uri()+"?mode=ro" if readonly else str(path),uri=readonly,timeout=5)
    db.row_factory=sqlite3.Row
    db.execute("PRAGMA temp_store=MEMORY")
    if not readonly:db.execute("PRAGMA foreign_keys=ON")
    return db


def _temp_values(db,name,ddl,rows):
    db.execute("DROP TABLE IF EXISTS temp."+name)
    db.execute("CREATE TEMP TABLE "+name+"("+ddl+")")
    if rows:
        width=len(rows[0])
        db.executemany("INSERT INTO "+name+" VALUES("+",".join("?" for _ in range(width))+")",rows)


def _db_report(db,owners,expected,part_checks):
    """Exact SQL snapshot of target and all live refs to target assets/packs."""
    _temp_values(db,"hd_owners","owner TEXT PRIMARY KEY",[(x,) for x in sorted(owners)])
    actual=[tuple(r) for r in db.execute("""SELECT r.owner,r.generation,r.position,r.asset FROM hd_owners t CROSS JOIN refs r ON r.owner=t.owner ORDER BY r.owner,r.generation,r.position""")]
    if actual!=sorted(expected):raise ValueError("共享数据库旧范围引用与清单不一致或存在额外代次")
    assets=sorted({r[3] for r in expected})
    if not assets:
        return dict(asset_refs=0,unique_assets=0,shared_assets=0,reclaimable_assets=0,reclaimable_packs=0,
                    reclaimable_blob_bytes=0,asset_ids=[],pack_ids=[],signature=_digest(actual))
    _temp_values(db,"hd_assets","asset TEXT PRIMARY KEY",[(a,) for a in assets])
    metadata=[tuple(r) for r in db.execute("""SELECT a.id,a.pack,a.start,a.count,a.raw_hash,a.decoded_hash,
            p.rate,p.count,p.format,p.bitrate,p.bytes FROM hd_assets t CROSS JOIN assets a ON a.id=t.asset
            CROSS JOIN packs p ON p.id=a.pack ORDER BY a.id""")]
    if {row[0] for row in metadata}!=set(assets):raise ValueError("历史语料资产或BLOB缺失")
    for aid,pack,start,count,raw,dec,rate,pack_count,fmt,bitrate,n in metadata:
        if not 0<=start<start+count<=pack_count or n<=0 or any(
            (count,rate)!=(samples,sample_rate) for samples,sample_rate in part_checks[aid]):
            raise ValueError("历史语料资产采样位置不一致")
    outside=[tuple(r) for r in db.execute("""SELECT r.asset,r.owner,r.generation,r.position FROM hd_assets t CROSS JOIN refs r ON r.asset=t.asset LEFT JOIN hd_owners o ON o.owner=r.owner
                WHERE o.owner IS NULL ORDER BY r.asset,r.owner,r.generation,r.position""")]
    staging=[tuple(r) for r in db.execute("""SELECT s.asset,s.token FROM hd_assets t CROSS JOIN staged s ON s.asset=t.asset ORDER BY s.asset,s.token""")]
    pending=[tuple(r) for r in db.execute("""SELECT p.asset,p.owner,p.generation,p.sentence,p.part FROM hd_assets t CROSS JOIN pending_parts p ON p.asset=t.asset ORDER BY p.asset,p.owner,p.generation,p.sentence,p.part""")]
    shared={r[0] for r in outside+staging+pending};discard=set(assets)-shared
    packs=sorted({r[1] for r in metadata})
    _temp_values(db,"hd_packs","pack TEXT PRIMARY KEY",[(a,) for a in packs])
    memberships=[tuple(r) for r in db.execute("""SELECT a.pack,a.id,p.bytes FROM hd_packs t CROSS JOIN assets a ON a.pack=t.pack
                    CROSS JOIN packs p ON p.id=a.pack ORDER BY a.pack,a.id""")]
    members={}
    for pack,aid,n in memberships:members.setdefault(pack,set()).add(aid)
    safe_packs={pack for pack,ids in members.items() if ids<=discard}
    pack_bytes={p:n for p,_,n in memberships}
    signature=_digest([actual,metadata,outside,staging,pending,memberships])
    return dict(asset_refs=len(actual),unique_assets=len(assets),shared_assets=len(shared),reclaimable_assets=len(discard),
                reclaimable_packs=len(safe_packs),reclaimable_blob_bytes=sum(pack_bytes[p] for p in safe_packs),
                asset_ids=sorted(discard),pack_ids=sorted(safe_packs),signature=signature)


def _declared_source(m,index,ch):
    """Modern explicit source proof must never contradict the selected old index.

    True means a modern manifest pins its exact historical book+chapter and
    can prove even a partial tail. Older blocks can still prove a complete
    chapter or an explicitly sparse indexed scope via their own geometry.
    """
    expected_book=index["book_id"];expected_digest=index["book_md5"];expected_ch=ch["md5"]
    for field,value in (("book_id",expected_book),("source_book_id",expected_book),
                        ("book_md5",expected_digest),("source_book_md5",expected_digest),
                        ("chapter_md5",expected_ch),("source_chapter_md5",expected_ch)):
        if m.get(field) and m[field]!=value:
            raise ValueError("旧索引与清单声明的来源书籍/章节版本不一致")
    proof=m.get("legacy_reader_migration") or {}
    if proof:
        prior=(proof.get("current_book_md5"),proof.get("current_chapter_md5")) if proof.get("current_book_md5") else (
               proof.get("old_book_md5"),proof.get("old_chapter_md5"))
        if (prior[0] and prior[0]!=expected_digest) or (prior[1] and prior[1]!=expected_ch):
            raise ValueError("旧索引与迁移来源证明不一致")
        if prior==(expected_digest,expected_ch):return True
    return bool(m.get("source_book_id")==expected_book and m.get("source_chapter_md5")==expected_ch)


def _explicit_incomplete(row, end, fields):
    if row.get("complete") is False or row.get("partial") is True:
        return True
    return any(type(row.get(k)) is int and row[k]>end for k in fields)


def _proof(shelf,book,identity,scope_id):
    folder,index=_candidate(shelf,book,scope_id)
    rows=_manifest_paths(folder,index)
    files=[_file(folder/"index.json","index")]
    if _json(folder/"index.json")!=index or files[0]["stamp"] is None:
        raise ValueError("历史索引在预览中变化")
    owners={_owner(mp) for _,_,mp,_ in rows}
    expected=[];checks={};virtual=0;missing=0
    # Read each indexed path, including verified absence, exactly once for the
    # deletion plan. No unindexed files nor descendants enter the plan.
    state={}
    for ch,ck,mp,ap in rows:
        fm=_file(mp,"manifest");fa=_file(ap,"physical");files.extend((fm,fa))
        state[mp]=(fm,fa)
        if fm["stamp"] is None and fa["stamp"] is None:missing+=1
    residual=missing==len(rows)
    if missing and not residual:raise ValueError("部分旧语料丢失，不能确认整套历史范围")
    geometry_proof="residual_index" if residual else "full_history"
    if not residual:
        old_chapters=[];fully_pinned=True;book_sparse=False;chapters_complete=True
        by_ch={}
        for ch,ck,mp,ap in rows:by_ch.setdefault(ch["index"],[]).append((ck,mp,ap))
        for ci,ch in enumerate(sorted(index["chapters"],key=lambda c:c["index"])):
            if ch["index"]!=ci:book_sparse=True
            blocks=by_ch.get(ch["index"],[]);texts=[];end=0;sparse=False;chapter_pinned=bool(blocks)
            for ck,mp,ap in blocks:
                m=_json(mp);fm,fa=state[mp]
                if fm["stamp"] is None or _sha(mp)!=fm["sha256"]:raise ValueError("历史清单缺失或在核验中改变")
                pinned=_declared_source(m,index,ch);chapter_pinned=chapter_pinned and pinned
                from .book_audio_cleanup import _deletion_geometry
                rate,total,groups=_deletion_geometry(m,ch,ck,index,pinned)
                if ck["first"]!=end or len(groups)!=ck["count"]:sparse=True
                end=ck["first"]+ck["count"]
                vm=history._check_file(folder,ck,mp,ap,rate,total,m)
                if vm is not None:
                    virtual+=1;owner=_owner(mp);generation=m.get("pool_generation");recipe=m["pool"]
                    if recipe.get("version")!=1 or not math.isfinite(float(recipe.get("gain"))) or float(recipe["gain"])<0:
                        raise ValueError("共享池旧块配方版本或增益无效")
                    sample_end=0
                    for i,p in enumerate(recipe.get("parts") or []):
                        aid=str(p.get("asset_id") or "");start=p.get("start");n=p.get("count")
                        if (not aid or type(start) is not int or type(n) is not int or
                            start<sample_end or n<=0 or start+n>total):
                            raise ValueError("共享池资产 ID 或整数采样位置无效")
                        sample_end=start+n
                        checks.setdefault(aid,[]).append((n,rate))
                        expected.append((owner,generation,i,aid))
                    if not recipe.get("parts"):raise ValueError("共享池旧块没有有效资产")
                    if fa["stamp"] is not None:
                        proof=m.get("legacy_reader_migration") or {}
                        if (proof.get("source_name")!=ap.name or proof.get("source_sha256")!=fa["sha256"] or
                            proof.get("source_bytes")!=fa["stamp"][1]):
                            raise ValueError("虚拟块旁的实体文件未证实为这个旧版本原件")
                texts.extend(g["text"] for g in groups)
            fully_pinned=fully_pinned and chapter_pinned
            from .bookid import chapter_md5
            exact_chapter=bool(texts and not sparse and chapter_md5(texts)==ch["md5"])
            if not exact_chapter:
                if not (sparse or chapter_pinned or _explicit_incomplete(ch,end,("sentence_count","sentences","total_sentences"))):
                    raise ValueError("旧章正文MD5不符，且无可靠部分下载/来源证明")
                chapters_complete=False
            old_chapters.append(dict(index=ch["index"],title=ch.get("title") or "",sentences=texts))
        exact_book=bool(old_chapters and not book_sparse and chapters_complete and
                        book_md5({str(c["index"]):c for c in old_chapters})==index["book_md5"])
        if not exact_book:
            if not (book_sparse or not chapters_complete or fully_pinned or
                    _explicit_incomplete(index,len(old_chapters),("total_chapters","chapter_count"))):
                raise ValueError("历史整书分句MD5无法核验，且无可靠部分下载/来源证明")
            # Explicit deletion targets only independently validated occurrences.
            # Never use partial geometry as a historical playback assertion.
            geometry_proof="indexed_partial"
    _check_files(files)
    # Reader uses the first existing configured asset pool. Any duplicate
    # occurrence in another legacy pool is ambiguous and blocks deletion.
    pools=_pools();report=None;pool_path=None
    for p in pools:
        with closing(_connect(p)) as db:
            db.execute("BEGIN")
            if report is None:
                report=_db_report(db,owners,expected,checks);pool_path=p
            else:
                _db_report(db,owners,[],{})
    if report is None:
        if expected:raise ValueError("本机共享语料数据库缺失")
        report=dict(asset_refs=0,unique_assets=0,shared_assets=0,reclaimable_assets=0,reclaimable_packs=0,
                    reclaimable_blob_bytes=0,asset_ids=[],pack_ids=[],signature=_digest([]))
    physical=[v for v in files if v["role"]=="physical" and v["stamp"] is not None]
    manifests=[v for v in files if v["role"]=="manifest" and v["stamp"] is not None]
    summary=dict(scope_id=scope_id,book_id=index["book_id"],book_md5=index["book_md5"],
        voice_key=_voice_key(shelf,book,folder),voice_id=index.get("voice_id") or "",voice_name=index.get("voice_name") or "",
        variant_id=index.get("variant_id"),chapters=len(index["chapters"]),chunks=len(rows),physical_files=len(physical),
        physical_bytes=sum(v["stamp"][1] for v in physical),manifest_files=len(manifests),
        metadata_bytes=sum(v["stamp"][1] for v in files if v["role"]!="physical" and v["stamp"] is not None),
        virtual_chunks=virtual,missing_chunks=missing,residual_only=residual,can_delete=True,
        geometry_proof=geometry_proof,partial_geometry=geometry_proof=="indexed_partial")
    summary.update({k:v for k,v in report.items() if k not in ("asset_ids","pack_ids","signature")})
    stamp=_digest([identity,str(folder),scope_id,geometry_proof,sorted(files,key=lambda f:f["path"]),str(pool_path),report["signature"]])
    return dict(summary=summary,stamp=stamp,folder=folder,files=files,owners=owners,refs=sorted(expected),
                part_checks=checks,report=report,pool_path=pool_path,identity=identity)


@contextmanager
def _idle(shelf,*,delete=False):
    with ExitStack() as stack:
        # Nonblocking: do not wait on or interfere with active download,
        # migration or edit workflows.
        for lock in [shelf.sync_guard,*( [shelf.lock,getattr(getattr(shelf,"canonical_service",None),"_state_lock",None)] if delete else [])]:
            if lock is None:continue
            if not lock.acquire(blocking=False):raise ApiError(409,"阅读数据正在处理，请结束后重新预览")
            stack.callback(lock.release)
        if shelf._running_sync_jobs_locked() or shelf._queued_sync_jobs_locked():
            raise ApiError(409,"有朗读同步/合成任务运行或等待中，请结束后再删除")
        shelf._check_pool_migration_idle()
        yield


class Gateway:
    def __init__(self,shelf):
        self.shelf=shelf;self.tokens=OrderedDict();self.lock=threading.RLock()

    def scopes(self,work_id):
        return listing(self.shelf,work_id)

    def preview(self,work_id,scope_id):
        with _idle(self.shelf):pass
        book,current=_current(self.shelf,work_id)
        try:plan=_proof(self.shelf,book,current,scope_id)
        except (OSError,ValueError,TypeError,KeyError,sqlite3.Error) as exc:raise ApiError(409,"历史范围无法核验："+str(exc)) from exc
        with _idle(self.shelf):
            _,fresh=_current(self.shelf,work_id)
            if fresh!=current:raise ApiError(409,"当前电子书刚刚变化，请重新预览")
        token=secrets.token_urlsafe(32);expires=time.time()+_TTL
        with self.lock:
            for k,v in list(self.tokens.items()):
                if v["expires"]<=time.time():self.tokens.pop(k,None)
            while len(self.tokens)>=_MAX_TOKENS:self.tokens.popitem(last=False)
            self.tokens[token]=dict(scope_id=scope_id,work_id=current["work_id"],stamp=plan["stamp"],expires=expires)
        return dict(plan["summary"],token=token,expires_at=int(expires))

    def delete(self,work_id,payload):
        if payload.get("confirm") is not True:raise ApiError(400,"必须明确确认删除历史语料范围")
        token=payload.get("token");scope_id=payload.get("scope_id")
        if not isinstance(token,str) or not isinstance(scope_id,str):raise ApiError(400,"缺少删除预览确认")
        with self.lock:
            approved=self.tokens.pop(token,None)
        if not approved or approved["expires"]<=time.time() or approved["scope_id"]!=scope_id:
            raise ApiError(409,"历史删除预览已过期或已使用，请重新预览")
        book,current=_current(self.shelf,work_id)
        if current["work_id"]!=approved["work_id"]:raise ApiError(409,"历史删除预览不属于该书")
        # Heavy revalidation outside locks; exact file stamps and SQL refs
        # are checked once more within the final locked transaction.
        with _idle(self.shelf):pass
        try:plan=_proof(self.shelf,book,current,scope_id)
        except (OSError,ValueError,TypeError,KeyError,sqlite3.Error) as exc:raise ApiError(409,"历史范围已变化："+str(exc)) from exc
        if plan["stamp"]!=approved["stamp"]:raise ApiError(409,"历史范围、当前正文或共享引用已变化，请重新预览")
        with _idle(self.shelf,delete=True):
            book,fresh=_current(self.shelf,work_id)
            if fresh!=current:raise ApiError(409,"当前电子书已变化，请重新预览")
            try:
                folder,index=_candidate(self.shelf,book,scope_id)
                if folder!=plan["folder"]:raise ValueError("历史路径改变")
                result=_execute(plan)
            except (OSError,ValueError,TypeError,KeyError,sqlite3.Error) as exc:
                raise ApiError(409,"历史删除未完成："+str(exc)) from exc
        return result


def _execute(plan):
    _check_files(plan["files"])
    folder=plan["folder"];path=plan["pool_path"];r=plan["report"];db=None;stage=None;moved=[];committed=False
    try:
        if path:
            if path not in _pools():raise ValueError("本机共享池路径变化")
            db=_connect(path,False);db.execute("BEGIN IMMEDIATE")
            now=_db_report(db,plan["owners"],plan["refs"],plan["part_checks"])
            if now["signature"]!=r["signature"]:raise ValueError("共享语料引用在确认后变化")
        elif _pools():raise ValueError("共享池配置在确认后变化")
        # If another configured DB appeared, refuse before file changes.
        for other in _pools():
            if other==path:continue
            with closing(_connect(other)) as check:_db_report(check,plan["owners"],[],{})
        _check_files(plan["files"])
        stage=Path(tempfile.mkdtemp(prefix=".historical-delete-",dir=folder))
        journal=stage/"journal.json"
        exact=[v for v in plan["files"] if v["stamp"] is not None]
        # The journal is a recovery breadcrumb for an interrupted process,
        # not a backup kept on success. Only enumerated paths can be removed.
        atomic_write_bytes(journal,_encode(dict(phase="prepared",scope=plan["summary"]["scope_id"],files=exact,
                                                 references=plan["refs"],pool=str(path))))
        for item in exact:
            src=Path(item["path"]);dst=stage/src.name
            if dst.exists():raise ValueError("删除暂存路径冲突")
            if list(_stamp(src) or ())!=item["stamp"]:raise ValueError("源文件在删除前变化")
            os.rename(src,dst);moved.append((src,dst,item))
        if db is not None:
            removed=0
            for owner,generation in sorted({(v[0],v[1]) for v in plan["refs"]}):
                removed+=db.execute("DELETE FROM refs WHERE owner=? AND generation=?",(owner,generation)).rowcount
            if removed!=r["asset_refs"]:raise ValueError("旧引用数量在删除中变化")
            for aid in r["asset_ids"]:
                n=db.execute("""DELETE FROM assets WHERE id=? AND NOT EXISTS (SELECT 1 FROM refs WHERE asset=assets.id)
                    AND NOT EXISTS (SELECT 1 FROM staged WHERE asset=assets.id)
                    AND NOT EXISTS (SELECT 1 FROM pending_parts WHERE asset=assets.id)""",(aid,)).rowcount
                if n!=1:raise ValueError("独占资产仍有其他引用")
            for pack in r["pack_ids"]:
                n=db.execute("DELETE FROM packs WHERE id=? AND NOT EXISTS (SELECT 1 FROM assets WHERE pack=packs.id)",(pack,)).rowcount
                if n!=1:raise ValueError("独占压缩包仍被其他资产引用")
            db.commit()
        committed=True
    except BaseException:
        if db is not None and not committed:db.rollback()
        if not committed:
            # Restore exact original paths, index last. Never overwrite any
            # new path that appeared externally. A failed rollback keeps
            # the journal and hidden source for explicit inspection.
            for src,dst,item in reversed(moved):
                if dst.exists() and not src.exists():os.rename(dst,src)
            if stage and stage.is_dir():
                journal=stage/"journal.json"
                if all(not dst.exists() for _,dst,_ in moved):
                    if journal.exists():journal.unlink()
                    try:stage.rmdir()
                    except OSError:pass
        raise
    finally:
        if db is not None:db.close()
    # SQL commit is irreversible for the authorized old occurrences, not for
    # other references. Do not run whole-pool GC or vacuum, only clean the
    # explicitly staged files. Any OS failure is reported, never hidden.
    errors=[];removed_files=0;removed_bytes=0
    try:atomic_write_bytes(stage/"journal.json",_encode(dict(phase="committed",scope=plan["summary"]["scope_id"],
                                    files=[item for _,_,item in moved],references=plan["refs"],pool=str(path))))
    except OSError as exc:errors.append("无法写入删除完成标记："+str(exc))
    for src,dst,item in moved:
        try:
            if _sha(dst)!=item["sha256"]:raise ValueError("暂存文件发生变化，保留")
            dst.unlink();removed_files+=1;removed_bytes+=item["stamp"][1]
        except (OSError,ValueError) as exc:errors.append(src.name+": "+str(exc))
    if not errors:
        try:(stage/"journal.json").unlink();stage.rmdir()
        except OSError as exc:errors.append("删除暂存记录保留："+str(exc))
    return dict(ok=True,scope_id=plan["summary"]["scope_id"],removed_files=removed_files,removed_bytes=removed_bytes,
                released_refs=r["asset_refs"],reclaimed_assets=r["reclaimable_assets"],reclaimed_packs=r["reclaimable_packs"],
                reclaimed_blob_bytes=r["reclaimable_blob_bytes"],preserved_shared_assets=r["shared_assets"],
                residual_only=plan["summary"]["residual_only"],cleanup_errors=errors,
                cleanup_pending=bool(errors))
