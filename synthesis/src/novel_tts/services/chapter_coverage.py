"""Read-only local chapter coverage of validated committed checkpoint occurrences."""
from bisect import bisect_right
from collections import OrderedDict
from functools import lru_cache
import hashlib
import json
import threading
import time

from ..assets import store
from ..config import settings
from . import pool_corpus, partials, synth
from .sampling import SamplingParams

_LOCK=threading.RLock()
_CACHE=OrderedDict()
_MAX_SCOPES=12
_FULL_REFRESH_SECONDS=60.


@lru_cache(maxsize=65536)
def _expected_parts(config,raw,before,after,auto,use_markup,quote,legacy,limit):
    # Use the actual streaming normalizer, contextual markup, split, hash
    # and original character shares. Never estimate coverage from raw row
    # count or a sentence's global reuse key.
    if len(str(raw or "").strip())>limit:return ()
    prepared=synth._prepared_sentences([raw])
    if not prepared or len(prepared[0][1])>limit:return ()
    text=prepared[0][1]
    if auto:text=synth.streaming_context_markup(text,before,after)
    unit=synth._unit_from_marked_sentence(text,split_markup=use_markup,split_dialogue=quote,legacy=legacy)
    if unit is None or max((len(p.text) for p in unit.parts),default=0)>limit:return ()
    shares=synth.streaming_part_char_shares(raw,unit)
    return tuple((*synth.streaming_part_hashes(config,raw,part,i),shares[i]) for i,part in enumerate(unit.parts))


def _match_chunk(meta,h,refs,scope,config,rate,fmt,bitrate,chunk_size,auto,use_markup,quote,hash_sentences,on_match=None):
    chapters=meta.get("chapters") or {}
    chapter=chapters.get(str(h["chapter"]))
    if chapter is None or h["chunk"]<0:return ()
    lines=chapter.get("sentences") or []
    first=int(h["chunk"])*chunk_size
    group=lines[first:first+chunk_size]
    if not group or hash_sentences(group)!=h["group_hash"]:return ()
    owner,gen=pool_corpus.checkpoint_ids(scope,h["chapter"],h["chunk"],h["group_hash"],config,rate,fmt,bitrate)
    if (owner,gen)!=(h["owner"],h["generation"]):return ()
    legacy=False
    if quote and any("『" in line or "「" in line for line in group):
        header=partials.read_header(partials.part_path(scope,h["chapter"],h["chunk"]))
        legacy=bool(header and not (header.get("params") or {}).get("embedded_char_v2"))
    grouped={}
    for row in refs:
        i=row["sentence"]
        if 0<=i<len(group):
            grouped.setdefault(i,[]).append(row)
    matched=[]
    limit=synth._engine_text_limit()
    for i,items in grouped.items():
        absolute=first+i
        before=lines[absolute-1] if auto and absolute else ""
        after=lines[absolute+1] if auto and absolute+1<len(lines) else ""
        expected=_expected_parts(config,group[i],before,after,auto,use_markup,quote,legacy,limit)
        if not expected:continue
        ids=set();chars=0;soft_parts=soft_chars=0
        for item in items:
            part,slot=item["part"],item["slot"]
            if part in ids or not 0<=part<len(expected) or not 0<=slot<8:continue
            base,spoken,share=expected[part]
            # Existing checkpoints preserve their recorded legal variation
            # slot (even if global variant limit later changed), same as resume.
            if (item["key"]!=synth.streaming_variant_key(base,slot) or
                    item["reuse_key"]!=synth.streaming_reuse_key(spoken,slot)):continue
            if on_match is not None:on_match(absolute,item,share)
            ids.add(part);chars+=share
            if item.get("soft_pending"):
                soft_parts+=1;soft_chars+=share
        if ids:matched.append((absolute,chars,len(ids)==len(expected),len(ids),soft_parts,soft_chars))
    return tuple(matched)


def _config(entry,job):
    voice_id=str(entry.get("voice_id") or "")
    if not voice_id or not store.exists(voice_id):raise ValueError("voice identity unavailable")
    voice=store.load(voice_id)
    if voice.voice_id!=voice_id:raise ValueError("voice identity mismatch")
    # Exactly the parameters retained by _prepare_book_job for a resumed
    # persistent scope. The selected export/profile is checked separately.
    if not job or job.get("voice_id")!=voice_id or job.get("variant_id")!=entry.get("variant_id"):
        job={}
    params=SamplingParams.coerce(job.get("sampling"),base=SamplingParams.defaults())
    rate=int(job.get("sample_rate") or settings.sample_rate)
    speed=float(entry.get("speed") or 1.)
    engine=synth._engine_for(voice,job.get("engine") or voice.engine_hint)
    use_markup=synth._uses_inline_markup(engine)
    quote=synth._uses_quote_dialogue(engine)
    auto=bool(job.get("auto_markup",True) and use_markup)
    signature=synth.streaming_config_signature(voice,engine,speed,rate,params,auto,use_markup,quote)
    config=hashlib.sha256(json.dumps(signature,ensure_ascii=False,sort_keys=True,default=str).encode()).hexdigest()[:16]
    return config,rate,auto,use_markup,quote


def pending_counts(meta,entry,job,scope_path,profile,chunk_size,published,hash_sentences):
    """Count only exact local checkpoint rows, never historical global assets.
    Incrementally recalculate changed owner/generation chunks via scope index.
    Published ranges exclude pending rows even if release has not completed.
    """
    pool=pool_corpus.get_pool()
    if pool is None:return {}
    config,rate,auto,use_markup,quote=_config(entry,job)
    fmt,bitrate=pool_corpus.checkpoint_profile(profile["format"],profile["bitrate"])
    scope=pool_corpus.checkpoint_scope_path(scope_path)
    key=(str(pool.db_path),scope,str(meta.get("md5") or ""),str(meta.get("updated_at") or ""),
         chunk_size,config,rate,fmt,bitrate)
    # Single calculator avoids several selected huge books rebuilding their
    # cold caches simultaneously. The writer uses a completely separate lock.
    with _LOCK:
        revision=pool.checkpoint_coverage_revision(scope)
        now=time.monotonic()
        old=_CACHE.get(key)
        force=old is None or now-old["full_at"]>=_FULL_REFRESH_SECONDS
        if old is None or force or old["revision"]!=revision:
            previous={} if old is None else old["chunks"]
            known={k:v[0] for k,v in previous.items()}
            headers,changed=pool.checkpoint_coverage_snapshot(scope,config,rate,fmt,bitrate,known,force)
            chunks={}
            for h in headers:
                ident=(h["owner"],h["generation"])
                if ident not in changed and ident in previous:
                    chunks[ident]=previous[ident]
                else:
                    matches=_match_chunk(meta,h,changed.get(ident,()),scope,config,rate,fmt,bitrate,
                                         chunk_size,auto,use_markup,quote,hash_sentences)
                    chunks[ident]=((h["refs"],h["soft_refs"]),h["chapter"],matches)
            old=dict(revision=revision,full_at=now if force else old["full_at"],chunks=chunks)
            _CACHE[key]=old
        _CACHE.move_to_end(key)
        while len(_CACHE)>_MAX_SCOPES:_CACHE.popitem(last=False)
        # Existing variant_stats owns the published range map. A new manifest
        # can invalidate this aggregation without changing pending rows yet.
        if old.get("published") is published and "totals" in old:return old["totals"]
        bounds={i:([x[0] for x in spans],spans) for i,spans in published.items()}
        totals={}
        for _,chapter,matches in old["chunks"].values():
            if not matches:continue
            starts,spans=bounds.get(chapter,([],[]))
            for index,chars,complete,parts,soft_parts,soft_chars in matches:
                pos=bisect_right(starts,index)-1
                if pos>=0 and index<spans[pos][1]:continue
                out=totals.setdefault(chapter,dict(checkpoint_chars=0,checkpoint_sentences=0,
                    checkpoint_parts=0,checkpoint_partial_sentences=0,checkpoint_soft_parts=0,checkpoint_soft_chars=0))
                out["checkpoint_chars"]+=chars
                out["checkpoint_sentences"]+=int(complete)
                out["checkpoint_parts"]+=parts
                out["checkpoint_partial_sentences"]+=int(not complete)
                out["checkpoint_soft_parts"]+=soft_parts
                out["checkpoint_soft_chars"]+=soft_chars
        old["published"]=published
        old["totals"]=totals
        return totals


def augment(rows,meta,entry,job,scope_path,profile,chunk_size,published,hash_sentences,known=True):
    """Return copies; never modify the cached published/playable chapter stats."""
    try:
        pending=pending_counts(meta,entry,job,scope_path,profile,chunk_size,published,hash_sentences) if scope_path and known else {}
    except (OSError,ValueError,RuntimeError,TypeError,KeyError):
        known=False;pending={}
    except Exception:
        # SQLite unavailable/corrupt must never turn unknown coverage into 0%.
        import logging
        logging.getLogger(__name__).warning("chapter checkpoint coverage unavailable",exc_info=True)
        known=False;pending={}
    out=[]
    for row in rows:
        checkpoint=dict(checkpoint_chars=0,checkpoint_sentences=0,checkpoint_parts=0,checkpoint_partial_sentences=0,checkpoint_soft_parts=0,checkpoint_soft_chars=0)
        checkpoint.update(pending.get(row["index"],{}))
        updated=dict(row,**checkpoint,coverage_known=known)
        updated["coverage_chars"]=min(row["chars"],row["done_chars"]+checkpoint["checkpoint_chars"]) if known else None
        updated["coverage_sentences"]=min(row["sentences"],row["done_sentences"]+checkpoint["checkpoint_sentences"]) if known else None
        out.append(updated)
    return out
