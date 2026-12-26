"""Reader-only migration of verified historical speech blocks (no TTS worker).

Legacy positions remain under their original index/digest. Only full, uniquely
matching sentences acquire current-version references. No historical audio is
registered as a qualified synthesis cache key.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from . import bookid
from .server import (AUDIO_EXTENSIONS, CHUNK_JSON_RE, _pool_backend, atomic_write_bytes,
                     is_within, read_json_file, now_iso)
from synthesis.src.novel_tts.services.book_import import chapter_sentences

MD5=re.compile(r"^[0-9a-f]{32}$")
KIND="pool_manifest_v1"
POLICY="reader-legacy-whole-sentence-v1"
BITRATE=24000
MAX_BLOCK_SAMPLES=24000*1800


def _raw(path):
    return path.read_bytes()


def _json(path):
    value=json.loads(_raw(path))
    if not isinstance(value,dict):raise ValueError("缺少对象清单")
    return value


def _sha(data):return hashlib.sha256(data).hexdigest()
def _owner(path):return _sha(os.path.normcase(str(path.resolve())).encode("utf8"))
def _write(path,value):atomic_write_bytes(path,json.dumps(value,ensure_ascii=False,separators=(",",":")).encode("utf8"))


def _number(value, minimum=0):
    if type(value) is not int or value<minimum:raise ValueError("清单整数范围无效")
    return value


def _safe_file(folder,name,*,manifest=False,required=True):
    if not isinstance(name,str) or name!=Path(name).name or not name or "\\" in name:
        raise ValueError("不安全的语料路径")
    path=folder/name
    if path.is_symlink() or not is_within(path,folder):
        raise ValueError("不安全的语料链接")
    if manifest and not CHUNK_JSON_RE.fullmatch(name):raise ValueError("块清单命名无效")
    if required and (not path.is_file() or path.stat().st_nlink!=1):
        raise ValueError("文件缺失或与其他路径硬链接，不移除")
    return path


def _root(shelf,book,books):
    root=shelf.resolve_audio(book)
    if not root or not root.is_dir():return None
    if root.is_symlink() or not is_within(root,shelf.readaloud_dir):
        raise ValueError("非本服务拥有的朗读目录，保留原件")
    canonical=root.resolve()
    for other in books:
        if other.get("id")==book.get("id"):continue
        op=shelf.resolve_audio(other)
        if op and op.resolve()==canonical:raise ValueError("其他电子书仍共享整个语料目录，不直接迁移")
    return canonical


def _folders(shelf,root):
    return [p for p in [root,*shelf._iter_voice_dirs(root)] if p.is_dir() and
            not p.is_symlink() and is_within(p,root)]


def _deps():
    return bool(importlib.util.find_spec("numpy") and importlib.util.find_spec("soundfile") and
                (shutil.which("ffmpeg") or importlib.util.find_spec("imageio_ffmpeg")))


def inventory(shelf,book,books):
    """Fast bounded path/index inventory; deep geometry/PCM proof is on Update."""
    result=dict(old_count=0,eligible=0,bytes=0,blockers=[])
    try:root=_root(shelf,book,books)
    except ValueError as exc:
        result["blockers"].append(dict(reason=str(exc)));return result
    if root is None:return result
    for folder in _folders(shelf,root):
        physical={}
        for p in folder.iterdir():
            if p.suffix.lower() in AUDIO_EXTENSIONS and CHUNK_JSON_RE.fullmatch(p.with_suffix(".json").name):
                try:
                    if not p.is_file() or p.is_symlink():continue
                    manifest_path=p.with_suffix(".json")
                    if manifest_path.is_file():
                        try:
                            m=_json(manifest_path)
                            if m.get("storage_kind")==KIND and (m.get("legacy_reader_migration") or {}).get("source_name")!=p.name:
                                # Physical materialization beside an unrelated
                                # virtual recipe is not an original old file.
                                continue
                        except (OSError,ValueError):pass
                    physical[p.name]=p.stat().st_size
                except OSError:continue
        if not physical:continue
        result["old_count"]+=len(physical);result["bytes"]+=sum(physical.values())
        try:
            index=_json(_safe_file(folder,"index.json"))
            if not MD5.fullmatch(str(index.get("book_md5") or "")) or not index.get("book_id") or not index.get("variant_id"):
                raise ValueError("旧索引没有可验证的书目/分句/音色身份")
            candidates=set()
            for ch in index.get("chapters") or []:
                if not MD5.fullmatch(str(ch.get("md5") or "")):continue
                for ck in ch.get("chunks") or []:
                    if ck.get("file") not in physical:continue
                    try:
                        mp=_safe_file(folder,ck.get("manifest"),manifest=True)
                        ap=_safe_file(folder,ck["file"])
                        if mp.stem==ap.stem:candidates.add(ap.name)
                    except (OSError,ValueError):continue
            result["eligible"]+=len(candidates)
            if len(physical)>len(candidates):
                result["blockers"].append(dict(reason="旧音频缺少唯一索引/清单归属，保留原件",count=len(physical)-len(candidates)))
        except (ValueError,OSError,TypeError,KeyError) as exc:
            result["blockers"].append(dict(reason=str(exc),count=len(physical)))
    if result["eligible"] and not _deps():
        result["blockers"].append(dict(reason="本机缺少共享池解码依赖，请安装 requirements-pool-reader.txt",count=result["eligible"]))
        result["eligible"]=0
    return result


def _groups(manifest,ch,ck,index):
    rate=_number(manifest.get("sample_rate"),1)
    if rate!=24000:raise ValueError("仅支持已验证的24kHz旧分句时间轴")
    ci=_number(ch.get("index")); first=_number(ck.get("first")); count=_number(ck.get("count"),1)
    if (manifest.get("chapter")!=ci or manifest.get("chunk")!=ck.get("index") or
        manifest.get("first")!=first or manifest.get("count")!=count or
        manifest.get("variant_id")!=index.get("variant_id") or manifest.get("voice_id")!=index.get("voice_id")):
        raise ValueError("旧块索引/音色/位置不一致")
    items=manifest.get("segments")
    if not isinstance(items,list) or not items or manifest.get("segment_count")!=len(items):
        raise ValueError("旧分句清单不完整")
    def samples(ms):
        ms=_number(ms)
        if ms*rate%1000:raise ValueError("旧时间不能换算为精确整数采样点")
        return ms*rate//1000
    total=samples(manifest.get("duration_ms"))
    if not 0<total<=MAX_BLOCK_SAMPLES or ck.get("duration_ms")!=manifest.get("duration_ms"):
        raise ValueError("旧块总时长超限或不一致")
    groups=[];cursor=0
    for seg in items:
        oi=_number(seg.get("index")); start=samples(seg.get("start_ms")); n=samples(seg.get("duration_ms"))
        if start!=cursor or n<=0 or start+n>total:raise ValueError("旧语音时间轴存在空洞、重叠或越界")
        text=seg.get("sentence_text")
        if not isinstance(text,str) or not text.strip() or seg.get("md5")!=bookid.sentence_md5(text):
            raise ValueError("旧原句文本MD5不符")
        if not groups or groups[-1]["index"]!=oi:
            if oi!=first+len(groups):raise ValueError("旧分句位置重复或缺失")
            groups.append(dict(index=oi,text=text,start=start,count=0,segments=[]))
        g=groups[-1]
        if g["text"]!=text or seg.get("part_index")!=len(g["segments"]):
            raise ValueError("句内片段顺序或正文不符")
        g["count"]+=n;g["segments"].append(seg);cursor=start+n
    if cursor!=total or len(groups)!=count:raise ValueError("旧句位置/时间覆盖不全")
    for g in groups:
        if any(s.get("part_count")!=len(g["segments"]) for s in g["segments"]):
            raise ValueError("句内片段计数不一致")
        # Keep slightly different historical part display text in old scope,
        # but only map to current text when every spoken fragment is accounted.
        g["exact_text_parts"]="".join(str(s.get("raw_text") or "") for s in g["segments"])==g["text"]
    return rate,total,groups


def _chapter_plan(folder,index,ch):
    if not MD5.fullmatch(str(ch.get("md5") or "")):raise ValueError("旧章MD5缺失")
    joined=[];blocks=[];seen=set()
    for ck in sorted(ch.get("chunks") or [],key=lambda c:_number(c.get("first"))):
        if ck.get("first")!=len(joined):raise ValueError("旧章不完整，无法核验全章分句")
        mp=_safe_file(folder,ck.get("manifest"),manifest=True)
        ap=_safe_file(folder,ck.get("file"),required=False)
        if mp.stem!=ap.stem or ap.suffix.lower() not in AUDIO_EXTENSIONS or mp.name in seen:
            raise ValueError("旧块音频归属不唯一")
        seen.add(mp.name);m=_json(mp)
        rate,total,groups=_groups(m,ch,ck,index)
        joined.extend(g["text"] for g in groups)
        blocks.append((ck,mp,ap,rate,total,groups))
    if not joined or bookid.chapter_md5(joined)!=ch["md5"]:
        raise ValueError("旧章完整原句重算MD5未通过；保留全部对应原件")
    return blocks,Counter(joined)


def _stamp(path):
    st=path.stat()
    if st.st_nlink!=1 or path.is_symlink():raise ValueError("旧音频被共享或链接，不移除")
    return st.st_size,st.st_mtime_ns,st.st_ino


def _decode(path,rate,total):
    import numpy as np
    from synthesis.src.novel_tts.platform import audio
    if audio.normalize_format(path.suffix.lstrip(".")) not in {"m4a","opus","wav","flac","mp3"}:
        raise ValueError("旧格式不受支持")
    ffmpeg=audio.find_ffmpeg()
    if not ffmpeg:raise ValueError("找不到FFmpeg")
    data=subprocess.check_output([str(ffmpeg),"-hide_banner","-loglevel","error","-nostdin","-i",str(path),
                                  "-vn","-ac","1","-ar",str(rate),"-f","s16le","pipe:1"],timeout=180)
    pcm=np.frombuffer(data,dtype="<i2").astype(np.float32)/32768.0
    if len(pcm)!=total:raise ValueError("旧音频解码采样数与清单不同（编码延迟或尾部不一致）")
    return pcm


def _logical(pool,recipe):
    # Report logical per-reference compressed bytes, not whole DB size.
    from contextlib import closing
    with closing(pool._checkpoint_connection()) as db:
        total=0
        for part in recipe["parts"]:
            row=db.execute("SELECT p.bytes FROM assets a JOIN packs p ON p.id=a.pack WHERE a.id=?",(part["asset_id"],)).fetchone()
            if row is None:raise ValueError("语料资产缺失")
            total+=int(row[0])
        return total


def _verify(pool,path,m,decode=False):
    recipe=m.get("pool")
    if m.get("storage_kind")!=KIND or m.get("pool_owner")!=_owner(path) or not m.get("pool_generation"):
        raise ValueError("虚拟清单所有权不符")
    if not pool.validate_manifests([m])[0]:raise ValueError("共享数据库持久化引用不符")
    from contextlib import closing
    with closing(pool._checkpoint_connection()) as db:
        refs=[tuple(x) for x in db.execute("SELECT position,asset FROM refs WHERE owner=? AND generation=? ORDER BY position",(m["pool_owner"],m["pool_generation"]))]
        if refs!=[(i,p["asset_id"]) for i,p in enumerate(recipe["parts"])]:raise ValueError("共享数据库位置引用不符")
    if decode:
        import numpy as np
        raw=pool.read(recipe)
        if len(raw)!=recipe["count"] or not np.isfinite(raw).all():raise ValueError("共享语料重建采样失败")


def _publish(pool,path,manifest,recipe,proof):
    owner=_owner(path)
    frozen=dict(recipe);frozen.pop("stage",None)
    generation=_sha(json.dumps([str(path.resolve()),proof,frozen],sort_keys=True,separators=(",",":"),ensure_ascii=False).encode())
    already=pool.has_owner(owner,generation)
    pool.publish(owner,generation,recipe)
    try:
        logical=_logical(pool,frozen)
        ready=dict(manifest,storage_kind=KIND,pool=frozen,pool_owner=owner,pool_generation=generation,
                   bytes=logical,logical_bytes=logical,legacy_reader_migration=proof)
        _write(path,ready)
        _verify(pool,path,_json(path),decode=True)
        return ready
    except BaseException:
        # Drop pins only when we can prove this attempt never became visible.
        # If the file may already refer to this generation, retain both source
        # and the new refs for idempotent retry.
        if not already:
            try:
                observed=_json(path) if path.exists() else {}
                if observed.get("pool_generation")!=generation:pool.release(owner,generation)
            except (OSError,ValueError):pass
        raise


def _convert(pool,folder,index,ch,ck,mp,ap,rate,total,groups):
    m=_json(mp)
    if m.get("storage_kind")==KIND:
        proof=m.get("legacy_reader_migration") or {}
        if (proof.get("policy")!=POLICY or proof.get("old_book_md5")!=index["book_md5"] or
            proof.get("old_chapter_md5")!=ch["md5"] or proof.get("source_name")!=ap.name):
            raise ValueError("已有其他共享池清单，不覆盖")
        _verify(pool,mp,m,decode=True)
        return m,proof,False
    _safe_file(folder,ap.name)
    stamp=_stamp(ap)
    if m.get("bytes")!=stamp[0] or ck.get("bytes")!=stamp[0]:raise ValueError("旧音频实际大小与清单不符")
    mbytes=_raw(mp);original_sha=_sha(_raw(ap));pcm=_decode(ap,rate,total)
    if _stamp(ap)!=stamp or _sha(_raw(ap))!=original_sha or _raw(mp)!=mbytes:
        raise ValueError("旧音频/清单在转换期间发生变化")
    parts=[dict(start=g["start"],count=g["count"],key="",reuse_key="") for g in groups]
    native=len(parts)==1 and ap.suffix.lower() in (".opus",".ogg") and parts[0]["count"]==total
    if native:
        recipe=pool.import_legacy(dict(m,format="opus",reusable_parts=parts),ap,allow_unkeyed_full=True)
    else:recipe=pool.prepare_migration_opus(pcm,rate,parts,1.0,BITRATE)
    proof=dict(policy=POLICY,old_book_md5=index["book_md5"],old_chapter_md5=ch["md5"],
               source_name=ap.name,source_sha256=original_sha,source_manifest_sha256=_sha(mbytes),
               source_bytes=stamp[0],source_mtime_ns=stamp[1],source_inode=stamp[2],sample_count=total)
    try:
        rebuilt=pool.read(recipe)
        if len(rebuilt)!=total:raise ValueError("新语料采样数校验失败")
        if _stamp(ap)!=stamp or _sha(_raw(ap))!=original_sha or _raw(mp)!=mbytes:
            raise ValueError("提交前旧语料已变化")
        result=_publish(pool,mp,m,recipe,proof)
        return result,proof,True
    except BaseException:
        # A successfully published generation remains reachable even if a
        # subsequent index publication fails; the original file stays intact.
        pool.discard(recipe)
        raise


def _current_scope(shelf,root,source_index,current):
    key="legacy-migrated-"+_sha((str(source_index["book_id"])+":"+source_index["book_md5"]+":"+
                               str(source_index["variant_id"])+":"+current["book_md5"]).encode())[:20]
    folder=shelf._corpus_dir(root,"voices/"+key)
    if folder.is_symlink() or not is_within(folder,root):raise ValueError("当前迁移目录不安全")
    path=folder/"index.json"
    if path.exists():
        old=_json(path)
        if (old.get("migration_policy")!=POLICY or old.get("book_md5")!=current["book_md5"] or
            old.get("book_id")!=current["book_id"] or old.get("source_legacy_book_md5")!=source_index["book_md5"] or
            old.get("source_variant_id")!=source_index["variant_id"]):raise ValueError("当前语料目录已有不同版本，不覆盖")
        return folder,path,old
    return folder,path,dict(version=1,book_id=current["book_id"],book_md5=current["book_md5"],
        file_md5=current.get("file_md5"),text_md5=current.get("text_md5"),name=current.get("name") or current.get("title"),
        variant_id=source_index["variant_id"],voice_id=source_index["voice_id"],
        voice_name=str(source_index.get("voice_name") or source_index["voice_id"])+"（旧语料迁移）",
        voice_key="voices/"+key,created_at=now_iso(),migration_policy=POLICY,
        source_legacy_book_md5=source_index["book_md5"],source_variant_id=source_index["variant_id"],chapters=[])


def _map_current(pool,folder,path,index,current_ch,old_ch,groups,old_m,proof,old_counts):
    if not current_ch or current_ch.get("title")!=old_ch.get("title"):return 0
    lookup=defaultdict(list)
    for i,s in enumerate(current_ch["sentences"]):lookup[s].append(i)
    ci=current_ch["index"];done=0
    chapter=next((x for x in index["chapters"] if x["index"]==ci),None)
    if chapter is None:
        chapter=dict(index=ci,title=current_ch["title"],md5=current_ch["md5"],remote_index=ci,chunks=[])
    elif chapter.get("md5")!=current_ch["md5"]:raise ValueError("新分句章指纹变化")
    by_pos={c["first"]:c for c in chapter["chunks"]}
    recipe=old_m["pool"]
    if len(recipe["parts"])!=len(groups):raise ValueError("历史语料整句资产不一致")
    for g,part in zip(groups,recipe["parts"]):
        positions=lookup[g["text"]]
        if len(positions)!=1 or old_counts[g["text"]]!=1 or not g["exact_text_parts"]:continue
        pos=positions[0]
        if part["start"]!=g["start"] or part["count"]!=g["count"]:raise ValueError("旧音频资产与原句时间不吻合")
        fn=f"c{ci:04d}-{pos:04d}.json"
        dest=_safe_file(folder,fn,manifest=True,required=False)
        proof2=dict(policy=POLICY,old_book_md5=proof["old_book_md5"],old_chapter_md5=old_ch["md5"],
                    source_manifest_sha256=proof["source_manifest_sha256"],source_sentence=g["index"],
                    source_audio_sha256=proof["source_sha256"],source_sentence_md5=bookid.sentence_md5(g["text"]),
                    current_book_md5=index["book_md5"],current_chapter_md5=current_ch["md5"])
        if pos in by_pos:
            existing_path=_safe_file(folder,by_pos[pos]["manifest"],manifest=True)
            existing=_json(existing_path)
            if existing_path!=dest or existing.get("legacy_reader_migration")!=proof2:
                raise ValueError("当前句已有不同历史引用，不覆盖")
            _verify(pool,existing_path,existing)
            done+=1;continue
        # A complete sentence, including its original short pauses, is one
        # independent asset. Copy references, not media bytes.
        shifted=[dict(s,index=pos,start_ms=s["start_ms"]-g["segments"][0]["start_ms"]) for s in g["segments"]]
        r=dict(version=1,sample_rate=recipe["sample_rate"],count=part["count"],gain=recipe["gain"],
               format=recipe["format"],bitrate=recipe["bitrate"],parts=[dict(part,start=0,key="",reuse_key="")])
        duration=g["count"]*1000//recipe["sample_rate"]
        m=dict(chapter=ci,chunk=pos,first=pos,count=1,segment_count=len(shifted),segments=shifted,
               duration_ms=duration,sample_rate=recipe["sample_rate"],format="opus",ext="ogg",bitrate=recipe["bitrate"],
               variant_id=index["variant_id"],voice_id=index["voice_id"],voice_name=index["voice_name"],
               md5=bookid.chapter_md5([g["text"]]),source_book_id=index["book_id"],
               source_chapter_md5=current_ch["md5"],source_variant_id=index["variant_id"],
               segment_version=old_m.get("segment_version"),pause_in_audio=True)
        if dest.exists():
            out=_json(dest)
            if out.get("legacy_reader_migration")!=proof2:raise ValueError("当前句已有不一致派生清单")
            _verify(pool,dest,out)
        else:out=_publish(pool,dest,m,r,proof2)
        by_pos[pos]=dict(index=pos,first=pos,count=1,duration_ms=duration,bytes=out["bytes"],
                         file=dest.with_suffix(".ogg").name,manifest=dest.name,sample=g["text"][:100])
        done+=1
    if done:
        chapter["chunks"]=[by_pos[p] for p in sorted(by_pos)]
        if chapter not in index["chapters"]:index["chapters"].append(chapter)
        index["chapters"].sort(key=lambda c:c["index"])
        index["updated_at"]=now_iso();_write(path,index)
        # Confirm exact persisted index, before source can be removed.
        if _json(path)!=index:raise ValueError("当前分句索引读回不一致")
    return done



def preview(shelf,book,books,current):
    """Explicit per-book, metadata-only preview (never initialize the pool)."""
    import math
    root=_root(shelf,book,books)
    counts=Counter();failures=[]
    if root is None:return dict(validated_chunks=0,matched_sentences=0,unmatched_sentences=0,errors=[])
    rows=current.get("registered_chapters") or [
        dict(index=i,title=c["title"],sentences=chapter_sentences(c))
        for i,c in enumerate(current["parsed"]["chapters"])]
    chapters={r["index"]:r for r in rows}
    for folder in _folders(shelf,root):
        path=folder/"index.json"
        if not path.is_file():continue
        try:
            idx=_json(path)
            if idx.get("migration_policy")==POLICY:continue
            if not MD5.fullmatch(str(idx.get("book_md5") or "")) or not idx.get("book_id") or not idx.get("variant_id"):continue
            for ch in idx.get("chapters") or []:
                count=sum(isinstance(ck.get("file"),str) and ck["file"]==Path(ck["file"]).name and
                          (folder/ck["file"]).is_file() for ck in ch.get("chunks") or [])
                if not count:continue
                try:blocks,prior=_chapter_plan(folder,idx,ch)
                except Exception as exc:
                    counts["blocked_chunks"]+=count
                    failures.append(dict(chapter=ch.get("index"),reason=str(exc)[:500],count=count));continue
                cur=chapters.get(ch["index"],{})
                cc=Counter(cur.get("sentences") or [])
                for _,mp,ap,rate,total,groups in blocks:
                    if not ap.is_file():continue
                    m=_json(mp)
                    if m.get("storage_kind")==KIND and (m.get("legacy_reader_migration") or {}).get("source_name")!=ap.name:
                        counts["blocked_chunks"]+=1;continue
                    counts["validated_chunks"]+=1;counts["source_samples"]+=total
                    for g in groups:
                        ok=cur.get("title")==ch.get("title") and cc[g["text"]]==prior[g["text"]]==1 and g["exact_text_parts"]
                        counts["matched_sentences" if ok else "unmatched_sentences"]+=1
        except (ValueError,OSError,TypeError,KeyError) as exc:
            failures.append(dict(reason=str(exc)[:500]))
    seconds=counts["source_samples"]/24000
    # Two real local samples support this rough CPU-only estimate (not a
    # guarantee); include wide allowance for disk, references and UI load.
    # 2026-12-26 actual complete migration A/B: 68.76s/10 sentences
    # -> .604s, 329.48s/10 sentences -> 2.379s after bounded codec batches.
    cost=.014*(counts["matched_sentences"]+counts["unmatched_sentences"])+.0068*seconds
    return dict(validated_chunks=counts["validated_chunks"],blocked_chunks=counts["blocked_chunks"],
                matched_sentences=counts["matched_sentences"],unmatched_sentences=counts["unmatched_sentences"],
                source_audio_hours=round(seconds/3600,2),estimated_min=max(1,math.ceil(cost/60)),
                estimated_max=max(1,math.ceil(cost*1.8/60)),errors=failures[:30],
                estimate_kind="新版两段旧M4A完整转换实测粗估，实际视CPU、磁盘、已有资产和音频长度而变化")

def run(shelf,book,books,current,update,cancel,check_current):
    root=_root(shelf,book,books)
    if root is None:raise ValueError("旧朗读数据目录不存在")
    expected=Path(os.environ.get("NOVEL_TTS_DATA_DIR") or os.environ.get("EBOOK_TTS_DATA_DIR") or
                  shelf.dir.parent/"synthesis").expanduser().resolve()/"readaloud"/"asset-pool"
    # Explicit data-dir contract: never write a default project path during
    # an isolated Reader-only service.
    pool,_,_=_pool_backend(create=True,expected_root=expected)
    parsed=current["parsed"]
    registered=current.get("registered_chapters")
    rows=registered or [dict(index=i,title=c["title"],sentences=chapter_sentences(c)) for i,c in enumerate(parsed["chapters"])]
    current_chapters={r["index"]:dict(r,md5=bookid.chapter_md5(r["sentences"])) for r in rows}
    totals=Counter();failures=[]
    for folder in _folders(shelf,root):
        idxpath=folder/"index.json"
        if not idxpath.is_file():continue
        idx=_json(idxpath)
        if idx.get("migration_policy")==POLICY:continue
        if not MD5.fullmatch(str(idx.get("book_md5") or "")) or not idx.get("book_id") or not idx.get("variant_id"):continue
        candidates=[ck for ch in idx.get("chapters") or [] for ck in ch.get("chunks") or []
                    if isinstance(ck.get("file"),str) and ck["file"]==Path(ck["file"]).name and (folder/ck["file"]).is_file()]
        if not candidates:continue
        new_folder,new_path,new_index=_current_scope(shelf,root,idx,current)
        for ch in idx.get("chapters") or []:
            if cancel():return dict(totals),failures,True
            count=sum(isinstance(ck.get("file"),str) and ck["file"]==Path(ck["file"]).name and (folder/ck["file"]).is_file() for ck in ch.get("chunks") or [])
            if not count:continue
            try:blocks,old_counts=_chapter_plan(folder,idx,ch)
            except Exception as exc:
                totals["processed"]+=count; failures.append(dict(chapter=ch.get("index"),reason=str(exc)[:500],count=count));update(dict(totals),failures);continue
            for ck,mp,ap,rate,total,groups in blocks:
                if cancel():return dict(totals),failures,True
                if not ap.is_file():continue
                if not check_current():
                    failures.append(dict(reason="当前正文或语料目录已变更；停止，剩余原件保留"))
                    return dict(totals),failures,True
                try:
                    # Re-read original index before changing this chunk. A
                    # concurrent external alteration invalidates the plan.
                    if _json(idxpath)!=idx:raise ValueError("旧索引已变化")
                    old_m,proof,created=_convert(pool,folder,idx,ch,ck,mp,ap,rate,total,groups)
                    if not check_current():raise ValueError("当前正文或目录变化，保留旧原件")
                    matched=_map_current(pool,new_folder,new_path,new_index,current_chapters.get(ch["index"]),ch,groups,old_m,proof,old_counts)
                    ck["bytes"]=old_m["bytes"]
                    # Preserve the old virtual filename/geometry and update
                    # only logical size. Playback resolves same missing path
                    # through the now verified manifest, without relabeling ID.
                    _write(idxpath,idx)
                    if _json(idxpath)!=idx:raise ValueError("旧索引读回不一致")
                    _verify(pool,mp,_json(mp))
                    if not check_current():raise ValueError("最终提交前当前正文或目录变化，保留旧原件")
                    stamp=_stamp(ap)
                    if stamp!=(proof["source_bytes"],proof["source_mtime_ns"],proof["source_inode"]) or _sha(_raw(ap))!=proof["source_sha256"]:
                        raise ValueError("删除前旧音频校验失败，保留原件")
                    ap.unlink()
                    totals.update(converted=int(created),verified=1,removed_files=1,removed_bytes=stamp[0],
                                  matched_sentences=matched,unmatched_sentences=len(groups)-matched)
                except Exception as exc:
                    failures.append(dict(chapter=ch.get("index"),chunk=ck.get("index"),reason=str(exc)[:500]))
                totals["processed"]+=1;update(dict(totals),failures)
    return dict(totals),failures,False
