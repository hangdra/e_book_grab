"""Live reader synthesis using the exact durable batch speech pipeline."""
from __future__ import annotations

from ..engines import lifecycle as _gpu_lifecycle

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing

from ..platform import paths
from ..engines import performance
from . import synth, pool_corpus, corpus_activity
from .sampling import SamplingParams

logger=logging.getLogger(__name__)
_LOCK=threading.RLock()
_PRUNED={}


def _digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,
                                    separators=(",",":"),default=str).encode("utf8")).hexdigest()


def _variant_limit():
    try:
        return max(0,min(8,int(os.getenv("NOVEL_TTS_SENTENCE_VARIANTS","4"))))
    except ValueError:
        return 4


def _profile(profile):
    if profile is None:
        from . import library
        profile=library.reader_profile()
    return pool_corpus.checkpoint_profile(profile.get("format","opus"),profile.get("bitrate",0))


def _db_path():
    return pool_corpus.root()/"live-recipes.sqlite3"


def _connect(create=False):
    path=_db_path()
    if not create and not path.is_file():
        return None
    path.parent.mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect(path,timeout=5)
    db.row_factory=sqlite3.Row
    if create:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("""CREATE TABLE IF NOT EXISTS live_recipes(
          key TEXT PRIMARY KEY,owner TEXT NOT NULL,generation TEXT NOT NULL,
          payload TEXT NOT NULL,accessed REAL NOT NULL,retiring INTEGER NOT NULL DEFAULT 0)""")
        db.execute("CREATE INDEX IF NOT EXISTS live_access ON live_recipes(accessed)")
        db.commit()
    return db


def _contexts(texts,contexts=None,context_before=None,context_after=None):
    if contexts is not None:
        if len(contexts)!=len(texts):
            raise ValueError("live context/text count mismatch")
        pairs=contexts
    elif isinstance(context_before,(list,tuple)) or isinstance(context_after,(list,tuple)):
        before=context_before if isinstance(context_before,(list,tuple)) else [context_before]*len(texts)
        after=context_after if isinstance(context_after,(list,tuple)) else [context_after]*len(texts)
        if len(before)!=len(texts) or len(after)!=len(texts):
            raise ValueError("live context/text count mismatch")
        pairs=zip(before,after)
    else:
        pairs=[(texts[i-1] if i else context_before,
                texts[i+1] if i+1<len(texts) else context_after) for i in range(len(texts))]
    def edge(value):
        value=str(value or "").strip()
        return value if len(value)<=synth._engine_text_limit() else ""
    return [(edge(a),edge(b)) for a,b in pairs]


def _config(voice,engine_name,speed,rate,sampling,auto_markup):
    engine=synth._engine_for(voice,engine_name)
    params=SamplingParams.coerce(sampling,base=SamplingParams.defaults())
    use_markup=synth._uses_inline_markup(engine)
    quote=synth._uses_quote_dialogue(engine)
    sig=synth.streaming_config_signature(voice,engine,speed,rate,params,
                                         bool(auto_markup and use_markup),use_markup,quote)
    return engine,params,sig


def _result_payload(result):
    return dict(recipe=result.pool_recipe,segments=synth._segments_payload(result.segments),
                engine=result.engine,sampling=result.sampling,elapsed_ms=result.elapsed_ms,
                timing=result.timing,reused_parts=result.reused_parts)


def _decode_result(payload):
    recipe=payload["recipe"]
    infos=[]
    for row in payload.get("segments") or []:
        parts=[synth.SegmentPartInfo(**p) for p in row.get("parts") or []]
        infos.append(synth.SegmentInfo(text=row["text"],start_ms=row["start_ms"],
            duration_ms=row["duration_ms"],pause_after_ms=row["pause_after_ms"],
            index=row["index"],parts=parts))
    return synth.SynthResult(audio=None,sample_rate=int(recipe["sample_rate"]),cache_key="",
        cached=True,engine=payload["engine"],elapsed_ms=0,segments=infos,
        timing={"live_recipe_hit":1},sampling=payload.get("sampling") or {},
        reusable_parts=recipe["parts"],reused_parts=len(recipe["parts"]),
        pool_recipe=recipe,pool_gain=recipe["gain"],audio_sample_count=int(recipe["count"]),
        available_immediately=True)


def _lookup_live(key):
    pool=pool_corpus.get_pool()
    if pool is None:
        return None
    with _LOCK:
        db=_connect()
        if db is None:
            return None
        try:
            row=db.execute("SELECT * FROM live_recipes WHERE key=? AND retiring=0",(key,)).fetchone()
            if row is None:
                return None
            payload=json.loads(row["payload"])
            if not pool.has_owner(row["owner"],row["generation"]) or not pool.validate(payload["recipe"]):
                return None
            db.execute("UPDATE live_recipes SET accessed=? WHERE key=?",(time.time(),key))
            db.commit()
            return _decode_result(payload)
        except (OSError,ValueError,KeyError,TypeError,sqlite3.Error):
            return None
        finally:
            db.close()


def _publish_live(key,result):
    if not result.pool_recipe or not result.pool_recipe.get("parts") or result.pending_checkpoint is None:
        raise ValueError("live result has no durable verified recipe")
    pool=pool_corpus.get_pool()
    if pool is None:
        raise FileNotFoundError("live asset pool unavailable")
    recipe=result.pool_recipe
    owner="live-"+key
    generation=_digest(recipe)
    payload=json.dumps(_result_payload(result),ensure_ascii=False,separators=(",",":"))
    with _LOCK:
        # Publish same immutable final generation before SQLite metadata;
        # pending refs remain until the live metadata commit succeeds.
        pool.publish(owner,generation,recipe)
        with closing(_connect(create=True)) as db, db:
            prior=db.execute("SELECT owner,generation FROM live_recipes WHERE key=?",(key,)).fetchone()
            db.execute("""INSERT INTO live_recipes(key,owner,generation,payload,accessed,retiring)
                          VALUES(?,?,?,?,?,0) ON CONFLICT(key) DO UPDATE SET owner=excluded.owner,
                          generation=excluded.generation,payload=excluded.payload,
                          accessed=excluded.accessed,retiring=0""",
                       (key,owner,generation,payload,time.time()))
        try:
            result.pending_checkpoint.release()
            if prior and tuple(prior)!=(owner,generation):
                pool.release(prior["owner"],prior["generation"])
        except (OSError,ValueError,RuntimeError,sqlite3.Error):
            logger.warning("live recipe committed; old/pending references retained safely",exc_info=True)
    result.pending_checkpoint=None


@corpus_activity.guarded
def prune_live(max_entries=50000,ttl_days=30,grace_sec=3600):
    """Release only expired LIVE owners; never touch formal/partial refs."""
    pool=pool_corpus.get_pool()
    if pool is None:
        return 0
    now=time.time()
    with _LOCK:
        db=_connect()
        if db is None:
            return 0
        try:
            with db:
                db.execute("UPDATE live_recipes SET retiring=1 WHERE accessed<?",(now-max(1,ttl_days)*86400,))
                excess=max(0,db.execute("SELECT count(*) FROM live_recipes WHERE retiring=0").fetchone()[0]-max(1,max_entries))
                if excess:
                    db.execute("""UPDATE live_recipes SET retiring=1 WHERE key IN (
                       SELECT key FROM live_recipes WHERE retiring=0 AND accessed<?
                       ORDER BY accessed LIMIT ?)""",(now-max(60,grace_sec),excess))
            rows=db.execute("SELECT key,owner,generation FROM live_recipes WHERE retiring=1 LIMIT 256").fetchall()
            released=0
            for row in rows:
                if not row["owner"].startswith("live-"):
                    continue
                pool.release(row["owner"],row["generation"])
                with db:
                    db.execute("DELETE FROM live_recipes WHERE key=? AND generation=? AND retiring=1",
                               (row["key"],row["generation"]))
                released+=1
            return released
        finally:
            db.close()


def _prune_periodic():
    key=str(_db_path())
    now=time.monotonic()
    if now-_PRUNED.get(key,-1e9)>60:
        _PRUNED[key]=now
        try:
            prune_live()
        except (OSError,ValueError,RuntimeError,sqlite3.Error):
            logger.debug("live reference cleanup deferred",exc_info=True)


@corpus_activity.guarded
def live_audio(result):
    """Actual decoded PCM only when playback asks for it."""
    if result.audio is not None:
        return result.audio
    pool=pool_corpus.get_pool()
    if pool is None or result.pool_recipe is None:
        raise FileNotFoundError("live speech asset unavailable")
    pcm=pool.read(result.pool_recipe)
    if len(pcm)!=result.sample_count:
        raise ValueError("live playback sample count mismatch")
    return pcm


@corpus_activity.guarded
@_gpu_lifecycle.scoped
def live_synthesize(texts,voice,*,speed=1.,engine_name=None,sample_rate=24000,
                    sampling=None,auto_markup=True,use_cache=True,should_stop=None,
                    on_result=None,on_failed=None,contexts=None,context_before=None,context_after=None,
                    variant_locations=None,scope_ids=None,interactive_priority=False,
                    profile=None,cache_only=False):
    """Process up to 32 original sentences via one rolling batch request.

    Caller invokes one urgent sentence first, then the remaining window.
    Callbacks expose only committed recipes; no placeholder sound is returned.
    """
    texts=[str(t or "").strip() for t in texts]
    if not 0<len(texts)<=32:
        raise ValueError("live window must contain 1–32 sentences")
    if not use_cache:
        raise ValueError("live shared prefetch requires validated cache reuse")
    pairs=_contexts(texts,contexts,context_before,context_after)
    if variant_locations is None:
        locations=[0]*len(texts); exact=[False]*len(texts)
    else:
        if len(variant_locations)!=len(texts):
            raise ValueError("live variant location count mismatch")
        exact=[v is not None for v in variant_locations]
        locations=[int(v or 0) for v in variant_locations]
    cap=_variant_limit()
    fmt,bitrate=_profile(profile)
    engine,params,sig=_config(voice,engine_name,speed,sample_rate,sampling,auto_markup)
    keys=[_digest(["live-v1",sig,fmt,bitrate,text,pairs[i] if sig["auto_markup"] else None,
                   locations[i]%max(1,cap),cap,exact[i]]) for i,text in enumerate(texts)]
    ready=set();failed=set();active=[];seen={};scopes=[]
    for i,key in enumerate(keys):
        ordinal=seen.get(key,0);seen[key]=ordinal+1
        # Never use untrusted client book IDs or scope strings as paths.
        scopes.append(paths.data_dir()/"readaloud"/"live-pending"/key/str(ordinal))
    def report(i,result):
        if i in ready or i in failed:
            return
        ready.add(i)
        if on_result:
            on_result(i,result)
    def fail(i,detail):
        if i in ready or i in failed:
            return
        failed.add(i)
        if on_failed:
            on_failed(i,detail)
    for i,text in enumerate(texts):
        if should_stop and should_stop():
            return dict(stopped=True,ready=len(ready),failed=len(failed))
        if not text or len(text)>synth._engine_text_limit():
            fail(i,dict(reason="input_too_long" if text else "empty_input",
                        text=text,sentence_index=0,part_index=None,attempts=0,
                        message="实时朗读文本为空或超出单句安全上限"))
            continue
        result=_lookup_live(keys[i])
        if result is not None:
            report(i,result)
        else:
            active.append(i)
    if not active:
        return dict(stopped=False,ready=len(ready),failed=len(failed))
    if cache_only and pool_corpus.get_pool() is None:
        return dict(stopped=False,ready=len(ready),failed=len(failed),missing=len(active))

    groups=[[texts[i]] for i in active]
    def factory(*args):
        return pool_corpus.pending_chunk(*args,fmt=fmt,bitrate=bitrate)
    def lookup(requests,rate,semantic=False):
        pool=pool_corpus.get_pool()
        return pool.lookup(requests,rate,semantic=semantic,fmt=fmt,bitrate=bitrate) if pool else {}
    lookup.semantic=lambda requests,rate:lookup(requests,rate,True)
    def alternate(requests,rate):
        hits={}
        for slot in range(cap):
            pending=[(i,g,base,spoken) for i,g,base,spoken,wanted in requests
                     if i not in hits and slot!=wanted and not exact[active[g]]]
            if not pending:
                continue
            queries=[(i,g,base if slot==0 else hashlib.sha256(f"{base}:variant:{slot}".encode()).hexdigest())
                     for i,g,base,_ in pending]
            found=lookup(queries,rate)
            found.update(lookup([(i,g,hashlib.sha256(f"spoken-v1:{spoken}:{slot}".encode()).hexdigest())
                                 for i,g,_,spoken in pending if i not in found],rate,True))
            hits.update({i:(pcm,slot) for i,pcm in found.items()})
        return hits
    lookup.alternate=alternate
    def completed(g,result):
        i=active[g]
        if i in ready or i in failed:
            return
        try:
            _publish_live(keys[i],result)
        except (OSError,ValueError,RuntimeError,sqlite3.Error,TypeError,KeyError,IndexError):
            # One invalid recipe or a row-specific publication failure must
            # not turn unrelated valid ready/running tasks into failures.
            # Never fake an audio result: a pending checkpoint remains
            # durable until pool refs AND live metadata have committed.
            logger.warning("live recipe publication failed for group %d; keep checkpoint",g,exc_info=True)
            fail(i,dict(sentence_index=0,part_index=None,reason="live_publish_failed",
                        attempts=0,retry_count=0,
                        message="实时语料发布失败，已持久断点保留，请重试"))
            return
        report(i,result)
    # Coordinator owns priority/stop semantics; this core must not set the
    # interactive event because its own should_stop may inspect that event.
    with performance.suspend_pipeline():
        outcome=synth.synthesize_groups_streaming(groups,voice,speed=speed,engine_name=engine.name,
            sample_rate=sample_rate,sampling=params,auto_markup=auto_markup,
            partial_dirs=[scopes[i] for i in active],group_keys=[(0,0)]*len(active),
            checkpoint_factory=factory,previous_parts=lookup,
            variant_locations=[locations[i] for i in active],item_contexts=[pairs[i] for i in active],
            live_mode=True,cache_only=cache_only,interactive_priority=interactive_priority,
            should_stop=should_stop,on_group=completed,
            on_failed_group=lambda g,detail:fail(active[g],detail))
    _prune_periodic()
    return dict(stopped=bool(outcome.get("stopped")),ready=len(ready),failed=len(failed),
                missing=len(texts)-len(ready)-len(failed))


def live_lookup(text,voice,scope_id=None,**kwargs):
    """CPU/cache-only lookup: never starts GPU inference."""
    results=[]
    kwargs.pop("on_result",None)
    kwargs.pop("cache_only",None)
    live_synthesize([text],voice,cache_only=True,on_result=lambda _,r:results.append(r),**kwargs)
    return results[0] if results else None
