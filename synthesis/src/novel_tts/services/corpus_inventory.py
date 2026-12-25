"""Occurrence-scoped read-only corpus inventory; never consult global text reuse keys for playback."""
from collections import OrderedDict
from contextlib import closing
import os
import time
import threading
import hashlib
from ..platform import audio
from . import chapter_coverage as coverage, markup_config, pool_corpus

_lock=threading.RLock()
_cache=OrderedDict()
def _flags(lib,book,variant,entry):
    job=lib.job_state(book,variant) or {}
    engine=job.get("engine") or entry.get("engine") or ""
    markup=markup_config.enabled(engine);quote=markup_config.quote_aware(engine)
    return bool(job.get("auto_markup",True) and markup),markup,quote

def _matches(meta,h,refs,scope,size,profile,flags,lib,add):
    config,rate,fmt,bitrate=profile
    remaining=refs
    # A past markup setting may differ from today's configuration. Never guess based on
    # spelling: BOTH persisted part keys, slot, original group and owner must match.
    for mode in dict.fromkeys((flags,(False,False,False),(False,False,True),(False,True,False),
                               (False,True,True),(True,True,False),(True,True,True))):
        if not remaining:break
        found=set()
        def accept(absolute,row,share):
            found.add((row["sentence"],row["part"]));add(absolute,row,share)
        coverage._match_chunk(meta,h,remaining,scope,config,rate,fmt,bitrate,size,*mode,lib._hash_sentences,on_match=accept)
        remaining=[r for r in remaining if (r["sentence"],r["part"]) not in found]

def state(lib,book,variant,meta,entry,stats):
    pool=pool_corpus.get_pool()
    if pool is None:return {},{}
    scope=pool_corpus.checkpoint_scope_path(lib._variant_dir(book,variant)/"partial")
    auto,markup,quote=_flags(lib,book,variant,entry)
    size=stats["chunk_sentences"]; published=stats["published_ranges"]
    key=(str(pool.db_path),scope,meta.get("md5"),meta.get("updated_at"),size,auto,markup,quote)
    rev=pool.checkpoint_coverage_revision(scope)
    with _lock:
        now=time.monotonic();old=_cache.get(key,{})
        # Recompute fingerprints on a committed change, and periodically for out-of-process modifications.
        chunks=old.get("chunks",{});force=not old or now-old["full"]>=60
        if force or old["rev"]!=rev:
            with closing(pool._checkpoint_connection()) as db:
                profiles=db.execute("SELECT DISTINCT config_key,rate,format,bitrate FROM pending_chunks WHERE scope=?",(scope,)).fetchall()
            new={}
            for config,rate,fmt,bitrate in profiles:
                known={i:v[0] for i,v in chunks.items() if v[1]==(config,rate,fmt,bitrate)}
                headers,changed=pool.checkpoint_coverage_snapshot(scope,config,rate,fmt,bitrate,known,force,audio_metadata=True)
                for h in headers:
                    identity=h["owner"],h["generation"]
                    if identity not in changed and identity in chunks:new[identity]=chunks[identity];continue
                    units=[]
                    def add(absolute,row,share):
                        units.append((absolute,row["part"],row["sentence"],share,row["count"],int(row["logical_bytes"]),row["asset"],bool(row["soft_pending"])))
                    _matches(meta,h,changed.get(identity,()),scope,size,(config,rate,fmt,bitrate),(auto,markup,quote),lib,add)
                    new[identity]=((h["refs"],h["soft_refs"]),(config,rate,fmt,bitrate),h["chapter"],h["chunk"],tuple(units))
            old=dict(rev=rev,full=now if force else old["full"],chunks=new)
            _cache[key]=old;chunks=new
        _cache.move_to_end(key)
        while len(_cache)>14:_cache.popitem(last=False)
        if old.get("published") is published and "result" in old:return old["result"]
        # Never double count the publication handoff. For overlapping stored configurations,
        # use ONE verified occurrence per original position (prefer non-provisional).
        positions={}
        for (owner,gen),(_,(_,rate,fmt,_),chapter,chunk,units) in sorted(chunks.items()):
            spans=published.get(chapter,())
            for absolute,part,local,share,count,nbytes,asset,soft in units:
                if any(lo<=absolute<hi for lo,hi in spans):continue
                pos=absolute,part
                group=positions.setdefault(chapter,{})
                if pos not in group or (group[pos][-1] and not soft):
                    group[pos]=(chunk,local,owner,gen,asset,rate,count,nbytes,fmt,share,soft)
        totals={}
        for chapter,slots in positions.items():
            rows=slots.values()
            totals[chapter]=dict(checkpoint_parts=len(slots),checkpoint_soft=sum(x[-1] for x in rows),
                checkpoint_chars=sum(x[-2] for x in rows),checkpoint_ms=round(sum(x[6]*1000/x[5] for x in rows)),
                checkpoint_bytes=sum(x[7] for x in rows))
        old.update(published=published,result=(totals,positions))
        return old["result"]

def _book(lib,book,variant):
    lib.validate_id(book);lib.validate_variant(variant)
    meta=lib._read_book(book)
    if not meta:raise FileNotFoundError("书籍不存在")
    entry=lib.variant_entry(book,variant)
    stats=lib.variant_stats(book,variant,meta,entry)
    return meta,entry,stats

def playlist(lib,book,variant,chapter,offset=0,limit=100,after=-1,after_part=-1):
    meta,entry,stats=_book(lib,book,variant)
    ch=(meta.get("chapters") or {}).get(str(chapter))
    if ch is None:raise FileNotFoundError("章节不存在")
    _,positions=state(lib,book,variant,meta,entry,stats)
    chunks=lib._valid_chunks(ch,lib._read_summary(book,variant,chapter))
    items=[dict(kind="chunk",index=c,first=r["first"],count=r["count"],ready=True) for c,r in chunks.items()]
    for (absolute,part),row in positions.get(chapter,{}).items():
        chunk,local,owner,gen,asset,rate,count,nbytes,fmt,share,soft=row
        if not soft:items.append(dict(kind="part",index=chunk,first=absolute,part=part,
            generation=gen,asset=asset,count=1,ready=True))
    items.sort(key=lambda r:(r["first"],r.get("part",-1)))
    total=len(items)
    if after>=0:items=[r for r in items if (r["first"],r.get("part",-1))>(after,after_part)]
    return dict(items=items[offset:offset+limit],offset=offset,total=total,has_more=offset+limit<len(items))

def preview(lib,book,variant,chapter,absolute,part,gen,asset,wav=False):
    lib.validate_id(book); lib.validate_variant(variant)
    meta=lib._read_book(book) or {}
    ch=(meta.get("chapters") or {}).get(str(chapter))
    if not ch:raise FileNotFoundError("章节不存在")
    entry=lib.variant_entry(book,variant);size=lib._entry_chunk_sentences(entry,meta)
    if absolute<0 or part<0:raise FileNotFoundError("无效的片段位置")
    chunk,local=divmod(absolute,size)
    if any(r["first"]<=absolute<r["first"]+r["count"] for r in lib._valid_chunks(ch,lib._read_summary(book,variant,chapter)).values()):
        raise FileNotFoundError("已发布为整块，请刷新")
    scope=pool_corpus.checkpoint_scope_path(lib._variant_dir(book,variant)/"partial")
    pool=pool_corpus.get_pool()
    if pool is None:raise FileNotFoundError("语料池不存在")
    # Scope/position/generation/asset + actual book text verified in ONE read snapshot.
    # Never rebuild the overview or fetch another book's asset by an arbitrary ID.
    with closing(pool._checkpoint_connection()) as db:
        db.execute("BEGIN")
        q=db.execute("""SELECT c.*,p.sentence,p.part,p.key,p.reuse_key,p.slot,p.asset,
            a.count,a.start,k.count AS pack_count,k.bytes FROM pending_chunks c JOIN pending_parts p USING(owner,generation)
            JOIN assets a ON p.asset=a.id JOIN packs k ON a.pack=k.id LEFT JOIN pending_slow s USING(owner,generation,sentence,part)
            WHERE c.scope=? AND c.chapter=? AND c.chunk=? AND c.generation=? AND p.sentence=? AND p.part=? AND p.asset=?
            AND coalesce(s.state,'final')!='pending' AND a.count=p.count AND a.count>0 AND a.start>=0 AND a.start+a.count<=k.count
            AND c.rate=k.rate AND c.format=k.format AND c.bitrate=k.bitrate AND k.format IN ('wav','opus','flac')
            AND k.bytes BETWEEN 1 AND 67108864 AND k.rate>0 AND k.count BETWEEN 1 AND k.rate*600""",
            (scope,chapter,chunk,gen,local,part,asset)).fetchone()
        if q is None:raise FileNotFoundError("片段已发布、移除或未定稿，请刷新")
        q=dict(q);ok=[]
        _matches(meta,q,[q],scope,size,(q["config_key"],q["rate"],q["format"],q["bitrate"]),
                 _flags(lib,book,variant,entry),lib,lambda *args:ok.append(True))
        if not ok:raise FileNotFoundError("片段与书中当前位置不符")
        snap=pool._snapshot_asset(db,asset)
    if not snap or len(snap["blob"])!=q["bytes"] or hashlib.sha256(snap["blob"]).hexdigest()!=snap["pack"]:
        raise ValueError("音频校验失败")
    if not wav and q["start"]==0 and q["count"]==q["pack_count"]:
        return snap["blob"],audio.media_type_for(q["format"])
    return audio.to_wav_bytes(pool._verify_snapshot(snap),q["rate"]),"audio/wav"

def release_scope(scope,chapters):
    """Release only selected exact book/variant/chapter pins. Scope is derived server-side."""
    pool=pool_corpus.get_pool()
    if not pool:return 0
    scope=pool_corpus.checkpoint_scope_path(scope)
    with pool._tx() as db:
        if chapters is None:regions=[(None,)]
        else:regions=[(int(c),) for c in chapters]
        count=0
        db.execute("CREATE TEMP TABLE removed_assets(id TEXT PRIMARY KEY,pack TEXT)")
        for (chapter,) in regions:
            clause="scope=?"+(" AND chapter=?" if chapter is not None else "")
            args=(scope,chapter) if chapter is not None else (scope,)
            count+=db.execute("SELECT count(*) FROM pending_chunks c JOIN pending_parts p USING(owner,generation) WHERE "+clause,args).fetchone()[0]
            db.execute("INSERT OR IGNORE INTO removed_assets SELECT a.id,a.pack FROM pending_chunks c JOIN pending_parts p USING(owner,generation) JOIN assets a ON a.id=p.asset WHERE "+clause,args)
            db.execute("DELETE FROM pending_chunks WHERE "+clause,args)
        if count and os.environ.get("NOVEL_TTS_POOL_GC_ON_DELETE","1")!="0":
            db.execute("""DELETE FROM assets WHERE id IN (SELECT id FROM removed_assets)
                AND NOT EXISTS(SELECT 1 FROM refs WHERE asset=assets.id)
                AND NOT EXISTS(SELECT 1 FROM staged WHERE asset=assets.id)
                AND NOT EXISTS(SELECT 1 FROM pending_parts WHERE asset=assets.id)""")
            db.execute("DELETE FROM packs WHERE id IN (SELECT pack FROM removed_assets) AND NOT EXISTS(SELECT 1 FROM assets WHERE pack=packs.id)")
    if count:pool._coverage_changed((scope,))
    return count
