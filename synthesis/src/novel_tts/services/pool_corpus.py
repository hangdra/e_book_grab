"""Virtual chunk manifests over independently referenced audio assets."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from functools import lru_cache
from collections import OrderedDict
from pathlib import Path

from ..platform import audio, paths
from .asset_pool import AssetPool, materialize_manifest

KIND = "pool_manifest_v1"
logger = logging.getLogger(__name__)
_CACHE_LOCK = threading.RLock()
_VALID_LOCK = threading.Lock()
_VALID_CACHE = OrderedDict()

def enabled():
    return os.environ.get("NOVEL_TTS_SHARED_POOL", "1") != "0"

def root():
    return paths.data_dir() / "readaloud" / "asset-pool"

@lru_cache(maxsize=8)
def _open(directory):
    return AssetPool(directory)

def get_pool(create=False):
    directory = root()
    if not create and not AssetPool.exists(directory):
        return None
    return _open(directory.resolve())

def owner(path):
    return hashlib.sha256(os.path.normcase(str(Path(path).resolve())).encode("utf-8")).hexdigest()

def is_virtual(manifest):
    return isinstance(manifest, dict) and manifest.get("storage_kind") == KIND and isinstance(manifest.get("pool"), dict)

def read_manifest(path):
    try:
        data = json.loads(Path(path).read_text("utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError):
        return None

def checkpoint_scope_path(scope):
    return os.path.normcase(str(Path(scope).resolve()))


def checkpoint_profile(fmt,bitrate):
    fmt=audio.normalize_format(fmt)
    if fmt not in {"opus","wav","flac"}:
        raise ValueError("持久句级断点仅支持 Opus、WAV、FLAC；请选择受支持格式")
    bitrate=int(bitrate or audio.DEFAULT_BITRATE[fmt]) if fmt=="opus" else 0
    if bitrate<0:raise ValueError("无效音频码率")
    return fmt,bitrate


def checkpoint_ids(scope,chapter,chunk,group_hash,config_key,sample_rate,fmt,bitrate):
    # scope is canonicalized by checkpoint_scope_path.
    owner=hashlib.sha256(json.dumps([scope,int(chapter),int(chunk)],separators=(",",":")).encode()).hexdigest()
    generation=hashlib.sha256(json.dumps([group_hash,config_key,int(sample_rate),fmt,bitrate],
                                       ensure_ascii=False,separators=(",",":")).encode()).hexdigest()
    return owner,generation


class PendingChunk:
    """Durable compressed occurrence checkpoint; no raw partial file is written."""
    def __init__(self,scope,chapter,chunk,group_hash,config_key,sample_rate,fmt,bitrate):
        if not enabled():
            raise ValueError("共享池已关闭，持久合成无法保存逐句断点")
        fmt,bitrate=checkpoint_profile(fmt,bitrate)
        scope=checkpoint_scope_path(scope)
        group_hash=str(group_hash)
        config_key=(config_key if isinstance(config_key,str) else
                    json.dumps(config_key,sort_keys=True,ensure_ascii=False,separators=(",",":")))
        if not group_hash or not config_key or int(chapter)<0 or int(chunk)<0 or int(sample_rate)<=0:
            raise ValueError("无效逐句断点范围")
        own,gen=checkpoint_ids(scope,chapter,chunk,group_hash,config_key,sample_rate,fmt,bitrate)
        self.identity=dict(owner=own,generation=gen)
        self.corrected_inputs={}
        self.info=dict(**self.identity,scope=scope,chapter=int(chapter),chunk=int(chunk),
                       group_hash=group_hash,config_key=config_key,rate=int(sample_rate),format=fmt,bitrate=bitrate)
        self.pool=get_pool(create=True)

    def write_info(self,part_ident):
        spoken=self.corrected_inputs.get(part_ident)
        return dict(self.info,corrected_input=spoken) if spoken else self.info

    def get_any(self,part_ident):
        return self.pool.checkpoint_get(self.identity["owner"],self.identity["generation"],part_ident)

    def get_all(self):
        return self.pool.checkpoint_get_all(self.identity["owner"],self.identity["generation"])

    def get(self,part_ident,key,reuse_key,slot):
        item=self.get_any(part_ident)
        return item if self.pool._same_pending(item,str(key),str(reuse_key or ""),int(slot)) else None

    def read(self,metadata):
        return self.pool.checkpoint_read(self.identity["owner"],self.identity["generation"],metadata)

    def put(self,part_ident,key,reuse_key,slot,pcm,seed=None,raw_peak=None,asset_id=None,soft=None):
        return self.pool.checkpoint_put(self.write_info(part_ident),part_ident,key,reuse_key,slot,pcm,seed,raw_peak,asset_id,soft)

    def compose(self,parts,gain,count):
        return self.pool.checkpoint_compose(self.info,parts,gain,count)

    def release(self):
        return self.pool.checkpoint_release(self.identity["owner"],self.identity["generation"])


def pending_chunk(scope,chapter,chunk,group_hash,config_key,sample_rate,fmt,bitrate):
    return PendingChunk(scope,chapter,chunk,group_hash,config_key,sample_rate,fmt,bitrate)


def checkpoint_scope(scope):
    pool=get_pool()
    return pool.checkpoint_scope(checkpoint_scope_path(scope)) if pool else []


def release_checkpoint(identity):
    pool=get_pool()
    if pool and isinstance(identity,dict) and identity.get("owner") and identity.get("generation"):
        return pool.checkpoint_release(identity["owner"],identity["generation"])
    return 0


def prepare(result, manifest_path, fmt, bitrate, *, restore=None):
    direct = getattr(result,"pool_recipe",None)
    if not enabled():
        if direct is not None:raise RuntimeError("共享断点无法在关闭共享池时发布")
        return None
    if fmt not in ("opus", "wav", "flac"):
        if direct is not None:raise ValueError("不支持的共享断点输出格式")
        return None
    if direct is None and (getattr(result,"pool_pcm",None) is None or result.pool_gain is None):
        return None
    pool = get_pool(create=True)
    if direct is not None:
        checkpoint=getattr(result,"pending_checkpoint",None)
        expected_fmt, expected_bitrate=checkpoint_profile(fmt,bitrate)
        if checkpoint is None or direct.get("sample_rate") != int(result.sample_rate) or direct.get("format") != expected_fmt or direct.get("bitrate")!=expected_bitrate:
            raise ValueError("持久断点配方的格式/采样率不一致")
        # Revalidate ordered exact occurrences immediately before final refs.
        recipe=checkpoint.compose(direct["parts"],direct["gain"],direct["count"])
        if recipe!=direct:
            raise ValueError("持久断点配方已变化")
        if restore is not None:
            recipe=restore(recipe)
    else:
        if getattr(result,"pool_pcm",None) is None or result.pool_gain is None:
            return None
        recipe = pool.prepare(result.pool_pcm, int(result.sample_rate), result.reusable_parts,
                              result.pool_gain, fmt, bitrate)
    own=owner(manifest_path)
    # Replaying an interrupted checkpoint publication has the identical final
    # generation. This avoids accumulating unreachable duplicate final refs.
    generation=(hashlib.sha256(json.dumps([checkpoint.identity,recipe],sort_keys=True,
                                           ensure_ascii=False,separators=(",",":")).encode()).hexdigest()
                if direct is not None else uuid.uuid4().hex)
    try:
        pool.publish(own, generation, recipe)
    except BaseException:
        pool.discard(recipe)
        raise
    # Staging pins are consumed by publish; the durable manifest holds a generation.
    recipe = dict(recipe)
    recipe.pop("stage", None)
    rate = int(recipe["sample_rate"])
    samples = int(recipe["count"])
    logical = (round(samples / rate * (bitrate or audio.DEFAULT_BITRATE["opus"]) / 8)
               if fmt == "opus" else samples*2 + 44)
    meta={"storage_kind": KIND, "pool": recipe, "pool_owner": own,
          "pool_generation": generation, "logical_bytes": logical}
    if direct is not None:
        meta["pending_checkpoint"] = dict(checkpoint.identity)
    return meta

def valid(manifest, cached=False):
    if not is_virtual(manifest):
        return False
    key = (str(root()), manifest.get("pool_owner"), manifest.get("pool_generation"))
    if cached:
        with _VALID_LOCK:
            prior = _VALID_CACHE.get(key)
            if prior and time.monotonic() - prior[0] < 120:
                _VALID_CACHE.move_to_end(key)
                return prior[1]
    try:
        pool = get_pool()
        yes = bool(pool and pool.has_owner(manifest["pool_owner"], manifest["pool_generation"])
                   and pool.validate(manifest["pool"]))
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        yes = False
    if cached:
        with _VALID_LOCK:
            _VALID_CACHE[key] = (time.monotonic(),yes)
            _VALID_CACHE.move_to_end(key)
            while len(_VALID_CACHE)>8192:
                _VALID_CACHE.popitem(last=False)
    return yes

def valid_many(manifests, *, cached=True):
    """Reuse existing per-generation TTL and batch only actual cold misses."""
    manifests=list(manifests)
    results=[False]*len(manifests);misses=[]
    root_key=str(root());now=time.monotonic()
    with _VALID_LOCK:
        for i,m in enumerate(manifests):
            if not is_virtual(m):continue
            key=(root_key,m.get("pool_owner"),m.get("pool_generation"))
            prior=_VALID_CACHE.get(key) if cached else None
            if prior and now-prior[0]<120:
                results[i]=prior[1];_VALID_CACHE.move_to_end(key)
            else:misses.append((i,key,m))
    if len(misses)==1:
        i,_,m=misses[0];results[i]=valid(m,cached=cached)
        return results
    if not misses:return results
    try:pool=get_pool()
    except (OSError,ValueError,sqlite3.Error):pool=None
    for start in range(0,len(misses),128):
        block=misses[start:start+128]
        values=pool.validate_manifests([m for _,_,m in block]) if pool else [False]*len(block)
        for (i,_,_),value in zip(block,values):results[i]=value
        if cached:
            with _VALID_LOCK:
                tick=time.monotonic()
                for (_,key,_),value in zip(block,values):
                    _VALID_CACHE[key]=(tick,value);_VALID_CACHE.move_to_end(key)
                while len(_VALID_CACHE)>8192:_VALID_CACHE.popitem(last=False)
    return results


def release(manifest, path):
    # Only release refs of a real manifest that belonged to this exact path.
    # Archived manifests retain their original refs; never infer from book title.
    if not is_virtual(manifest) or manifest.get("pool_owner") != owner(path):
        return 0
    pool = get_pool()
    with _VALID_LOCK:
        _VALID_CACHE.pop((str(root()), manifest["pool_owner"], manifest["pool_generation"]), None)
    return pool.release(manifest["pool_owner"], manifest["pool_generation"]) if pool else 0

def collect_manifests(folder, pattern="*.json"):
    result = []
    for path in Path(folder).glob(pattern):
        manifest = read_manifest(path)
        if is_virtual(manifest):
            result.append((path,manifest))
    return result

def release_removed(rows):
    released = 0
    for path, manifest in rows:
        if not path.exists():
            try:
                released += release(manifest,path)
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                logger.warning("共享引用保留待安全核对", exc_info=True)
    # Only explicit deletion of a real new-pool manifest may trigger collection.
    # No legacy files, archived manifest references, staged or live assets are collected.
    if released and os.environ.get("NOVEL_TTS_POOL_GC_ON_DELETE", "1") != "0":
        try:
            get_pool().gc(dry_run=False)
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            logger.warning("共享池零引用资产暂留待下次回收", exc_info=True)

def _cache_dir():
    return paths.cache_dir() / "shared-pool-playback"

def _prune(directory, keep, limit=512*1024**2):
    # Only disposable generation-keyed audio. Retain recently served files;
    # never unlink physical assets or legacy audio. Windows open readers prevent deletion.
    entries = []
    for p in directory.glob("*"):
        if not p.is_file() or p == keep or not p.name.startswith("pool-"):
            continue
        try:
            st=p.stat()
            entries.append((st.st_mtime,st.st_size,p))
        except OSError:
            pass
    total=sum(x[1] for x in entries) + (keep.stat().st_size if keep.exists() else 0)
    now=time.time()
    for stamp,size,path in sorted(entries):
        if now-stamp < 120:
            continue
        if total <= limit and now-stamp < 3600:
            continue
        try:
            path.unlink()
            total-=size
        except OSError:
            pass

def materialize(manifest, fmt="wav", bitrate=None, dest_dir=None):
    if not valid(manifest):
        raise FileNotFoundError("共享语料引用或资产缺失")
    fmt=audio.normalize_format(fmt)
    generation=manifest["pool_generation"]
    # Never trust generation or owner strings as filesystem paths.
    digest=hashlib.sha256(json.dumps([generation,manifest["pool"],fmt,bitrate],
                                    sort_keys=True,separators=(",",":")).encode()).hexdigest()
    directory=Path(dest_dir) if dest_dir is not None else _cache_dir()
    path=directory / ("pool-"+digest+"."+audio.FORMAT_EXT[fmt])
    with _CACHE_LOCK:
        if not path.is_file() or path.stat().st_size <= 0:
            materialize_manifest(manifest,path,root(),fmt=fmt,bitrate=bitrate,pool=get_pool())
        if dest_dir is None:
            # Access stamp for TTL/eviction; not used as an asset version.
            try:
                os.utime(path,None)
            except OSError:
                pass
            _prune(directory,path)
    return path,fmt

def public_manifest(manifest, path, fmt, bitrate=None):
    data=dict(manifest)
    for key in ("storage_kind","pool","pool_owner","pool_generation","logical_bytes"):
        data.pop(key,None)
    data.pop("pending_checkpoint",None)
    data.update(format=fmt,ext=audio.FORMAT_EXT[fmt],bytes=Path(path).stat().st_size)
    if fmt in ("wav","flac"):
        data["bitrate"]=0
    elif bitrate is not None:
        data["bitrate"]=int(bitrate or audio.DEFAULT_BITRATE.get(fmt,0))
    elif fmt != manifest.get("format") or not data.get("bitrate"):
        data["bitrate"]=int(audio.DEFAULT_BITRATE.get(fmt,0))
    return data

def dashboard_stats():
    from .pool_summary import dashboard_snapshot
    return dict(dashboard_snapshot.get(root()), enabled=enabled(), storage_mode="per-segment")


def stats():
    pool=get_pool()
    data=pool.stats() if pool else {"assets":0,"references":0,"bytes":0,"reclaimable_bytes":0,
                                   "logical_reference_bytes":0,"saved_reference_bytes":0,
                                   "db_physical_bytes":0,"pending_chunks":0,"pending_refs":0,"pending_soft_refs":0,
                                   "pending_unique_bytes":0,"pending_only_bytes":0,"pending_logical_bytes":0}
    cache_bytes = 0
    for path in _cache_dir().glob("pool-*"):
        try:
            cache_bytes += path.stat().st_size if path.is_file() else 0
        except OSError:
            pass
    return dict(data, enabled=enabled(), storage_mode="per-segment", playback_cache_bytes=cache_bytes)
