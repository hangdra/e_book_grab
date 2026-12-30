"""Reversible candidates until explicit, revision-bound sentence cleanup."""
from collections import Counter, defaultdict
from contextlib import closing
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import tempfile
import time
import wave

from ebook_crawler.narration import speech_key
from . import bookid, edit_audio, historical_audio as history, historical_audio_cleanup as cleanup
from .book_deletion import _exclude_audio
from .clips import stamp as clip_stamp
from .book_audio_cleanup import auxiliary_guard
from .local_occurrence import _clip, _index, invalidate_old_editions
from .local_pool_migration import _safe_file, _owner, KIND
from .server import ApiError, atomic_write_bytes, is_within


def _check(condition,message):
    if not condition:
        raise ApiError(409,message)


def _clip_file(db,key,folder,ap):
    # ClipIndex calls the original root "legacy", even after an edit.
    corpus = "voices/"+folder.name if folder.parent.name=="voices" else "legacy"
    cached = db.execute("""SELECT id,stamp FROM clip_files
                           WHERE book=? AND corpus=? AND filename=?""",
                        (key,corpus,ap.name)).fetchone()
    if cached and cached[1]==clip_stamp(ap):
        return cached[0]


def _records(shelf,book,state):
    """Derive old text from registered source chapters for pre-ledger edits."""
    records = {}
    folders = set(history._root_folders(shelf,book))
    for source in state["sources"]:
        for _,folder,_,_ in edit_audio._current_indexes(shelf,book,source):
            folders.add(folder.resolve())
    spans = defaultdict(set)
    for chapter,plan in state["chapters"].items():
        ci = int(chapter)
        live = set(edit_audio.flat(plan["lines"])+edit_audio.flat(plan["target"])) if plan["pending"] else set(
            edit_audio.chapter_texts(shelf,book,ci))
        def add(text,pos,voice,speed):
            if not text or text in live:
                return
            record = records.setdefault((ci,text),dict(positions=set(),voices=set(),speeds={1},blocks=[],versions=set(),occurrences=set(),cached=set()))
            record["positions"].add(pos)
            if voice:
                record["voices"].add(voice)
            record["speeds"].add(float(speed))
            return record
        for row in state.get("retired",{}).values():
            if row["chapter"]==ci:
                add(row["text"],row["position"],row["voice"],row["speed"])
        sources = []
        for folder in sorted(folders):
            index,rows = _index(folder)
            if not index or ci not in rows:
                continue
            active = edit_audio.source_header(shelf,book,state,folder,index)
            sources.append((not bool(active),folder,index,rows[ci]))
        for historical,folder,index,ch in sorted(sources,key=lambda x:x[0]):
            for ck in ch.get("chunks",[]):
                path = _safe_file(folder,ck["manifest"],manifest=True,required=False)
                if not path.is_file():
                    continue
                m = json.loads(path.read_bytes())
                seen = set()
                ranges = {}
                for seg in m.get("segments",[]):
                    text = seg.get("sentence_text")
                    if not text or historical and (ci,text) not in records:
                        continue
                    item = add(text,seg["index"],index["voice_id"],m.get("speed",1))
                    if not item:
                        continue
                    item["occurrences"].add((path,seg["index"]))
                    start,length = seg.get("start_ms"),seg.get("duration_ms")
                    if type(start) is int and type(length) is int:
                        bounds = ranges.setdefault((text,seg["index"]),[start,start+length])
                        bounds[1] = start+length
                    if text not in seen:
                        seen.add(text)
                        item["blocks"].append((folder,index,ch,ck))
                        item["versions"].add(index.get("book_id"))
                if ranges:
                    spans[folder,ck["file"]].update((ci,text,a,b) for (text,_),(a,b) in ranges.items())
                    if m.get("storage_kind")==KIND:
                        rate = m["sample_rate"]
                        parts = m["pool"]["parts"]
                        for (text,_),(a,b) in ranges.items():
                            assets = records[ci,text].setdefault("assets",Counter())
                            assets.update(p["asset_id"] for p in parts
                                          if a*rate <= p["start"]*1000 < b*rate)
    # Match the sentence's own time range, not every clip in its audio block.
    lookup = {}
    with shelf.connection() as db:
        for (folder,name),entries in spans.items():
            try:
                ap = _safe_file(folder,name,required=False)
                fid = _clip_file(db,book["id"],folder,ap)
            except (OSError,ValueError):
                continue
            if fid is not None:
                for ci,text,a,b in entries:
                    lookup[fid,a,b] = records[ci,text]
        ids = sorted({k[0] for k in lookup})
        for i in range(0,len(ids),900):
            batch = ids[i:i+900]
            marks = ",".join("?" for _ in batch)
            for row in db.execute(f"SELECT file_id,start_ms,end_ms FROM clips WHERE file_id IN ({marks})",batch):
                item = lookup.get(tuple(row))
                if item:
                    item["cached"].add(tuple(row))
    return records


def _wavs(shelf,book,text,record,profiles):
    # A WAV from another book or an unowned crawler cache is never a candidate.
    key = book["id"]
    assets = set()
    with shelf.connection() as db:
        for profile,voice in profiles:
            for speed in record["speeds"]:
                asset = speech_key(profile,voice,text,speed)
                if db.execute("SELECT 1 FROM shelf_speech WHERE book=? AND asset=?",(key,asset)).fetchone():
                    assets.add(asset)
                for row in db.execute("SELECT replacement FROM shelf_sentence_audio WHERE book=? AND original_asset=?",(key,asset)):
                    assets.add(row[0])
    return sorted(assets)


def _items(shelf,key=None):
    from .manage_catalog import _row_inputs
    _,rows = _row_inputs(shelf,[key] if key else None,remember=False)
    with closing(cleanup._connect(shelf.narration.db.path)) as speech:
        profiles = speech.execute("SELECT DISTINCT profile,voice FROM speech_assets").fetchall()
    for book,header,_ in rows:
        if not header or not header.get("revision") or not header.get("complete"):
            continue
        work,rev = book["id"],header["revision"]
        with shelf.connection() as db:
            state = edit_audio.load(db,work,rev)
        if not state["sources"]:
            edit_audio._recover_sources(shelf,book,state)
        if not state["chapters"]:
            continue
        chapters = book["content"].get("chapters") or []
        for (ci,text),record in _records(shelf,book,state).items():
            wavs = _wavs(shelf,book,text,record,profiles)
            if not wavs and not record["blocks"]:
                continue
            title = chapters[ci]["title"] if ci<len(chapters) else state["chapters"][str(ci)].get("title","")
            row = dict(id=cleanup._digest([work,rev,ci,text]),book=work,name=book["name"],chapter=ci,
                       title=title,text=text,positions=sorted(record["positions"]),voices=sorted(record["voices"]),
                       occurrences=len(record["occurrences"]),cached_clips=len(record["cached"]),
                       versions=len(record["versions"]),blocks=len(record["blocks"]),wavs=len(wavs))
            yield row,book,state,record["blocks"],wavs,record.get("assets",{})


def _exclusive(db,asset,count):
    row = db.execute("""SELECT
        (SELECT count(*) FROM pool.refs WHERE asset=a.id),
        EXISTS(SELECT 1 FROM pool.staged WHERE asset=a.id),
        EXISTS(SELECT 1 FROM pool.pending_parts WHERE asset=a.id),pack
        FROM pool.assets a WHERE id=?""",(asset,)).fetchone()
    if row and row[0]==count and not row[1] and not row[2]:
        return row[3]


def _unreferenced(shelf):
    rows = list(_items(shelf))
    remaining = {row["text"] for row,*_ in rows}
    if not remaining:
        return []
    with closing(cleanup._connect(shelf.sqlite.resolve())) as db:
        db.execute("ATTACH DATABASE ? AS library",(shelf.narration.db.path.resolve().as_uri()+"?mode=ro",))
        # Scan the library once. Recheck overlapping phrases whenever a hit
        # removes a longer or shorter alternative from the pattern.
        pattern = re.compile("|".join(map(re.escape,remaining)))
        for record in db.execute("""SELECT content,simplified FROM library.chapter_contents
                                    UNION ALL SELECT body,NULL FROM sections"""):
            for body in record:
                while body and pattern.search(body):
                    remaining.difference_update(pattern.findall(body))
                    if not remaining:
                        return []
                    pattern = re.compile("|".join(map(re.escape,remaining)))
        result = []
        pools = cleanup._pools()
        if len(pools)==1:
            db.execute("ATTACH DATABASE ? AS pool",(pools[0].as_uri()+"?mode=ro",))
        for row,_,_,_,wavs,assets in rows:
            if row["text"] not in remaining:
                continue
            if assets and (len(pools)!=1 or any(_exclusive(db,a,n) is None for a,n in assets.items())):
                continue
            if any(db.execute("""SELECT 1 FROM shelf_speech WHERE asset=? AND book<>?
                    UNION ALL SELECT 1 FROM shelf_sentence_audio WHERE replacement=? AND book<>? LIMIT 1""",
                    (asset,row["book"],asset,row["book"])).fetchone() for asset in wavs):
                continue
            result.append(row)
        return result


def _check_live(db,items):
    # Scan each edition once per selection. Substrings also protect a recording.
    rows = {item[0]["text"]:item[0] for item in items}
    if len(rows)==1:
        text = next(iter(rows))
        _check(not db.execute("""SELECT 1 FROM library.chapter_contents
                                WHERE instr(content,?) OR instr(simplified,?) LIMIT 1""",(text,text)).fetchone()
               and not db.execute("SELECT 1 FROM sections WHERE instr(body,?) LIMIT 1",(text,)).fetchone(),
               "书库正文、简体版或旧阅读库仍包含这句话，已保留")
        return
    pattern = re.compile("|".join(map(re.escape,rows)))
    for record in db.execute("""SELECT content,simplified FROM library.chapter_contents
                                UNION ALL SELECT body,NULL FROM sections"""):
        for body in record:
            match = pattern.search(body or "")
            if match:
                row = rows[match.group()]
                raise ApiError(409,f'{row["title"]} 原第 {row["positions"][0]+1} 句仍被书库正文、简体版或旧阅读库引用，整批保留')


def _trim(m,ck,texts):
    """Cut whole segments and their pauses. Samples in surviving recipes stay bit-exact."""
    rate = m["sample_rate"]
    def sample(ms):
        _check(type(ms) is int and ms>=0 and ms*rate%1000==0,"句边界无法精确换算为采样点")
        return ms*rate//1000
    removed = []
    kept = []
    elapsed = cursor = 0
    positions = set(ck.get("retired_positions",[]))
    for seg in m["segments"]:
        start,length = seg["start_ms"],seg["duration_ms"]
        _check(start==cursor and length>0,"旧语料时间轴不连续")
        cursor += length
        if seg["sentence_text"] in texts:
            removed.append((sample(start),sample(cursor)))
            positions.add(seg["index"])
            elapsed += length
        else:
            kept.append(dict(seg,start_ms=start-elapsed))
    _check(removed and cursor==m["duration_ms"],"旧句时间轴或文本已变化")
    m.update(segments=kept,segment_count=len(kept),duration_ms=cursor-elapsed)
    ck.update(duration_ms=m["duration_ms"],retired_positions=sorted(positions))
    for obj in (m,ck):
        obj.pop("sample",None)
        obj.pop("hash",None)
    return removed,sample(cursor)


def _cut_recipe(recipe,cuts,total):
    _check(recipe["version"]==1 and recipe["count"]==total,"语料采样数不一致")
    retained = []
    released = []
    for part in recipe["parts"]:
        start = part["start"]
        end = start+part["count"]
        if any(a<=start and end<=b for a,b in cuts):
            released.append(part["asset_id"])
            continue
        _check(not any(a<end and b>start for a,b in cuts),"音频资产横跨句界，保留原块")
        retained.append(dict(part,start=start-sum(b-a for a,b in cuts if b<=start)))
    _check(released,"未找到对应的完整资产")
    recipe.update(parts=retained,count=total-sum(b-a for a,b in cuts))
    return released


def _cut_wav(path,rate,cuts,total):
    _check(path.suffix.lower()==".wav","旧压缩文件包含多句，无法安全独立删除，已保留")
    output = io.BytesIO()
    with wave.open(str(path),"rb") as src,wave.open(output,"wb") as dst:
        _check(src.getframerate()==rate and src.getnframes()==total,"WAV 时长不一致")
        dst.setparams(src.getparams())
        for a,b in cuts:
            dst.writeframesraw(src.readframes(a-src.tell()))
            src.setpos(b)
        dst.writeframesraw(src.readframes(total-src.tell()))
    return output.getvalue()


def _verify_pool(db,manifest):
    # The attached snapshot is read-only for a preview. No pool initialization.
    recipe=manifest["pool"]
    cursor=0
    for part in recipe["parts"]:
        meta=db.execute("""SELECT a.count,p.rate,p.bytes,length(p.blob),a.start,p.count
                             FROM pool.assets a JOIN pool.packs p ON p.id=a.pack WHERE a.id=?""",
                        (part["asset_id"],)).fetchone()
        _check(meta and meta[0]==part["count"] and meta[1]==recipe["sample_rate"]
               and meta[2]==meta[3] and meta[2]>0 and meta[4]>=0 and meta[4]+meta[0]<=meta[5]
               and part["start"]>=cursor and part["count"]>0,"共享池编码包、位置或长度不一致")
        cursor=part["start"]+part["count"]
    _check(0<cursor<=recipe["count"],"共享池片段越界")


def _media(shelf,book,items,db):
    files = {}
    indexes = {}
    changes = []
    caches = set()
    clips = set()
    groups = {}
    for row,_,_,blocks,_,_ in items:
        for block in blocks:
            folder,index,ch,ck = block
            saved,texts = groups.setdefault(folder/ck["manifest"],(block,set()))
            _check(saved==block and ch["index"]==row["chapter"],"同一清单存在不同来源")
            texts.add(row["text"])
    for (folder,index,ch,original),texts in groups.values():
        _check(is_within(folder,shelf.readaloud_dir) and folder!=shelf.readaloud_dir.resolve(),"不是本机专属朗读目录")
        ip = _safe_file(folder,"index.json")
        if ip not in indexes:
            cleanup._no_other_owners(shelf,book,folder)
            _check(json.loads(ip.read_bytes())==index,"索引已变化")
            indexes[ip] = deepcopy(index)
        cleanup._manifest_paths(folder,dict(index,chapters=[ch]))
        chapter, = [v for v in indexes[ip]["chapters"] if v["index"]==ch["index"]]
        ck, = [v for v in chapter["chunks"] if v["index"]==original["index"]]
        mp = _safe_file(folder,ck["manifest"],manifest=True)
        ap = _safe_file(folder,ck["file"],required=False)
        _check(mp not in files,"语料清单重复引用")
        m = json.loads(mp.read_bytes())
        cleanup._declared_source(m,index,ch)
        for text in texts:
            positions = {s["index"] for s in m["segments"] if s["sentence_text"]==text}
            _check(positions,"旧句文本已变化")
            for pos in positions:
                hit = _clip(folder,index,ch,original,ch["index"],pos,bookid.sentence_md5(text),
                            pool_check=lambda manifest: _verify_pool(db,manifest))
                _check(hit and hit["text"]==text,"音频块、分句或共享池引用未通过校验")
        cuts,total = _trim(m,ck,texts)
        if m.get("storage_kind")==KIND:
            _check(not ap.exists() and m["pool_owner"]==_owner(mp),"存在同名实体或来源不一致")
            recipe = m["pool"]
            digest = hashlib.sha256(json.dumps(recipe,sort_keys=True,separators=(",",":")).encode()).hexdigest()
            cache = shelf.dir/".cache"/"readaloud-pool"/(digest+".wav")
            caches.add(cache)
            owner,gen = m["pool_owner"],m["pool_generation"]
            expected = [(gen,i,p["asset_id"]) for i,p in enumerate(recipe["parts"])]
            refs = list(db.execute("SELECT generation,position,asset FROM pool.refs WHERE owner=? ORDER BY position",(owner,)))
            _check(refs==expected and not db.execute("SELECT 1 FROM pool.pending_chunks WHERE owner=?",(owner,)).fetchone(),
                   "存在未完成任务或其它代引用")
            removed = _cut_recipe(recipe,cuts,total)
            _check(bool(m["segments"])==bool(recipe["parts"]),"剩余句与资产不匹配")
            changes.append((owner,gen,removed,[p["asset_id"] for p in recipe["parts"]]))
            size = sum(db.execute("SELECT p.bytes FROM pool.assets a JOIN pool.packs p ON p.id=a.pack WHERE a.id=?",
                                  (part["asset_id"],)).fetchone()[0] for part in recipe["parts"])
            ck["bytes"]=m["bytes"]=m["logical_bytes"]=size
        else:
            _check(ap.is_file() and not m.get("pool") and not m.get("pool_owner"),"旧版音频归属不明确")
            files[ap] = _cut_wav(ap,m["sample_rate"],cuts,total) if m["segments"] else None
            if files[ap]:
                ck["bytes"]=m["bytes"]=len(files[ap])
            cache = ap
        key = hashlib.sha1(("m4a|"+str(cache.resolve())).encode()).hexdigest()[:16]
        caches.add(shelf.dir/".cache"/"readaloud-audio"/(cache.stem+"-"+key+".m4a"))
        files[mp] = cleanup._encode(m) if m["segments"] else None
        if not m["segments"]:
            chapter["chunks"].remove(ck)
        chapter.pop("sample",None)
        chapter["retired_audio"]=True
        fid = _clip_file(db,book["id"],folder,ap)
        if fid is not None:
            clips.add(fid)
    for path in caches:
        _check(is_within(path,shelf.dir/".cache") and is_within(path,shelf.dir),"缓存路径异常")
        if path.exists():
            files[path]=None
    files.update({p:cleanup._encode(idx) for p,idx in indexes.items()})
    return files,changes,clips,len(groups),sum(path in files for path in caches)


def _plan(shelf,db,items):
    row,book,state,_,_,_ = items[0]
    key = book["id"]
    targets = {(r["chapter"],r["text"]) for r,*_ in items}
    wavs = sorted({asset for item in items for asset in item[4]})
    _check_live(db,items)
    files,changes,clips,blocks,cache_files = _media(shelf,book,items,db)
    clip_rows = sum(db.execute("SELECT COUNT(*) FROM clips WHERE file_id=?",(i,)).fetchone()[0] for i in clips)
    for asset in wavs:
        _check(re.fullmatch("[a-f0-9]{64}",asset),"非法单句音频标识")
        _check(not db.execute("SELECT 1 FROM shelf_speech WHERE asset=? AND book<>?",(asset,key)).fetchone()
               and not db.execute("SELECT 1 FROM shelf_sentence_audio WHERE replacement=? AND book<>?",(asset,key)).fetchone(),
               "另一本书仍在引用单句音频")
        path = shelf.narration.path(asset)
        _check(is_within(path,shelf.narration.root) and not path.parent.is_symlink() and not shelf.narration.root.is_symlink(),
               "单句音频路径异常")
        if path.exists():
            files[path]=None
    released = defaultdict(int)
    exclusive = {}
    packs = set()
    for _,_,removed,_ in changes:
        for asset in removed:
            released[asset]+=1
    for asset,count in released.items():
        pack = _exclusive(db,asset,count)
        _check(pack is not None,"旧句仍有外部引用或待提交任务，已保留")
        exclusive[asset]=pack
    size=0
    for pack in set(exclusive.values()):
        if all(r[0] in exclusive for r in db.execute("SELECT id FROM pool.assets WHERE pack=?",(pack,))):
            packs.add(pack)
            size+=db.execute("SELECT bytes FROM pool.packs WHERE id=?",(pack,)).fetchone()[0]
    stamps = [cleanup._file(path,"source") for path in sorted(files)]
    selection = row if len(items)==1 else dict(book=key,name=row["name"],ids=[item[0]["id"] for item in items],
                                               occurrences=sum(x[0]["occurrences"] for x in items),
                                               cached_clips=sum(x[0]["cached_clips"] for x in items),
                                               blocks=blocks,wavs=len(wavs))
    summary = dict(selection,count=len(items),chapters=len({ci for ci,_ in targets}),
                   clip_rows=clip_rows,cache_files=cache_files,removed_refs=sum(released.values()),shared=len(released)-len(exclusive),
                   packs=len(packs),pack_bytes=size,files=len(files))
    proof = cleanup._digest([summary,sorted(clips),stamps,changes,exclusive,sorted(packs),wavs,book["revision"]])
    return dict(summary=summary,proof=proof,files=files,stamps=stamps,changes=changes,exclusive=exclusive,
                packs=packs,wavs=wavs,clips=clips,targets=targets,state=state,revision=book["revision"])


def _apply(db,plan):
    row = plan["summary"]
    key = row["book"]
    for owner,gen,_,retained in plan["changes"]:
        db.execute("DELETE FROM pool.refs WHERE owner=? AND generation=?",(owner,gen))
        db.executemany("INSERT INTO pool.refs(owner,generation,position,asset) VALUES(?,?,?,?)",
                       ((owner,gen,i,a) for i,a in enumerate(retained)))
    for asset in plan["exclusive"]:
        db.execute("DELETE FROM pool.assets WHERE id=?",(asset,))
    for pack in plan["packs"]:
        db.execute("DELETE FROM pool.packs WHERE id=?",(pack,))
    for file_id in plan["clips"]:
        db.execute("DELETE FROM clip_files WHERE book=? AND id=?",(key,file_id))
    for asset in plan["wavs"]:
        db.execute("DELETE FROM shelf_sentence_audio WHERE book=? AND replacement=?",(key,asset))
        db.execute("DELETE FROM shelf_speech WHERE book=? AND asset=?",(key,asset))
        db.execute("DELETE FROM library.speech_assets WHERE asset=?",(asset,))
    state = plan["state"]
    state["retired"] = {k:v for k,v in state.get("retired",{}).items()
                        if (v["chapter"],v["text"]) not in plan["targets"]}
    edit_audio.save(db,key,plan["revision"],state)


def _commit(shelf,db,plan):
    # Stage only enumerated files. Leave a recovery journal on interruption.
    cleanup._check_files(plan["stamps"],hashes=True)
    stage = Path(tempfile.mkdtemp(prefix=".retired-audio-",dir=shelf.dir))
    log = stage/"journal.json"
    backups = []
    committed = False
    try:
        atomic_write_bytes(log,cleanup._encode(dict(phase="prepared",files=plan["stamps"])))
        _apply(db,plan)
        for i,item in enumerate(plan["stamps"]):
            src = Path(item["path"])
            dst = stage/str(i)
            cleanup._check_files([item],hashes=True)
            os.rename(src,dst)
            backups.append((dst,src,item["sha256"]))
            replacement = plan["files"][src]
            if replacement is not None:
                atomic_write_bytes(src,replacement)
        db.commit()
        committed = True
    except BaseException:
        db.rollback()
        for dst,src,_ in reversed(backups):
            if src.exists() and src.read_bytes()!=plan["files"][src]:
                raise ApiError(409,"恢复时检测到外部更改，保留暂存目录，请检查")
            os.replace(dst,src)
        raise
    finally:
        if not committed and all(not dst.exists() for dst,_,_ in backups):
            log.unlink(missing_ok=True)
            stage.rmdir()
    try:
        atomic_write_bytes(log,cleanup._encode(dict(phase="committed",files=plan["stamps"])))
        for dst,_,digest in backups:
            _check(cleanup._sha(dst)==digest,"备份发生变化，保留暂存目录")
            dst.unlink()
        log.unlink()
        stage.rmdir()
    except (OSError,ApiError):
        return "引用清理已提交，部分暂存文件未移除，请核查暂存目录"
    return ""


def action(shelf,data):
    if data is None:
        return dict(items=_unreferenced(shelf))
    key = data.get("book")
    delete = data.get("action")=="delete"
    _check(isinstance(key,str) and data.get("action") in ("preview","delete"),"无效的清理请求")
    ids = data.get("ids",[data.get("id")])
    _check(isinstance(ids,list) and ids and all(isinstance(i,str) and re.fullmatch("[a-f0-9]{64}",i) for i in ids)
           and len(set(ids))==len(ids),"请选择同一本书内不重复的旧句")
    wanted = set(ids)
    with cleanup._idle(shelf,delete=True),_exclude_audio(shelf,[key]),auxiliary_guard(shelf):
        _check(not any(shelf.dir.glob(".retired-audio-*")),"存在中断的暂存目录，请先核查")
        _check(getattr(shelf,"edit_job",{}).get("status")!="running","正在批量合成，请稍后重试")
        tokens = getattr(shelf,"_retired_previews",{})
        now = time.monotonic()
        shelf._retired_previews = tokens = {k:v for k,v in tokens.items() if v[0]>now}
        if delete:
            _check(data.get("confirm") is True and isinstance(data.get("token"),str),"请先预览并确认")
            approval = tokens.pop(data["token"],None)
            _check(approval,"预览过期或已使用")
        items = sorted((x for x in _items(shelf,key) if x[0]["id"] in wanted),key=lambda x:x[0]["id"])
        _check(len(items)==len(wanted),"包含其它书籍、已恢复或版本已改变的句子，请刷新")
        pools = cleanup._pools()
        _check(len(pools)<=1,"检测到多个语料池，无法确认唯一来源")
        mode = "?mode=rw" if delete else "?mode=ro"
        with closing(sqlite3.connect(shelf.sqlite.resolve().as_uri()+mode,uri=True,timeout=3)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("ATTACH DATABASE ? AS library",(shelf.narration.db.path.resolve().as_uri()+mode,))
            if pools:
                db.execute("ATTACH DATABASE ? AS pool",(pools[0].as_uri()+mode,))
            db.execute("BEGIN IMMEDIATE" if delete else "BEGIN")
            plan = _plan(shelf,db,items)
            if not delete:
                if len(tokens)>=64:
                    tokens.pop(next(iter(tokens)))
                token = secrets.token_urlsafe(32)
                tokens[token]=(now+300,plan["proof"])
                return dict(plan["summary"],token=token)
            _check(plan["proof"]==approval[1],"语料或共享引用已改变，请重新预览")
            warning = _commit(shelf,db,plan)
        invalidate_old_editions(shelf,key,plan["revision"])
        edit_audio.invalidate_positions(plan["files"])
        shelf.clips.next_scan=0
        manager = getattr(shelf,"_manage_detail_jobs",None)
        if manager:
            with manager.lock:
                manager.jobs.pop(key,None)
                manager.local_matrices.pop(key,None)
        return dict(plan["summary"],ok=True,warning=warning)
