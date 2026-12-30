"""Whole-book local Reader audio deletion proof; no current/old scope guessing.

The caller owns the explicit confirmation, authoritative work/MD5 stamp and
outer sync/catalogue/canonical locks. This module enumerates only that work's
owned directories, exact manifest/pending occurrences and reader clip links.
No remote request or global asset-pool garbage collection is performed.
"""
from __future__ import annotations

from contextlib import closing, contextmanager, ExitStack
from collections import defaultdict
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile

from . import historical_audio_cleanup as h
from . import historical_audio as history
from .local_pool_migration import _groups, _json, MD5, KIND
from .server import AUDIO_EXTENSIONS, ApiError, _reader_pool_roots, atomic_write_bytes, is_within, read_json_file
from .bookid import chapter_md5,sentence_md5

_PART=re.compile(r"^(?:c)?\d+-\d+(?:[-_.][A-Za-z0-9_-]+)?\.(?:part|json)$",re.I)
_ID=re.compile(r"^[A-Za-z0-9_:-]{2,160}$")


def _fail(message):raise ApiError(409,str(message))


def _identity(book,value,matched):
    ident={k:str(value.get(k) or "") for k in ("work_id","book_id","book_md5","revision")}
    if not ident["work_id"]:ident["work_id"]=str(book.get("canonical_ref") or book.get("id") or "")
    independent_match=(not book.get("canonical_ref") and str(book.get("id")) in matched)
    if ((ident["work_id"]!=str(book.get("canonical_ref") or book.get("id")) and not independent_match) or
        not ident["book_id"] or not MD5.fullmatch(ident["book_md5"]) or not ident["revision"]):
        _fail("当前电子书权威身份尚未核验")
    for key in ("book_id","book_md5","revision"):
        if book.get(key) and str(book[key])!=ident[key]:
            if not (independent_match and key in ("book_id","revision")):_fail("书籍阅读投影与当前权威身份不一致")
    return ident


def _raw_root(shelf,value):
    if not value:return None
    p=Path(str(value)).expanduser()
    if not p.is_absolute():p=shelf.dir/p
    if p.is_symlink():_fail("拒绝删除经符号链接关联的朗读目录")
    root=p.resolve();base=shelf.readaloud_dir.resolve()
    if root==base or not is_within(root,base):_fail("朗读目录不在本机阅读书库专属范围")
    # Reject links in intermediate owned paths as well.
    q=p
    while q!=shelf.dir and q!=q.parent:
        if q.is_symlink():_fail("朗读目录路径中存在符号链接")
        q=q.parent
    if root.exists() and not root.is_dir():_fail("朗读目录不是普通目录")
    return root


def _root_plan(shelf,book,ids,matched,work):
    doc=read_json_file(shelf.books_file,{})
    owned=[book]
    others=[]
    for row in [*(doc.get("books") or []),*(doc.get("legacy_audio_views") or [])]:
        if not isinstance(row,dict):continue
        rid=str(row.get("id") or "");ref=str(row.get("canonical_ref") or row.get("work_id") or rid)
        aliases={str(a) for a in row.get("legacy_ids") or []}
        if ref==work or (rid in matched and not row.get("canonical_ref")):
            owned.append(row)
        elif rid in ids or aliases.intersection(ids):
            _fail("阅读别名同时指向其他书籍，不能确认语料归属")
        else:others.append(row)
    roots=set()
    for row in owned:
        for raw in [row.get("audio_dir"),*(row.get("previous_audio_dirs") or [])]:
            p=_raw_root(shelf,raw)
            if p is not None:roots.add(p)
    for row in others:
        for raw in [row.get("audio_dir"),*(row.get("previous_audio_dirs") or []),row.get("book_path")]:
            p=shelf.resolve_user_path(raw)
            if p and any(is_within(p,r) or is_within(r,p) for r in roots):
                _fail("其他电子书仍使用相同或重叠的语料路径，拒绝删除")
    # Root nesting could make exact enumeration ambiguous.
    if any(a!=b and is_within(a,b) for a in roots for b in roots):_fail("本书历史目录嵌套，无法确认独立语料范围")
    return sorted(roots)


def _record(path,role,files):
    existing=files.get(str(path))
    if existing:
        if existing["role"]!=role:_fail("同一个语料文件被两种归属引用")
        return existing
    item=h._file(path,role)
    files[str(path)]=item
    return item


def _partial_dir(folder,files,dirs):
    if not folder.exists():return
    if folder.is_symlink() or not folder.is_dir():_fail("历史中间语料目录不是普通目录")
    dirs.add(folder)
    for p in folder.iterdir():
        if not _PART.fullmatch(p.name) or not p.is_file() or p.is_symlink():
            _fail("发现未证实归属的中间语料文件："+p.name)
        _record(p,"partial",files)


def _deletion_geometry(m,ch,ck,index,pinned):
    """Allow QC-skipped positions only in an independently proven modern scope.

    The declared chunk range is still fixed; every actual sentence/part is
    ordered, unique and falls inside it, with exact complete audio timeline.
    This is ownership proof for deletion, never playback completeness.
    """
    try:return _groups(m,ch,ck,index)
    except ValueError as original:
        if not pinned or m.get("storage_kind")!=KIND:raise
        rate=m.get("sample_rate")
        first=ck["first"];count=ck["count"]
        if (type(rate) is not int or rate!=24000 or m.get("chapter")!=ch["index"] or
            m.get("chunk")!=ck["index"] or m.get("first")!=first or m.get("count")!=count or
            m.get("voice_id")!=index.get("voice_id") or m.get("variant_id")!=index.get("variant_id") or
            (m.get("source_variant_id") and m["source_variant_id"]!=index.get("variant_id"))):
            raise original
        def sample(ms):
            if type(ms) is not int or ms<0 or ms*rate%1000:raise original
            return ms*rate//1000
        total=sample(m.get("duration_ms"))
        if total<=0 or ck.get("duration_ms")!=m.get("duration_ms"):raise original
        segs=m.get("segments")
        if not isinstance(segs,list) or not segs or len(segs)!=m.get("segment_count"):raise original
        end=0;groups=[]
        for seg in segs:
            oi=seg.get("index");start=sample(seg.get("start_ms"));n=sample(seg.get("duration_ms"))
            text=seg.get("sentence_text")
            if (type(oi) is not int or not first<=oi<first+count or end!=start or n<=0 or start+n>total or
                not isinstance(text,str) or not text.strip() or seg.get("md5")!=sentence_md5(text)):
                raise original
            if not groups or groups[-1]["index"]!=oi:
                if groups and oi<=groups[-1]["index"]:raise original
                groups.append(dict(index=oi,text=text,start=start,count=0,segments=[]))
            group=groups[-1]
            if group["text"]!=text or seg.get("part_index")!=len(group["segments"]):raise original
            group["segments"].append(seg);group["count"]+=n;end+=n
        if end!=total or any(part.get("part_count")!=len(g["segments"]) for g in groups for part in g["segments"]):raise original
        return rate,total,groups


def _scope(folder,ident,known_book_ids,files,owners,refs,checks,recipes,dirs,current_chapters):
    dirs.add(folder)
    idxpath=folder/"index.json"
    entries=list(folder.iterdir())
    if any(p.is_symlink() for p in entries):_fail("朗读目录存在链接，拒绝批量删除")
    recognized=set()
    partial=folder/"partial"
    if partial.exists():_partial_dir(partial,files,dirs);recognized.add(partial)
    if (folder/"voices").is_dir():
        if folder.parent.name=="voices":_fail("音色目录存在未核验的嵌套音色根")
        recognized.add(folder/"voices")
    for p in entries:
        if p.name==".DS_Store" and p.is_file():
            _record(p,"metadata",files);recognized.add(p)
    if not idxpath.is_file():
        extra=[p.name for p in entries if p not in recognized]
        if extra:_fail("朗读目录缺少索引，无法核验额外文件："+", ".join(extra[:3]))
        return None
    idx=_json(idxpath);index_file=_record(idxpath,"index",files);recognized.add(idxpath)
    if _json(idxpath)!=idx:_fail("朗读索引在核验中变化")
    md=str(idx.get("book_md5") or "");bid=str(idx.get("book_id") or "")
    if not MD5.fullmatch(md) or not bid or not idx.get("voice_id") or not idx.get("variant_id"):
        _fail("朗读索引缺少精确旧/新版本身份和音色")
    current=md==ident["book_md5"]
    if current and bid!=ident["book_id"] and bid not in known_book_ids:
        _fail("当前MD5朗读登记的书籍ID未核验")
    if not current and bid==ident["book_id"]:_fail("朗读书籍ID与历史MD5相互冲突")
    rows=h._manifest_paths(folder,idx) if idx.get("chapters") else []
    by_ch=defaultdict(list)
    count=0;physical=0;virtual=0;absent=0;fully_pinned=True
    for ch,ck,mp,ap in rows:
        recognized.update((mp,ap));owner=h._owner(mp)
        if owner in owners:_fail("书内两个语料范围声明同一清单owner")
        owners.add(owner);count+=1
        fm=_record(mp,"manifest",files);fa=_record(ap,"physical",files)
        if fm["stamp"] is None and fa["stamp"] is None:
            absent+=1;continue # owner absence must be independently checked in SQL
        if fm["stamp"] is None:_fail("旧音频存在但无可核验清单")
        m=_json(mp)
        if h._sha(mp)!=fm["sha256"]:_fail("语料清单发生变化")
        pinned=h._declared_source(m,idx,ch);fully_pinned=fully_pinned and pinned
        rate,total,groups=_deletion_geometry(m,ch,ck,idx,pinned)
        by_ch[ch["index"]].append((ck["first"],ck["count"],groups,pinned))
        if current and ch["index"] in current_chapters and ch["md5"]!=current_chapters[ch["index"]]:
            _fail("当前朗读章MD5与权威章节不一致")
        vm=history._check_file(folder,ck,mp,ap,rate,total,m)
        if fa["stamp"] is not None:physical+=1
        if vm is not None:
            virtual+=1;recipe=m["pool"];generation=m.get("pool_generation")
            if recipe.get("version")!=1 or not math.isfinite(float(recipe.get("gain"))) or float(recipe["gain"])<0:
                _fail("共享池语料配方版本/增益无效")
            if not isinstance(generation,str) or not generation:_fail("共享池语料代次缺失")
            end=0
            for i,part in enumerate(recipe.get("parts") or []):
                aid=str(part.get("asset_id") or "");start=part.get("start");n=part.get("count")
                if not aid or type(start) is not int or type(n) is not int or start<end or n<=0 or start+n>total:
                    _fail("共享池语料整数采样位置无效")
                end=start+n;refs.append((owner,generation,i,aid));checks[aid].append((n,rate))
            if not recipe.get("parts"):_fail("共享池语料配方为空")
            recipes.append(recipe)
            if fa["stamp"] is not None:
                proof=m.get("legacy_reader_migration") or {}
                if proof.get("source_name")!=ap.name or proof.get("source_sha256")!=fa["sha256"] or proof.get("source_bytes")!=fa["stamp"][1]:
                    _fail("虚拟语料旁边的实体文件归属未证实")
        elif fa["stamp"] is not None:
            # Exact derived Safari cache for this physically-owned source.
            ext=ap.suffix.lower()
            if ext not in (".m4a",".mp3",".wav"):
                # Added by caller with the cache root after checking ownership.
                recipes.append(dict(physical_cache_source=str(ap)))
    # A partial index does not need to be playable as a full book, but a
    # corrupted contiguous old chapter with no proof still fails closed.
    for ch in idx.get("chapters") or []:
        chunks=by_ch.get(ch["index"],[])
        if not chunks:continue
        position=0;texts=[];sparse=False;all_pinned=True
        for first,chunk_count,groups,pinned in chunks:
            if first!=position or len(groups)!=chunk_count:sparse=True
            position=first+chunk_count;texts.extend(g["text"] for g in groups);all_pinned=all_pinned and pinned
        if (not sparse and chapter_md5(texts)!=ch["md5"] and not all_pinned and
            not h._explicit_incomplete(ch,position,("sentence_count","sentences","total_sentences")) and
            len(chunks)==len(ch.get("chunks") or [])):
            _fail("旧章MD5不符且无来源或部分范围证明")
    extra=[p.name for p in entries if p not in recognized]
    if extra:_fail("朗读目录包含未由本书索引证明的其他文件："+", ".join(extra[:3]))
    return dict(book_id=bid,book_md5=md,variant_id=idx["variant_id"],voice_id=idx["voice_id"],
                current=current,chunks=count,physical=physical,virtual=virtual,absent=absent)


def _worker_guard(ident,known_ids,roots):
    """Don't delete a separately running TTS engine's registry by filesystem inference."""
    for base in {Path(r).parent.resolve() for r in _reader_pool_roots()}:
        fp=base/"books.json"
        if base.is_dir():
            for candidate in base.iterdir():
                if candidate.name=="asset-pool" or not candidate.is_dir():continue
                if candidate.is_symlink():
                    if candidate.name in known_ids:_fail("本机TTS同书目录为链接，无法确认所有权")
                    continue
                meta_path=candidate/"book.json"
                if meta_path.is_file():
                    info=_json(meta_path)
                    if (info.get("canonical_ref") or info.get("work_id"))==ident["work_id"] or info.get("id") in known_ids:
                        _fail("本机TTS存在该书的独立登记/源目录，须由Worker精确删除")
                elif candidate.name in known_ids:
                    _fail("本机TTS同书ID目录缺少权威登记，保留待核验")
        if not fp.exists():continue
        data=_json(fp)
        for bid,row in (data.get("books") or {}).items():
            raw=Path(str(row.get("dir") or ""))
            if not str(row.get("dir") or ""):continue
            folder=(raw if raw.is_absolute() else base/raw).resolve()
            meta={}
            try:meta=_json(folder/"book.json")
            except (OSError,ValueError):pass
            related=(bid in known_ids or bid==ident["book_id"] or
                     row.get("work_id")==ident["work_id"] or
                     (meta.get("canonical_ref") or meta.get("work_id"))==ident["work_id"])
            if related:
                _fail("发现本机TTS Worker独立书籍登记，需由该Worker的精确删除接口处理；不留下或猜删语料")
            if any(is_within(folder,r) or is_within(r,folder) for r in roots):
                _fail("本机TTS登记与Reader目标目录重叠")


def _pending(db,roots):
    """Select only exact, canonically constructed in-book checkpoint scopes."""
    chunks=[]
    for root in roots:
        raw=os.path.normcase(str(root.resolve()))
        prefix=(raw+os.sep).replace("\\","\\\\").replace("%","\\%").replace("_","\\_")+"%"
        rows=db.execute("""SELECT owner,generation,scope,chapter,chunk,group_hash,config_key,rate,format,bitrate
          FROM pending_chunks WHERE scope=? OR scope LIKE ? ESCAPE '\\'""",(raw,prefix)).fetchall()
        for row in rows:
            x=tuple(row);scope=Path(x[2])
            if not is_within(scope,root):continue
            rel=scope.resolve().relative_to(root.resolve()).parts
            if (scope.name!="partial" or scope.resolve()!=scope or
                not (rel==("partial",) or len(rel)==3 and rel[0]=="voices" and rel[-1]=="partial")):
                _fail("书内存在无法验证的断点scope")
            owner=hashlib.sha256(json.dumps([x[2],x[3],x[4]],separators=(",",":")).encode()).hexdigest()
            gen=hashlib.sha256(json.dumps([x[5],x[6],x[7],x[8],x[9]],ensure_ascii=False,separators=(",",":")).encode()).hexdigest()
            if (owner,gen)!=(x[0],x[1]):_fail("旧断点的owner/代次和精确路径不符")
            chunks.append(x)
    return sorted(set(chunks))


def _pool_report(db,roots,owners,refs,checks):
    # Validate published target refs using the historical exact ownership helper.
    pub=h._db_report(db,owners,refs,checks)
    pending=_pending(db,roots)
    if not pending:
        staged=(db.execute("SELECT count(*) FROM hd_assets t CROSS JOIN staged s ON s.asset=t.asset").fetchone()[0]
                if pub["unique_assets"] else 0)
        return dict(pub,pending_chunks=0,pending_refs=0,staged_preserved=staged,
                    pending_ids=[],quality_tokens=[],signature=h._digest([pub["signature"],[]]))
    ids=[(r[0],r[1]) for r in pending]
    h._temp_values(db,"ba_pending","owner TEXT,generation TEXT,PRIMARY KEY(owner,generation)",ids)
    rows=[tuple(r) for r in db.execute("""SELECT p.owner,p.generation,p.sentence,p.part,p.asset,p.count,c.rate
         FROM ba_pending t CROSS JOIN pending_parts p ON p.owner=t.owner AND p.generation=t.generation
         JOIN pending_chunks c ON c.owner=p.owner AND c.generation=p.generation
         ORDER BY p.owner,p.generation,p.sentence,p.part""")]
    assets=sorted({r[3] for r in refs}|{r[4] for r in rows})
    h._temp_values(db,"ba_assets","asset TEXT PRIMARY KEY",[(a,) for a in assets])
    meta=[tuple(r) for r in db.execute("""SELECT a.id,a.pack,a.start,a.count,a.raw_hash,a.decoded_hash,
         p.rate,p.count,p.format,p.bitrate,p.bytes FROM ba_assets t CROSS JOIN assets a ON a.id=t.asset
         CROSS JOIN packs p ON p.id=a.pack ORDER BY a.id""")]
    by_asset={r[0]:r for r in meta}
    if set(by_asset)!=set(assets):_fail("断点资产缺失")
    for _,_,_,_,aid,n,rate in rows:
        md=by_asset[aid]
        if md[3]!=n or md[6]!=rate or not 0<=md[2]<md[2]+n<=md[7]:_fail("断点资产采样范围不符")
    outside=[tuple(r) for r in db.execute("""SELECT r.asset,r.owner,r.generation,r.position FROM ba_assets t CROSS JOIN refs r ON r.asset=t.asset
         LEFT JOIN hd_owners o ON o.owner=r.owner WHERE o.owner IS NULL ORDER BY r.asset,r.owner,r.generation,r.position""")]
    stage=[tuple(r) for r in db.execute("SELECT s.asset,s.token FROM ba_assets t CROSS JOIN staged s ON s.asset=t.asset ORDER BY s.asset,s.token")]
    others=[tuple(r) for r in db.execute("""SELECT p.asset,p.owner,p.generation,p.sentence,p.part FROM ba_assets t CROSS JOIN pending_parts p ON p.asset=t.asset
         LEFT JOIN ba_pending x ON x.owner=p.owner AND x.generation=p.generation WHERE x.owner IS NULL ORDER BY p.asset,p.owner,p.generation,p.sentence,p.part""")]
    shared={r[0] for r in outside+stage+others};discard=set(assets)-shared
    packs=sorted({r[1] for r in meta});h._temp_values(db,"ba_packs","pack TEXT PRIMARY KEY",[(p,) for p in packs])
    memberships=[tuple(r) for r in db.execute("""SELECT a.pack,a.id,p.bytes FROM ba_packs t CROSS JOIN assets a ON a.pack=t.pack
         CROSS JOIN packs p ON p.id=a.pack ORDER BY a.pack,a.id""")]
    members=defaultdict(set);sizes={}
    for pack,aid,n in memberships:members[pack].add(aid);sizes[pack]=n
    reclaim={p for p,aa in members.items() if aa<=discard}
    approvals=[tuple(r) for r in db.execute("""SELECT q.issue_id,q.token,q.owner,q.generation,q.sentence,q.part,q.asset
        FROM ba_pending t CROSS JOIN quality_approvals q ON q.owner=t.owner AND q.generation=t.generation ORDER BY q.issue_id,q.token""")]
    return dict(asset_refs=len(refs),unique_assets=len(assets),shared_assets=len(shared),reclaimable_assets=len(discard),
        reclaimable_packs=len(reclaim),reclaimable_blob_bytes=sum(sizes[p] for p in reclaim),asset_ids=sorted(discard),pack_ids=sorted(reclaim),
        pending_chunks=len(pending),pending_refs=len(rows),pending_ids=ids,quality_tokens=sorted({r[1] for r in approvals}),
        staged_preserved=len(stage),signature=h._digest([pub["signature"],pending,rows,meta,outside,stage,others,memberships,approvals]))


def _clip_report(db,ids,prefix=""):
    h._temp_values(db,"ba_readers","book TEXT PRIMARY KEY",[(x,) for x in sorted(ids)])
    files=[tuple(r) for r in db.execute(f"""SELECT f.id,f.book,f.corpus,f.filename,f.stamp FROM ba_readers t
            CROSS JOIN {prefix}clip_files f ON f.book=t.book ORDER BY f.id""")]
    clips=[tuple(r) for r in db.execute(f"""SELECT c.file_id,c.asset,c.start_ms,c.end_ms FROM ba_readers t
            CROSS JOIN {prefix}clip_files f ON f.book=t.book CROSS JOIN {prefix}clips c ON c.file_id=f.id
            ORDER BY c.file_id,c.asset,c.start_ms,c.end_ms""")]
    speech=[tuple(r) for r in db.execute(f"SELECT s.book,s.asset FROM ba_readers t CROSS JOIN {prefix}shelf_speech s ON s.book=t.book ORDER BY s.book,s.asset")]
    sent=[tuple(r) for r in db.execute(f"""SELECT s.book,s.revision,s.chapter,s.position,s.original_asset,s.replacement
          FROM ba_readers t CROSS JOIN {prefix}shelf_sentence_audio s ON s.book=t.book
          ORDER BY s.book,s.revision,s.chapter,s.position,s.original_asset""")]
    keys={r[1] for r in speech}|{r[5] for r in sent}
    # Narration cache has no trustworthy per-crawler-book owner. Remove the
    # exact Reader occurrence links, never infer a global WAV is exclusively
    # tied to this book just from a text hash.
    return dict(clip_files=len(files),clip_rows=len(clips),speech_refs=len(speech),sentence_audio_refs=len(sent),
                narration_cache_preserved=len(keys),signature=h._digest([files,clips,speech,sent]))


def _directory_inventory(roots,dirs):
    inventory=[]
    for root in roots:inventory.append((str(root),root.is_dir()))
    for folder in sorted(dirs):
        if not folder.is_dir():_fail("朗读目录在确认期间变化")
        entries=[]
        for entry in folder.iterdir():
            if entry.is_symlink():_fail("朗读目录新增链接，拒绝删除")
            entries.append((entry.name,"dir" if entry.is_dir() else "file" if entry.is_file() else "other"))
        inventory.append((str(folder),sorted(entries)))
    return inventory


def _pending_staging(shelf,ident,roots):
    """Read-only retry plan for already committed exact file leftovers."""
    results=[]
    for d in shelf.dir.iterdir():
        if not d.name.startswith(".book-audio-delete-") or not d.is_dir() or d.is_symlink():continue
        path=d/"journal.json"
        try:m=_json(path)
        except (OSError,ValueError):_fail("存在无法识别的中断整书语料清理暂存，保留原件")
        if (m.get("identity") or {}).get("work_id")!=ident["work_id"]:continue
        if m.get("identity")!=ident or m.get("phase")!="committed":
            _fail("本书存在未能证明完整提交的语料删除暂存，须核验处理，不自动恢复或删除")
        if not isinstance(m.get("staged"),list):_fail("已提交暂存清单无效")
        expected={path.name};rows=[]
        for item in m["staged"]:
            name=item.get("staged");src=Path(str(item.get("path") or ""))
            stamp=item.get("stamp")
            if (not isinstance(name,str) or name!=Path(name).name or not name or name in expected or
                not isinstance(stamp,list) or len(stamp)!=4 or not src.is_absolute() or
                not any(is_within(src,r) for r in [*roots,shelf.dir/".cache"])):
                _fail("已提交的暂存文件来源无法精确核验")
            expected.add(name);target=d/name
            if not target.exists():
                if target.is_symlink():_fail("已提交暂存出现链接")
                continue
            rec=h._file(target,"prior_staging")
            # Rename changes ctime; inode, size, mtime and actual SHA must still
            # match the exact already authorized original file.
            if rec["stamp"][:3]!=stamp[:3] or rec["sha256"]!=item.get("sha256"):
                _fail("已提交的暂存文件在清理前变化，保留原件")
            rows.append(rec)
        if {x.name for x in d.iterdir()}-expected:_fail("已提交暂存中存在未声明的文件")
        refs=sorted({(v[0],v[1]) for v in m.get("refs") or []})
        pending=sorted({tuple(v) for v in m.get("pending") or []})
        dbs=h._pools()
        if (refs or pending) and not dbs:_fail("无法核验已提交暂存的旧引用是否已释放")
        for pool in dbs:
            with closing(h._connect(pool)) as db:
                db.execute("BEGIN")
                h._temp_values(db,"ba_retry_refs","owner TEXT,generation TEXT,PRIMARY KEY(owner,generation)",refs)
                h._temp_values(db,"ba_retry_pending","owner TEXT,generation TEXT,PRIMARY KEY(owner,generation)",pending)
                if (db.execute("SELECT 1 FROM ba_retry_refs t JOIN refs r ON r.owner=t.owner AND r.generation=t.generation LIMIT 1").fetchone()
                     or db.execute("SELECT 1 FROM ba_retry_pending t JOIN pending_chunks p ON p.owner=t.owner AND p.generation=t.generation LIMIT 1").fetchone()):
                    _fail("已提交暂存的旧引用再次出现，需核验，不能自动收尾")
        results.append(dict(directory=str(d),journal=h._file(path,"prior_journal"),files=rows))
    return sorted(results,key=lambda v:v["directory"])


@contextmanager
def auxiliary_guard(shelf):
    """Acquire audio-specific locks nonblocking; caller may hold through book removal."""
    with ExitStack() as stack:
        locks=[getattr(shelf,"_whole_book_audio_guard",None),
               getattr(getattr(shelf,"narration",None),"lock",None),
               getattr(getattr(shelf,"clips",None),"guard",None)]
        seen=set()
        for lock in locks:
            if lock is None or id(lock) in seen:continue
            seen.add(id(lock))
            if not lock.acquire(blocking=False):_fail("朗读/试听音频正在处理，请等待后重新预览")
            stack.callback(lock.release)
        yield


def plan(shelf,book,identity,*,reader_ids=None,matched_reader_ids=None):
    matched={str(v) for v in (matched_reader_ids or []) if v}
    ident=_identity(book,identity,matched)
    ids={str(book["id"]),ident["work_id"]}
    ids.update(str(v) for v in (reader_ids or []) if v);ids.update(matched)
    # Hidden exact same-work views may carry independently indexed clips.
    # Derive aliases only from the same stable canonical work, never same title.
    doc=read_json_file(shelf.books_file,{})
    for row in [book,*(doc.get("books") or []),*(doc.get("legacy_audio_views") or [])]:
        if not isinstance(row,dict):continue
        same=str(row.get("canonical_ref") or row.get("work_id") or row.get("id"))==ident["work_id"]
        independently_matched=(str(row.get("id")) in matched and not row.get("canonical_ref"))
        if not same and not independently_matched:continue
        if row.get("id"):ids.add(str(row["id"]))
        ids.update(str(v) for v in row.get("legacy_ids") or [] if v)
        for proof in row.get("legacy_migrations") or []:
            if isinstance(proof,dict) and str(proof.get("work_id") or "")==ident["work_id"] and proof.get("reader_id"):
                ids.add(str(proof["reader_id"]))
    if any(not _ID.fullmatch(x) for x in ids):_fail("阅读记录别名无效")
    known={ident["book_id"],*(x for x in ids if x.startswith("bk_"))}
    for row in [book,*(doc.get("books") or [])]:
        if isinstance(row,dict) and str(row.get("id")) in matched and not row.get("canonical_ref"):
            if row.get("book_md5") and row["book_md5"]!=ident["book_md5"]:_fail("独立阅读旧书正文指纹已变更")
            if row.get("book_id"):known.add(str(row["book_id"]))
    current_chapters={}
    chs=identity.get("chapters") or (book.get("content") or {}).get("chapters") or []
    if isinstance(chs,list):
        for ch in chs:
            if isinstance(ch,dict) and type(ch.get("index")) is int and MD5.fullmatch(str(ch.get("md5") or "")):
                current_chapters[ch["index"]]=ch["md5"]
    files={};dirs=set();owners=set();refs=[];checks=defaultdict(list);recipes=[];scopes=[]
    roots=_root_plan(shelf,book,ids,matched,ident["work_id"]);_worker_guard(ident,known,roots)
    retry=_pending_staging(shelf,ident,roots)
    for root in roots:
        if not root.exists():continue
        dirs.add(root)
        folders=[root];voices=root/"voices"
        if voices.exists():
            if not voices.is_dir() or voices.is_symlink():_fail("朗读音色根目录不安全")
            dirs.add(voices)
            for p in voices.iterdir():
                if p.name==".DS_Store" and p.is_file():_record(p,"metadata",files);continue
                if not p.is_dir() or p.is_symlink():_fail("未核验的音色目录内容")
                folders.append(p)
        for folder in folders:
            v=_scope(folder,ident,known,files,owners,refs,checks,recipes,dirs,current_chapters)
            if v:scopes.append(v)
    pools=h._pools();pool_path=None;pool=None
    for p in pools:
        with closing(h._connect(p)) as db:
            db.execute("BEGIN")
            if pool is None:pool=_pool_report(db,roots,owners,refs,checks);pool_path=p
            else:
                h._db_report(db,owners,[],{})
                if _pending(db,roots):_fail("其他语料数据库仍有此书的断点，无法安全删除")
    if pool is None:
        if refs:_fail("本机共享语料数据库缺失")
        pool=dict(asset_refs=0,unique_assets=0,shared_assets=0,reclaimable_assets=0,reclaimable_packs=0,
                  reclaimable_blob_bytes=0,asset_ids=[],pack_ids=[],pending_chunks=0,pending_refs=0,
                  pending_ids=[],quality_tokens=[],staged_preserved=0,signature=h._digest([]))
    discard=set(pool["asset_ids"])
    # Only exact generated cache paths from our physically owned audio or
    # recipes with at least one demonstrably exclusive asset.
    for recipe in recipes:
        if recipe.get("physical_cache_source"):
            src=Path(recipe["physical_cache_source"]);key=hashlib.sha1(("m4a|"+str(src.resolve())).encode()).hexdigest()[:16]
            cache=shelf.dir/".cache"/"readaloud-audio"/(src.stem+"-"+key+".m4a")
        else:
            if not any(p.get("asset_id") in discard for p in recipe["parts"]):continue
            key=hashlib.sha256(json.dumps(recipe,sort_keys=True,separators=(",",":")).encode()).hexdigest()
            cache=shelf.dir/".cache"/"readaloud-pool"/(key+".wav")
        if cache.exists():
            if not is_within(cache,shelf.dir/".cache"):_fail("试听缓存路径不安全")
            _record(cache,"derived_cache",files)
    reader=Path(shelf.sqlite).resolve()
    if reader.is_file():
        with closing(h._connect(reader)) as db:clip=_clip_report(db,ids)
    else:clip=dict(clip_files=0,clip_rows=0,speech_refs=0,sentence_audio_refs=0,narration_cache_preserved=0,signature=h._digest([]))
    values=sorted(files.values(),key=lambda f:f["path"])
    h._check_files(values)
    directory_inventory=_directory_inventory(roots,dirs)
    summary=dict(audio_roots=len([r for r in roots if r.exists()]),current_scopes=sum(v["current"] for v in scopes),
        historical_scopes=sum(not v["current"] for v in scopes),audio_chunks=sum(v["chunks"] for v in scopes),
        physical_files=sum(v["role"]=="physical" and v["stamp"] is not None for v in values),
        physical_bytes=sum(v["stamp"][1] for v in values if v["role"]=="physical" and v["stamp"] is not None),
        metadata_files=sum(v["role"] in ("manifest","index","metadata") and v["stamp"] is not None for v in values),
        metadata_bytes=sum(v["stamp"][1] for v in values if v["role"] in ("manifest","index","metadata") and v["stamp"] is not None),
        cache_files=sum(v["role"]=="derived_cache" for v in values),partial_files=sum(v["role"]=="partial" for v in values),
        cache_bytes=sum(v["stamp"][1] for v in values if v["role"]=="derived_cache" and v["stamp"] is not None),
        prior_cleanup_files=sum(len(r["files"]) for r in retry),
        prior_cleanup_bytes=sum(f["stamp"][1] for r in retry for f in r["files"]))
    summary.update({k:v for k,v in pool.items() if k not in ("asset_ids","pack_ids","pending_ids","quality_tokens","signature")})
    summary.update({k:v for k,v in clip.items() if k!="signature"})
    stamp=h._digest([ident,sorted(ids),sorted(matched),[str(r) for r in roots],directory_inventory,values,scopes,retry,str(pool_path),pool["signature"],clip["signature"]])
    return dict(shelf=shelf,book=book,identity=ident,reader_ids=ids,roots=roots,dirs=dirs,files=values,owners=owners,refs=sorted(refs),
                checks=checks,pool_path=pool_path,pool=pool,reader_path=reader,clip=clip,summary=summary,stamp=stamp,
                directory_inventory=directory_inventory,known_book_ids=known,matched_reader_ids=matched,retry_staging=retry)


def _apply_sql(db,p,prefix):
    r=p["pool"];released=0
    if p["pool_path"]:
        for owner,generation in sorted({(a,b) for a,b,_,_ in p["refs"]}):
            released+=db.execute("DELETE FROM refs WHERE owner=? AND generation=?",(owner,generation)).rowcount
        if released!=r["asset_refs"]:_fail("目标所有权引用变化")
        pending=0
        for owner,generation in r["pending_ids"]:
            db.execute("DELETE FROM quality_approvals WHERE owner=? AND generation=?",(owner,generation))
            pending+=db.execute("DELETE FROM pending_chunks WHERE owner=? AND generation=?",(owner,generation)).rowcount
        if pending!=r["pending_chunks"]:_fail("目标断点在清除时变化")
        for token in r["quality_tokens"]:
            db.execute("DELETE FROM quality_regenerations WHERE token=? AND NOT EXISTS(SELECT 1 FROM quality_approvals WHERE token=?)",(token,token))
        for aid in r["asset_ids"]:
            if db.execute("""DELETE FROM assets WHERE id=? AND NOT EXISTS(SELECT 1 FROM refs WHERE asset=assets.id)
                AND NOT EXISTS(SELECT 1 FROM staged WHERE asset=assets.id) AND NOT EXISTS(SELECT 1 FROM pending_parts WHERE asset=assets.id)""",(aid,)).rowcount!=1:
                _fail("目标独占资产仍被共享")
        for pack in r["pack_ids"]:
            if db.execute("DELETE FROM packs WHERE id=? AND NOT EXISTS(SELECT 1 FROM assets WHERE pack=packs.id)",(pack,)).rowcount!=1:
                _fail("目标独占压缩包仍有其他资产")
    if p["reader_path"].is_file():
        # clip rows cascade. Table names are fixed, not user input.
        for t,k in (("shelf_sentence_audio","sentence_audio_refs"),("shelf_speech","speech_refs"),("clip_files","clip_files")):
            n=db.execute(f"DELETE FROM {prefix}{t} WHERE book IN (SELECT book FROM ba_readers)").rowcount
            if n!=p["clip"][k]:_fail("阅读音频索引在清除时变化")
    return dict(released_refs=released,released_pending_refs=r["pending_refs"],reclaimed_assets=r["reclaimable_assets"],
                reclaimed_packs=r["reclaimable_packs"],reclaimed_blob_bytes=r["reclaimable_blob_bytes"],
                preserved_shared_assets=r["shared_assets"],deleted_clip_files=p["clip"]["clip_files"],deleted_clip_rows=p["clip"]["clip_rows"],
                deleted_speech_refs=p["clip"]["speech_refs"],deleted_sentence_audio_refs=p["clip"]["sentence_audio_refs"],
                global_narration_cache_preserved=p["clip"]["narration_cache_preserved"])


def apply(p,*,auxiliary_held=False):
    """Caller holds outer work/sync locks and confirms a freshly recomputed plan."""
    if auxiliary_held:return _apply(p)
    with auxiliary_guard(p["shelf"]):return _apply(p)


def _apply(p):
    shelf=p["shelf"];path=p["pool_path"];reader=p["reader_path"];db=None;stage=None;moved=[];committed=False
    if _pending_staging(shelf,p["identity"],p["roots"])!=p["retry_staging"]:_fail("已提交暂存清单发生变化")
    if _root_plan(shelf,p["book"],p["reader_ids"],p["matched_reader_ids"],p["identity"]["work_id"])!=p["roots"]:_fail("当前或历史语料目录已变化")
    _worker_guard(p["identity"],p["known_book_ids"],p["roots"])
    if _directory_inventory(p["roots"],p["dirs"])!=p["directory_inventory"]:_fail("朗读目录内容在确认后变化")
    h._check_files(p["files"])
    try:
        if path:
            if path not in h._pools():_fail("共享池路径变化")
            db=h._connect(path,False)
            prefix=""
            if reader.is_file():
                db.execute("ATTACH DATABASE ? AS reader",(str(reader),));prefix="reader."
        elif reader.is_file():db=h._connect(reader,False);prefix=""
        else:prefix=""
        if db is not None:
            db.execute("BEGIN IMMEDIATE")
            if path and _pool_report(db,p["roots"],p["owners"],p["refs"],p["checks"])["signature"]!=p["pool"]["signature"]:
                _fail("共享语料、断点或其他引用在确认后变化")
            if reader.is_file() and _clip_report(db,p["reader_ids"],prefix)["signature"]!=p["clip"]["signature"]:
                _fail("Reader音频索引在确认后变化")
        if path is None and h._pools():_fail("本机共享池配置已变化")
        for other in h._pools():
            if other==path:continue
            with closing(h._connect(other)) as c:
                h._db_report(c,p["owners"],[],{})
                if _pending(c,p["roots"]):_fail("其他语料数据库出现本书断点")
        h._check_files(p["files"])
        if _directory_inventory(p["roots"],p["dirs"])!=p["directory_inventory"]:_fail("朗读目录内容在最终提交前变化")
        shelf.dir.mkdir(parents=True,exist_ok=True)
        stage=Path(tempfile.mkdtemp(prefix=".book-audio-delete-",dir=shelf.dir))
        exact=[f for f in p["files"] if f["stamp"] is not None]
        atomic_write_bytes(stage/"journal.json",h._encode(dict(phase="prepared",identity=p["identity"],
            files=[dict(f,staged=f"{i:08d}") for i,f in enumerate(exact)],refs=p["refs"],pending=p["pool"]["pending_ids"])))
        for i,item in enumerate(exact):
            src=Path(item["path"]);dst=stage/f"{i:08d}"
            if dst.exists() or list(h._stamp(src) or ())!=item["stamp"]:_fail("语料文件在暂存前变化")
            os.rename(src,dst);moved.append((src,dst,item))
        result=_apply_sql(db,p,prefix) if db is not None else dict(released_refs=0,released_pending_refs=0,reclaimed_assets=0,
                    reclaimed_packs=0,reclaimed_blob_bytes=0,preserved_shared_assets=0,deleted_clip_files=0,deleted_clip_rows=0,
                    deleted_speech_refs=0,deleted_sentence_audio_refs=0,global_narration_cache_preserved=0)
        if db is not None:db.commit()
        committed=True
    except BaseException:
        if db is not None and not committed:db.rollback()
        if not committed:
            for src,dst,item in reversed(moved):
                if dst.exists() and not src.exists():os.rename(dst,src)
            if stage and stage.is_dir() and all(not dst.exists() for _,dst,_ in moved):
                (stage/"journal.json").unlink(missing_ok=True)
                try:stage.rmdir()
                except OSError:pass
        raise
    finally:
        if db is not None:db.close()
    errors=[];removed=0;size=0
    try:atomic_write_bytes(stage/"journal.json",h._encode(dict(phase="committed",identity=p["identity"],
                  staged=[dict(item,staged=dst.name) for _,dst,item in moved],refs=p["refs"],pending=p["pool"]["pending_ids"])))
    except OSError as exc:errors.append("删除暂存状态写入失败："+str(exc))
    for src,dst,item in moved:
        try:
            if h._sha(dst)!=item["sha256"]:raise ValueError("暂存语料文件发生变化，保留")
            dst.unlink();removed+=1;size+=item["stamp"][1]
        except (OSError,ValueError) as exc:errors.append(src.name+": "+str(exc))
    if not errors:
        try:(stage/"journal.json").unlink();stage.rmdir()
        except OSError as exc:errors.append(str(exc))
    # Any already committed leftover from an earlier confirmed attempt is
    # ONLY finalized, never restored or released a second time.
    for prior in p["retry_staging"]:
        try:
            h._check_files([prior["journal"],*prior["files"]],hashes=True)
            for item in prior["files"]:
                victim=Path(item["path"]);victim.unlink();removed+=1;size+=item["stamp"][1]
            Path(prior["journal"]["path"]).unlink()
            Path(prior["directory"]).rmdir()
        except (OSError,ValueError) as exc:errors.append("先前已提交语料清理仍有暂存："+str(exc))
    # Only explicitly enumerated empty directories, no recursive removal.
    if not errors:
        for d in sorted(p["dirs"],key=lambda x:len(x.parts),reverse=True):
            try:d.rmdir()
            except FileNotFoundError:pass
            except OSError as exc:errors.append("语料目录仍非空，未递归删除："+d.name)
    if getattr(shelf,"clips",None):shelf.clips.next_scan=0
    result.update(ok=not errors,removed_files=removed,removed_bytes=size,cleanup_pending=bool(errors),cleanup_errors=errors)
    return result
