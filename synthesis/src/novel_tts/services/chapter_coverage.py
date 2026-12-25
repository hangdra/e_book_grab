"""Read-only local chapter coverage of validated committed checkpoint occurrences."""
from bisect import bisect_right
from collections import OrderedDict
from functools import lru_cache
import hashlib
import json
import threading
import sys
from pathlib import Path

from ..assets import store
from ..config import settings
from . import pool_corpus, partials, synth
from .sampling import SamplingParams

_LOCK=threading.RLock()
_CACHE=OrderedDict()
_MAX_SCOPES=12
# Additional conservative bound for cached token strings and verified match
# tuples. Per-scope current response is exact even when too large to retain.
_MAX_CACHE_BYTES=256*1024**2


def _cache_weight(chunks):
    return sum(512+sys.getsizeof(signature[-1])+sys.getsizeof(matches)+320*len(matches)
               for signature,_,matches in chunks.values())


def _remember(key,value):
    # An exceptional huge scope remains accurately calculated, but is not
    # allowed to pin an unbounded cache. Other scopes retain their LRU policy.
    _CACHE.pop(key,None)
    if value["cache_bytes"]>_MAX_CACHE_BYTES:return
    _CACHE[key]=value
    while (len(_CACHE)>_MAX_SCOPES or
           sum(v["cache_bytes"] for v in _CACHE.values())>_MAX_CACHE_BYTES):
        _CACHE.popitem(last=False)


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


def _match_chunk(meta,h,refs,scope,config,rate,fmt,bitrate,chunk_size,auto,use_markup,quote,hash_sentences,on_match=None,legacy_override=None):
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
        if legacy_override is None:
            header=partials.read_header(partials.part_path(scope,h["chapter"],h["chunk"]))
            legacy=bool(header and not (header.get("params") or {}).get("embedded_char_v2"))
        else:
            legacy=bool(legacy_override)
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


def _legacy_chunks(scope,quote):
    """Only existing historical .part headers, never PCM or per-nonexistent-file probes.

    A legacy header can alter the expected quotation split independently of
    SQLite. Preserve exact matching even if an external process replaces it.
    """
    if not quote:return frozenset()
    legacy=set()
    for path in Path(scope).glob("*.part"):
        try:
            chapter,chunk=map(int,path.stem.split("-"))
        except ValueError:
            continue
        if path.name!=partials.part_path(scope,chapter,chunk).name:continue
        header=partials.read_header(path)
        if header and not (header.get("params") or {}).get("embedded_char_v2"):
            legacy.add((chapter,chunk))
    return frozenset(legacy)


def pending_counts(meta,entry,job,scope_path,profile,chunk_size,published,hash_sentences):
    """Exact current local checkpoint coverage, with incremental Python matching.

    Each GET gets a read-only SQLite native change token for scoped metadata;
    no timer forces a full Python scan. Identical generations retain verified
    matches. Actual row replacement/deletion, external commits, profile/body
    changes and legacy header changes are observed without trusting count alone.
    Only changed chapter aggregates are rebuilt, including publication handoff.
    """
    pool=pool_corpus.get_pool()
    if pool is None:return {}
    config,rate,auto,use_markup,quote=_config(entry,job)
    fmt,bitrate=pool_corpus.checkpoint_profile(profile["format"],profile["bitrate"])
    scope=pool_corpus.checkpoint_scope_path(scope_path)
    key=(str(pool.db_path),scope,str(meta.get("md5") or ""),str(meta.get("updated_at") or ""),
         chunk_size,config,rate,fmt,bitrate,synth._engine_text_limit())
    # This lock protects one verified result/cache namespace, not the writer.
    # SQLite releases the GIL in the exact native metadata query and closes its
    # read transaction before Python matching. It does not decode audio.
    with _LOCK:
        old=_CACHE.get(key) or {}
        previous=old.get("chunks",{})
        legacy=_legacy_chunks(scope,quote)
        legacy_changed=legacy.symmetric_difference(old.get("legacy",frozenset()))
        known={ident:value[0] for ident,value in previous.items()
               if (value[0][0],value[0][1]) not in legacy_changed}
        headers,changed=pool.checkpoint_coverage_exact_snapshot(scope,config,rate,fmt,bitrate,known)
        same=not changed and len(headers)==len(previous)
        if same:
            chunks=previous
            dirty=set()
        else:
            chunks={}
            dirty=set()
            for h in headers:
                ident=(h["owner"],h["generation"])
                if ident not in changed and ident in previous:
                    chunks[ident]=previous[ident]
                else:
                    matches=_match_chunk(meta,h,changed.get(ident,()),scope,config,rate,fmt,bitrate,
                                         chunk_size,auto,use_markup,quote,hash_sentences,
                                         legacy_override=(h["chapter"],h["chunk"]) in legacy)
                    chunks[ident]=(h["coverage_token"],h["chapter"],matches)
                    dirty.add(h["chapter"])
                    if ident in previous:dirty.add(previous[ident][1])
            dirty.update(value[1] for ident,value in previous.items() if ident not in chunks)
        if key in _CACHE:_CACHE.move_to_end(key)
        if same and "by_chapter" in old:
            by_chapter=old["by_chapter"]
        else:
            by_chapter={}
            for _,chapter,matches in chunks.values():
                if matches:by_chapter.setdefault(chapter,[]).append(matches)
        # Compare actual copied ranges, not only the Python identity of the map.
        published_spans={i:tuple(tuple(span) for span in published.get(i,())) for i in by_chapter}
        prior_spans=old.get("published_spans",{})
        if same and published_spans==prior_spans and "totals" in old:
            old["legacy"]=legacy
            return old["totals"]
        dirty.update(i for i,spans in published_spans.items() if prior_spans.get(i)!=spans)
        dirty.update(i for i in prior_spans if i not in published_spans)
        totals=dict(old.get("totals",{}))
        for chapter in dirty:
            spans=published_spans.get(chapter,())
            starts=[x[0] for x in spans]
            out=dict(checkpoint_chars=0,checkpoint_sentences=0,checkpoint_parts=0,
                     checkpoint_partial_sentences=0,checkpoint_soft_parts=0,checkpoint_soft_chars=0)
            for matches in by_chapter.get(chapter,()):
                for index,chars,complete,parts,soft_parts,soft_chars in matches:
                    pos=bisect_right(starts,index)-1
                    if pos>=0 and index<spans[pos][1]:continue
                    out["checkpoint_chars"]+=chars
                    out["checkpoint_sentences"]+=int(complete)
                    out["checkpoint_parts"]+=parts
                    out["checkpoint_partial_sentences"]+=int(not complete)
                    out["checkpoint_soft_parts"]+=soft_parts
                    out["checkpoint_soft_chars"]+=soft_chars
            if out["checkpoint_parts"]:totals[chapter]=out
            else:totals.pop(chapter,None)
        _remember(key,dict(chunks=chunks,legacy=legacy,by_chapter=by_chapter,
            published_spans=published_spans,totals=totals,
            cache_bytes=old["cache_bytes"] if same and "cache_bytes" in old else _cache_weight(chunks)))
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
