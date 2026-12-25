"""Conservative, offline legacy audio pool migration planner.

No original manifest/audio is changed. The caller provides a disposable pool
root, typically a system TemporaryDirectory, for measured storage simulation.
Plans are not an apply/GC instruction. Legacy Opus is decoded and encoded again
for independent assets; generation loss and changed sentence duration are
explicitly reported. Only legacy reusable_parts (QC accepted) establish keys.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import sqlite3
import tempfile
from collections import OrderedDict
from pathlib import Path

import numpy as np

from .asset_pool import AssetPool
from .reuse_index import sig
from ..platform import audio

KEY = re.compile(r"^[0-9a-f]{64}$")


def _ms(n, rate):
    return int(round(n * 1000 / rate))


def _integer(v):
    if isinstance(v, bool) or int(v) != v:
        raise ValueError("noninteger sample index/count")
    return int(v)


def _digest(pcm):
    return hashlib.sha256(np.rint(np.clip(pcm, -1, 1) * 32767).astype("<i2").tobytes()).hexdigest()


class MigrationPlanner:
    """Plan a deterministic sequence of legacy block replacements.

    Representatives only become global after a block passes the incremental
    physical-storage gate. Same exact legacy key+rate -> at most max_variants
    distinct existing recordings. No semantic matching across unknown config.
    A bounded decode cache keeps at most two source chunks in CPU RAM.
    """
    def __init__(self, scratch_root, max_variants=4):
        self.root = Path(scratch_root).resolve()
        if self.root.exists() and any(self.root.iterdir()):
            raise ValueError("migration scratch root must be empty and disposable")
        self.pool = AssetPool(self.root)
        self.max_variants = max(1, min(4, int(max_variants)))
        self.representatives = {}
        self._decoded = OrderedDict()

    def _read(self, path, rate, stamp):
        path = Path(path).resolve()
        if self.root == path or self.root in path.parents or sig(path) != stamp:
            raise ValueError("invalid or changed legacy source")
        key = (path, rate, stamp)
        if key in self._decoded:
            self._decoded.move_to_end(key)
            return self._decoded[key]
        # Always preserve exact integer sample rate; compressed Opus often
        # exposes 48k native rate while old manifest positions are 24k.
        if path.suffix.lower() in (".wav", ".flac"):
            pcm, sr = audio.load_wav(path)
            if sr != rate:
                raise ValueError("legacy lossless sample rate mismatch")
        else:
            with tempfile.TemporaryDirectory(dir=self.root) as td:
                dst = audio.transcode_to_wav(path, Path(td) / "source.wav", rate)
                pcm, sr = audio.load_wav(dst)
            if sr != rate:
                raise ValueError("legacy decode sample rate mismatch")
        if sig(path) != stamp or pcm.ndim != 1 or not np.isfinite(pcm).all():
            raise ValueError("changed source or invalid PCM")
        self._decoded[key] = pcm
        while len(self._decoded) > 2:
            self._decoded.popitem(last=False)
        return pcm

    def _representative(self, existing, source, start, count, stamp, rate, pcm):
        digest = _digest(pcm)
        for i, rep in enumerate(existing):
            if rep[0] == digest:
                return i, rep
        if len(existing) < self.max_variants:
            rep = (digest, source, start, count, stamp)
            existing.append(rep)
            return len(existing)-1, rep
        # Deterministic nearest-duration choice minimizes timeline shifts.
        i, rep = min(enumerate(existing), key=lambda item: (abs(item[1][3] - count), item[0]))
        return i, rep

    def plan_block(self, manifest_path, audio_path):
        """Return decision, revised manifest/recipe if accepted, and savings.

        All work is in scratch root. Caller must not directly apply recipe
        from a scratch database; actual pool publication must reproduce it.
        """
        mp, ap = Path(manifest_path).resolve(), Path(audio_path).resolve()
        report = dict(source_manifest=str(mp), source_audio=str(ap), accepted=False)
        if self.root in mp.parents or self.root in ap.parents:
            return dict(report, reason="source resides inside scratch pool", safety="reject")
        recipe = None
        published = False
        owner = str(mp)
        generation = "migration-plan"
        try:
            if self.pool.has_owner(owner, generation):
                raise ValueError("block already planned")
            mstamp, astamp = sig(mp), sig(ap)
            old = json.loads(mp.read_text("utf8"))
            if old.get("storage_kind"):
                raise ValueError("not legacy file-backed manifest")
            rate = _integer(old["sample_rate"])
            if rate <= 0 or _integer(old["bytes"]) != astamp[0]:
                raise ValueError("legacy metadata size/rate mismatch")
            fmt = audio.normalize_format(old.get("format") or ap.suffix.lstrip("."))
            if fmt not in ("opus", "wav", "flac"):
                raise ValueError("legacy format unsupported for independent pool")
            bitrate = _integer(old.get("bitrate") or audio.DEFAULT_BITRATE[fmt])
            pcm = self._read(ap, rate, astamp)
            parts, segments = old.get("reusable_parts"), old.get("segments")
            if not isinstance(parts, list) or not isinstance(segments, list) or not parts or len(parts) != len(segments):
                raise ValueError("legacy part/segment mapping unavailable or incomplete")
            if abs(int(old["duration_ms"]) - _ms(len(pcm), rate)) > 2:
                raise ValueError("legacy decoded duration disagrees with manifest")
            # Stage only touched key groups; don't retain every decoded PCM.
            proposed = {}
            output, asset_parts, new_parts, new_segments = [], [], [], []
            prev, cursor, replaced, changed = 0, 0, 0, 0

            def append_gap(gap):
                nonlocal cursor
                if len(gap):
                    output.append(gap.copy())
                    if np.any(gap != 0):
                        asset_parts.append(dict(start=cursor, count=len(gap), key="", reuse_key=""))
                    cursor += len(gap)

            for part, segment in zip(parts, segments):
                k = str(part.get("key") or "")
                if not KEY.fullmatch(k):
                    raise ValueError("missing complete legacy key")
                start, count = _integer(part["start"]), _integer(part["count"])
                if start < prev or count <= 0 or start+count > len(pcm):
                    raise ValueError("invalid legacy sample interval")
                # v2 segments correspond to each reusable part. Only accept
                # mapping verified by old start and duration within ms rounding.
                if (abs(int(segment["start_ms"]) - _ms(start, rate)) > 2
                        or abs(int(segment["duration_ms"]) - _ms(count, rate)) > 2):
                    raise ValueError("legacy segment timeline cannot be mapped one-to-one")
                if not isinstance(segment.get("index"), int):
                    raise ValueError("missing original sentence index")
                append_gap(pcm[prev:start])
                group = (k, rate)
                reps = proposed.setdefault(group, list(self.representatives.get(group, ())))
                original = pcm[start:start+count]
                slot, rep = self._representative(reps, ap, start, count, astamp, rate, original)
                if rep[0] == _digest(original):
                    piece = original.copy()
                else:
                    data = self._read(rep[1], rate, rep[4])
                    piece = data[rep[2]:rep[2]+rep[3]].copy()
                    if len(piece) != rep[3] or _digest(piece) != rep[0]:
                        raise ValueError("representative no longer matches legacy source")
                    replaced += 1
                n = len(piece)
                changed += int(n != count)
                outpart = dict(part, start=cursor, count=n, variant_slot=slot)
                # Existing semantic reuse keys encode a particular old variant;
                # never manufacture or preserve one for a different representative.
                if slot != int(part.get("variant_slot", 0)) or rep[0] != _digest(original):
                    outpart.pop("reuse_key", None)
                new_parts.append(outpart)
                asset_parts.append(dict(start=cursor, count=n, key=k,
                    reuse_key=outpart.get("reuse_key", ""), variant_slot=slot))
                new_segments.append(dict(segment, start_ms=_ms(cursor,rate), duration_ms=_ms(n,rate)))
                output.append(piece)
                cursor += n
                prev = start+count
            append_gap(pcm[prev:])
            if sig(ap) != astamp or sig(mp) != mstamp:
                raise ValueError("legacy source changed during planning")
            result = np.concatenate(output)
            if len(result) != cursor:
                raise ValueError("reassembly sample count mismatch")
            # Flush any prior abandoned/free pages to get real scratch DB growth.
            self.pool.gc(False)
            before = self.pool.stats()["db_physical_bytes"] if self.representatives else 0
            recipe = self.pool.prepare(result, rate, asset_parts, 1.0, fmt, bitrate)
            self.pool.publish(owner, generation, recipe)
            published = True
            self.pool.gc(False)
            after = self.pool.stats()["db_physical_bytes"]
            # Conservative incremental physical DB size incl WAL and new refs.
            # Do not use logical BLOB bytes to claim disk savings.
            growth = max(0, after-before)
            new = dict(old, storage_kind="pool_manifest_v1", pool=recipe,
                       reusable_parts=new_parts, segments=new_segments,
                       duration_ms=_ms(cursor,rate), sample_rate=rate)
            # Manifest bytes reflect logical independently encoded assets at
            # each occurrence (not unique storage); disk savings are separate.
            from contextlib import closing
            with closing(sqlite3.connect(self.pool.db_path.as_uri()+"?mode=ro", uri=True)) as db:
                new["bytes"] = sum(db.execute(
                    "SELECT p.bytes FROM assets a JOIN packs p ON p.id=a.pack WHERE a.id=?",
                    (r["asset_id"],)).fetchone()[0] for r in recipe["parts"])
            # Added recipe JSON also consumes disk; count expansion relative to source.
            json_bytes = len(json.dumps(new, ensure_ascii=False, indent=1).encode("utf8"))
            growth += max(0, json_bytes-mstamp[0])
            saving = astamp[0]-growth
            report.update(old_duration_ms=old["duration_ms"], new_duration_ms=new["duration_ms"],
                          original_bytes=astamp[0], scratch_growth_bytes=growth,
                          net_savings_bytes=saving, replaced_occurrences=replaced,
                          length_changed_occurrences=changed,
                          source_signatures=dict(manifest=mstamp,audio=astamp),
                          safety="lossy-reencode" if fmt=="opus" else "verified-lossless")
            if saving <= 0:
                self.pool.release(owner, generation)
                published = False
                self.pool.gc(False)
                return dict(report, reason="nonpositive measured net savings")
            # The scratch database retains accepted refs and reps for subsequent plans.
            self.representatives.update(proposed)
            return dict(report, accepted=True, new_manifest=new, recipe=recipe)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error) as exc:
            if published:
                self.pool.release(owner, generation)
            elif recipe is not None:
                self.pool.discard(recipe)
            if recipe is not None:
                self.pool.gc(False)
            return dict(report, reason=str(exc), safety="reject")

    def plan(self, candidates):
        """Stable file order, explicit source list; no scanning/writing book directories."""
        return [self.plan_block(m,a) for m,a in sorted(candidates, key=lambda pair: str(pair[0]))]

# ---------------------------------------------------------------------------
# Authorized online migration. The planner above is deliberately read-only
# and estimates savings; the apply path below preserves exact old occurrence
# offsets and quality, whether the resulting pool is larger or smaller.
# ---------------------------------------------------------------------------
import os
import stat
import threading
import time
import uuid
from contextlib import closing

_CHUNK_STEM = re.compile(r"^(\d{6,})-(\d{3,})$")
_AUDIO_EXTS = {"ogg","opus","wav","flac","mp3","m4a","aac"}
_JOBS = {}
_STATUS_CACHE = {}
_JOB_LOCK = threading.RLock()


def _sha(path):
    h=hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda:stream.read(1024*1024),b""):h.update(block)
    return h.hexdigest()


def _safe_path(path, *, root=None, file=False):
    """No symlink/reparse path, hardlinked audio, or escaping registered root."""
    path=Path(path).absolute()
    for p in [path,*path.parents]:
        if not p.exists() and not p.is_symlink():
            continue
        st=p.lstat()
        if p.is_symlink() or getattr(st,"st_file_attributes",0)&0x400:
            raise ValueError("语料路径含符号链接或重解析点，保留原件")
    result=path.resolve()
    if root is not None and not result.is_relative_to(root):
        raise ValueError("语料路径越过登记目录")
    if file and (not result.is_file() or result.stat().st_nlink!=1):
        raise ValueError("语料文件不存在或有硬链接，保留原件")
    return result


def _read_json(path):
    value=json.loads(Path(path).read_text("utf8"))
    if not isinstance(value,dict):raise ValueError("无效语料JSON")
    return value


def _durable_json(path,payload):
    path=Path(path)
    tmp=path.with_name(f".{path.name}.{uuid.uuid4().hex}.migration.tmp")
    try:
        with tmp.open("x",encoding="utf8") as stream:
            json.dump(payload,stream,ensure_ascii=False,indent=1)
            stream.flush();os.fsync(stream.fileno())
        os.replace(tmp,path)
        # POSIX directory entry durability; Windows does not expose dir fsync.
        if hasattr(os,"O_DIRECTORY"):
            fd=os.open(path.parent,os.O_DIRECTORY)
            try:os.fsync(fd)
            finally:os.close(fd)
    finally:
        if tmp.is_file():tmp.unlink()


def _validate_layout(manifest, *, pcm_count=None):
    rate=_integer(manifest["sample_rate"])
    if rate<=0:raise ValueError("无效采样率")
    parts,segments=manifest.get("reusable_parts"),manifest.get("segments")
    if not isinstance(parts,list) or not isinstance(segments,list) or not parts or len(parts)!=len(segments):
        raise ValueError("缺少完整采样点-片段一一对应关系")
    if manifest.get("segment_count") is not None and _integer(manifest["segment_count"])!=len(parts):
        raise ValueError("片段计数不一致")
    total_ms=_integer(manifest["duration_ms"])
    if total_ms<=0:raise ValueError("无效音频时长")
    last=0
    for i,(p,s) in enumerate(zip(parts,segments)):
        k=str(p.get("key") or "")
        if not KEY.fullmatch(k):raise ValueError("缺少已质检完整配置片段key")
        rk=str(p.get("reuse_key") or "")
        if rk and not KEY.fullmatch(rk):raise ValueError("语义片段key格式不合法")
        start,count=_integer(p["start"]),_integer(p["count"])
        if start<last or count<=0 or (pcm_count is not None and start+count>pcm_count):
            raise ValueError("非法整数采样点区间")
        if abs(_integer(s["start_ms"])-_ms(start,rate))>2:
            raise ValueError("片段起始时间与精确采样点不一致")
        next_start=_integer(parts[i+1]["start"]) if i+1<len(parts) else None
        duration=_integer(s["duration_ms"])
        # Some v2 intra-sentence part durations include their following gap.
        # Never infer a sample range from milliseconds; only validate it.
        if duration<_ms(count,rate)-2 or (next_start is not None and duration>_ms(next_start-start,rate)+2) or _integer(s["start_ms"])+duration>total_ms+2:
            raise ValueError("片段时长与精确采样点/下一个边界不一致")
        if not isinstance(s.get("index"),int) or isinstance(s.get("index"),bool):
            raise ValueError("缺少原句位置")
        if not str(s.get("text") or s.get("n_text") or "").strip():
            raise ValueError("缺少实际朗读文本，不能重新质检")
        last=start+count
    if pcm_count is not None and abs(total_ms-_ms(pcm_count,rate))>2:
        raise ValueError("解码实际时长与旧清单不一致")
    return rate,parts,segments


def _check_quality(pcm,rate,parts,segments,phase):
    from . import quality
    for i,(part,seg) in enumerate(zip(parts,segments)):
        start,n=int(part["start"]),int(part["count"])
        piece=pcm[start:start+n]
        report=quality.check_audio(piece,rate,str(seg.get("text") or seg["n_text"]))
        if len(piece)!=n or not np.isfinite(piece).all() or not report.ok:
            raise ValueError(f"{phase}第{i+1}片质检失败：" + ",".join(report.issues or ["invalid_pcm"]))


def prepare_legacy_recipe(pool,manifest,audio_path):
    """Stage independent encoded assets from an already ownership-validated file.

    No source changes, publication, refs release or cleanup. Returns recipe
    with original integer offsets + source proof; caller verifies publication.
    """
    path=Path(audio_path)
    rate,parts,segments=_validate_layout(manifest)
    before=path.stat()
    if _integer(manifest["bytes"])!=before.st_size:
        raise ValueError("旧音频大小和清单不一致")
    source_sha=_sha(path)
    fmt=audio.normalize_format(manifest.get("format") or path.suffix.lstrip("."))
    if fmt not in {"opus","wav","flac"}:
        raise ValueError("仅支持可验证的旧Opus/WAV/FLAC")
    bitrate=(int(manifest.get("bitrate") or audio.DEFAULT_BITRATE["opus"]) if fmt=="opus" else 0)
    if bitrate<0:raise ValueError("旧压缩码率无效")
    # Decode entire legacy stream at the exact manifest sample rate once; the
    # reliable integer start/count selects speech, never rounded milliseconds.
    if fmt in {"wav","flac"}:
        pcm,sr=audio.load_wav(path)
    else:
        with tempfile.TemporaryDirectory(dir=pool.root) as td:
            dst=audio.transcode_to_wav(path,Path(td)/"legacy.wav",rate)
            pcm,sr=audio.load_wav(dst)
    if sr!=rate or pcm.ndim!=1 or not np.isfinite(pcm).all():
        raise ValueError("旧音频解码采样率/PCM无效")
    _validate_layout(manifest,pcm_count=len(pcm))
    _check_quality(pcm,rate,parts,segments,"旧录音")
    recipe_parts=[]
    cursor=0
    for p in parts:
        start,n=int(p["start"]),int(p["count"])
        # Opus old pause regions may have nonzero decoder residue. Keep any
        # such gap as unkeyed independent audio, not fabricated zero silence.
        if start>cursor and np.any(pcm[cursor:start]!=0):
            recipe_parts.append(dict(start=cursor,count=start-cursor,key="",reuse_key=""))
        recipe_parts.append(dict(start=start,count=n,key=p["key"],reuse_key=p.get("reuse_key",""),
                                 variant_slot=int(p.get("variant_slot",0))))
        cursor=start+n
    if cursor<len(pcm) and np.any(pcm[cursor:]!=0):
        recipe_parts.append(dict(start=cursor,count=len(pcm)-cursor,key="",reuse_key=""))
    recipe=pool.prepare(pcm,rate,recipe_parts,1.0,fmt,bitrate)
    try:
        rebuilt=pool.read(recipe)
        if len(rebuilt)!=len(pcm) or not np.isfinite(rebuilt).all():
            raise ValueError("共享池重建长度或PCM无效")
        _check_quality(rebuilt,rate,parts,segments,"新独立片段")
        after=path.stat()
        if (after.st_size,after.st_mtime_ns,after.st_ino)!=(before.st_size,before.st_mtime_ns,before.st_ino) or _sha(path)!=source_sha:
            raise ValueError("旧音频迁移期间变化")
        return recipe,dict(source_sha256=source_sha,source_bytes=before.st_size,
                           source_name=path.name,source_format=fmt,source_mtime_ns=before.st_mtime_ns,
                           source_ino=before.st_ino,sample_count=len(pcm))
    except BaseException:
        pool.discard(recipe)
        raise


def _book_target(book_id,expected=None):
    from . import library as lib,identity
    book_id=lib.validate_id(book_id)
    directory=lib.locate(book_id)
    m=lib._read_book(book_id)
    if directory is None or not m:raise FileNotFoundError("未登记的语料书")
    root=_safe_path(directory)
    if not root.is_dir():raise ValueError("语料目录不存在")
    digest=identity.book_md5(m.get("chapters") or {})
    if expected and digest!=expected:
        raise ValueError("指定内容ID的正文MD5已变更")
    if m.get("md5") and m.get("md5")!=digest:
        raise ValueError("登记书正文身份不一致，拒绝迁移")
    if m.get("content_id") and m.get("content_id")!=book_id:
        # A historical physical alias is harmless only if it is exactly the
        # registered content owner; callers should select the content id.
        raise ValueError("请使用登记的实际内容ID迁移")
    return root,m,digest


def _validate_book_chunk(book_id,variant,chapter,chunk,manifest,summary,meta):
    from . import library as lib,identity
    cm=(meta.get("chapters") or {}).get(str(chapter))
    if not cm:raise ValueError("登记书中不存在该章")
    if any(int(manifest[k])!=v for k,v in (("chapter",chapter),("chunk",chunk))):
        raise ValueError("块位置与文件名不一致")
    if manifest.get("variant_id") and manifest["variant_id"]!=variant:
        raise ValueError("音色版本不一致")
    if not manifest.get("engine") or not manifest.get("voice_id"):
        raise ValueError("旧清单缺少实际模型或音色身份")
    first,n=_integer(manifest["first"]),_integer(manifest["count"])
    sentences=cm["sentences"]
    if first<0 or n<=0 or first+n>len(sentences):raise ValueError("块原句位置无效")
    if manifest.get("hash")!=lib._hash_sentences(sentences[first:first+n]):
        raise ValueError("块原句哈希与登记正文不一致")
    if manifest.get("md5") and manifest["md5"]!=identity.chapter_md5(sentences[first:first+n]):
        raise ValueError("块内容MD5不一致")
    if summary.get("hash")!=cm.get("hash"):
        raise ValueError("章汇总指纹不一致")
    row=(summary.get("chunks") or {}).get(str(chunk))
    if not isinstance(row,dict) or any(row.get(k)!=manifest.get(k) for k in ("first","count","hash","duration_ms")):
        raise ValueError("章汇总与块原句位置/时长不一致")
    parts=manifest.get("reusable_parts") or []
    segs=manifest.get("segments") or []
    if not parts or len(parts)!=len(segs):
        raise ValueError("缺少旧片段精确采样点")
    previous=None; seen={}
    for p,s in zip(parts,segs):
        i=_integer(s["index"])
        if not first<=i<first+n:raise ValueError("片段原句索引越界")
        raw=sentences[i]
        if "sentence_text" in s and s["sentence_text"]!=raw:
            raise ValueError("片段原句与登记正文不一致")
        for field in (s.get("md5"),p.get("sentence_md5")):
            if field and field!=identity.sentence_md5(raw):
                raise ValueError("片段原句MD5不一致")
        part_i=_integer(s.get("part_index",0));part_count=_integer(s.get("part_count",1))
        if part_count<=0 or not 0<=part_i<part_count or (previous is not None and i<previous):
            raise ValueError("片段顺序不一致")
        if i in seen and seen[i][0]!=part_count:
            raise ValueError("原句片段计数不一致")
        seen.setdefault(i,(part_count,[]))[1].append(part_i)
        previous=i
    if set(seen)!=set(range(first,first+n)) or any(order!=list(range(count)) for count,order in seen.values()):
        raise ValueError("块原句或片段不完整")
    return row


def _validate_published(pool,manifest,mp):
    from . import pool_corpus
    recipe=manifest["pool"]
    if manifest.get("pool_owner")!=pool_corpus.owner(mp) or not pool_corpus.valid(manifest):
        raise ValueError("新共享池引用校验失败")
    with closing(pool._checkpoint_connection()) as db:
        refs=[tuple(x) for x in db.execute("select position,asset from refs where owner=? and generation=? order by position",
              (manifest["pool_owner"],manifest["pool_generation"]))]
    if refs!=[(i,row["asset_id"]) for i,row in enumerate(recipe["parts"])]:
        raise ValueError("新共享池引用不完整")
    pcm=pool.read(recipe)
    if len(pcm)!=recipe["count"] or not np.isfinite(pcm).all() or abs(_ms(len(pcm),recipe["sample_rate"])-manifest["duration_ms"])>2:
        raise ValueError("新共享池实际播放长度不一致")
    _check_quality(pcm,recipe["sample_rate"],manifest["reusable_parts"],manifest["segments"],"持久新录音")


def _logical_bytes(pool,recipe):
    with closing(pool._checkpoint_connection()) as db:
        return sum(int(db.execute("select p.bytes from assets a join packs p on p.id=a.pack where a.id=?",
                                  (row["asset_id"],)).fetchone()[0]) for row in recipe["parts"])


def _summary_with_manifest(summary,chunk,manifest):
    result=copy.deepcopy(summary)
    row=result["chunks"][str(chunk)]
    row.update({k:manifest[k] for k in ("storage_kind","pool","pool_owner","pool_generation","logical_bytes","format","bytes")})
    result["bytes"]=sum(int(v.get("bytes",0)) for v in result["chunks"].values())
    result["duration_ms"]=sum(int(v.get("duration_ms",0)) for v in result["chunks"].values())
    return result


def _other_root_protection(book_root,path):
    from . import library as lib
    for alias in list((lib._load_index().get("books") or {})):
        other=lib.locate(alias)
        if other is None:continue
        other=other.resolve()
        if other!=book_root and path.is_relative_to(other):
            raise ValueError("旧音频还位于另一登记目录，保留原件")


def _prove_associated_partial(root,variant,chapter,chunk,manifest):
    """Only a .part with exact complete-manifest keys/positions is obsolete."""
    from . import partials
    path=root/"voices"/variant/"partial"/f"{chapter:06d}-{chunk:03d}.part"
    if not path.exists():return None,False
    try:
        path=_safe_path(path,root=root,file=True)
        _other_root_protection(root,path)
        header=partials.read_header(path)
        if (not header or header.get("v")!=partials.HEADER_VERSION
                or header.get("hash")!=manifest["hash"] or not header.get("config")):
            raise ValueError("旧断点与块配置不匹配")
        expected={}
        index=header.get("sentence_index") or {}
        for part,seg in zip(manifest["reusable_parts"],manifest["segments"]):
            local=int(seg["index"])-int(manifest["first"]);i=int(seg.get("part_index",0))
            hrow=index.get(str(local)) or {}
            if (hrow.get("parts") or {}).get(str(i))!=part["key"]:
                raise ValueError("旧断点片段配置key不匹配")
            expected[(local,i)]=int(part["count"])
        handle,records=partials.open_legacy_readonly(path,manifest["hash"],header["config"])
        if handle is None:raise ValueError("旧断点无法只读验证")
        with handle:
            if not records or any(ident not in expected or n!=expected[ident]
                                   for ident,(_,n) in records.items()):
                raise ValueError("旧断点片段采样点与已完成块不一致")
        st=path.stat()
        if max(offset+n*2 for offset,n in records.values())!=st.st_size:
            raise ValueError("旧断点包含截断或未验证尾部")
        return dict(relative=str(path.relative_to(root)),sha256=_sha(path),bytes=st.st_size,
                    mtime_ns=st.st_mtime_ns,ino=st.st_ino),False
    except (OSError,ValueError,TypeError,KeyError,RuntimeError):
        return None,True


def _remove_proven_partial(root,proof):
    from . import partials
    if not proof:return 0
    path=_safe_path(root/proof["relative"],root=root)
    if not path.exists():return 0
    path=_safe_path(path,root=root,file=True)
    _other_root_protection(root,path)
    st=path.stat()
    if (st.st_size,st.st_mtime_ns,st.st_ino)!=(proof["bytes"],proof["mtime_ns"],proof["ino"]) or _sha(path)!=proof["sha256"]:
        raise ValueError("旧关联断点已改变，保留原音频和断点")
    path.unlink()
    partials.refresh_index(path.parent)
    return st.st_size


def _apply_candidate(book_id,digest,candidate,remove_originals=True):
    from . import pool_corpus,library as lib
    root,meta,actual=_book_target(book_id,digest)
    mp=_safe_path(candidate["manifest"],root=root,file=True)
    ap=_safe_path(candidate["audio"],root=root,file=True)
    sp=_safe_path(candidate["summary"],root=root,file=True)
    _other_root_protection(root,ap)
    variant,chapter,chunk=(candidate[k] for k in ("variant","chapter","chunk"))
    manifest,summary=_read_json(mp),_read_json(sp)
    _validate_book_chunk(book_id,variant,chapter,chunk,manifest,summary,meta)
    pool=pool_corpus.get_pool(create=True)
    before_stats=pool.stats()
    created=False;published=False;recipe=None;generation=None;swap_locked=False
    owner=pool_corpus.owner(mp)
    msha,ssha=_sha(mp),_sha(sp)
    try:
        if pool_corpus.is_virtual(manifest):
            proof=manifest.get("legacy_migration") or {}
            if proof.get("source_name")!=ap.name or not proof.get("source_sha256"):
                raise ValueError("已有虚拟清单，但旧实体归属无法验证")
            new=manifest
        else:
            recipe,proof=prepare_legacy_recipe(pool,manifest,ap)
            partial_proof,partial_retained=_prove_associated_partial(root,variant,chapter,chunk,manifest)
            if partial_proof:proof["associated_partial"]=partial_proof
            if partial_retained:proof["associated_partial_retained"]=True
            if _sha(mp)!=msha or _sha(sp)!=ssha:
                raise ValueError("迁移过程中旧清单已变化，保留原件")
            # Stable deterministic generation for retries after a crash before
            # manifest publication; the original BLOB/recipe pins are durable.
            frozen=dict(recipe);frozen.pop("stage",None)
            generation=hashlib.sha256(json.dumps([msha,proof["source_sha256"],frozen],
                     ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()
            pool.publish(owner,generation,recipe,max_key_assets=4)
            published=True
            ready=dict(recipe);ready.pop("stage",None)
            mapped={(r["start"],r["count"]):r for r in ready["parts"]}
            new_parts=[]
            for p in manifest["reusable_parts"]:
                r=mapped[(p["start"],p["count"])]
                out=dict(p,asset_id=r["asset_id"],key=r.get("key",""),reuse_key=r.get("reuse_key",""))
                if r.get("reuse_excluded"):
                    out.update(legacy_key=p.get("key",""),legacy_reuse_key=p.get("reuse_key",""),
                               reuse_excluded=r["reuse_excluded"])
                new_parts.append(out)
            logical=_logical_bytes(pool,ready)
            proof.update(manifest_sha256=msha,policy="independent-segment-v1")
            new=dict(manifest,storage_kind=pool_corpus.KIND,pool=ready,pool_owner=owner,
                     pool_generation=generation,logical_bytes=logical,bytes=logical,
                     reusable_parts=new_parts,legacy_migration=proof)
            _validate_published(pool,new,mp)
            # Export can read old manifest and path synchronously; wait until
            # it finishes before publishing both files. Audio responses lease
            # their resolved path separately, through ASGI completion.
            lib._POOL_AUDIO_READ_LOCK.acquire();swap_locked=True
            if (_sha(ap)!=proof["source_sha256"] or _sha(mp)!=msha or _sha(sp)!=ssha):
                raise ValueError("迁移提交前旧音频/清单变更")
            _durable_json(mp,new)
            created=True
        # Either a new publication or interrupted prior publication with its
        # exact source proof. Never delete any source before both checkpoints
        # are atomically written and independently reread/validated.
        if not swap_locked:
            lib._POOL_AUDIO_READ_LOCK.acquire();swap_locked=True
        _validate_published(pool,_read_json(mp),mp)
        if (_sha(ap)!=proof["source_sha256"] or ap.stat().st_size!=proof["source_bytes"]):
            raise ValueError("原音频已改变，保留原件")
        current_summary=_read_json(sp)
        _validate_book_chunk(book_id,variant,chapter,chunk,new,current_summary,meta)
        if _sha(sp)!=ssha:
            raise ValueError("章汇总在迁移过程中已变化，保留原件")
        expected_summary=_summary_with_manifest(current_summary,chunk,new)
        if current_summary!=expected_summary:_durable_json(sp,expected_summary)
        old_rewritten=_read_json(mp)
        reread_summary=_read_json(sp)
        if old_rewritten!=new or reread_summary!=expected_summary:
            raise RuntimeError("清单发布后读回不一致")
        _validate_published(pool,old_rewritten,mp)
        reread_row=_validate_book_chunk(book_id,variant,chapter,chunk,old_rewritten,reread_summary,meta)
        if reread_row.get("pool_generation")!=new["pool_generation"] or reread_row.get("pool_owner")!=owner:
            raise ValueError("章与块清单引用不一致")
        removed=0;associated_removed=0
        reader_retained=int(remove_originals and lib.has_audio_lease(ap))
        if remove_originals and not reader_retained:
            _safe_path(ap,root=root,file=True)
            _other_root_protection(root,ap)
            st=ap.stat()
            if (st.st_size!=proof["source_bytes"] or st.st_mtime_ns!=proof["source_mtime_ns"]
                    or st.st_ino!=proof["source_ino"] or _sha(ap)!=proof["source_sha256"]):
                raise ValueError("最后校验原音频不一致，保留原件")
            # A complete matching old .part is obsolete once the final
            # manifest+summary is verified. Delete it only with its independent
            # key/position/size/SHA proof, refresh its derived index; if any
            # operation fails, retain the old audio for retry.
            associated_removed=_remove_proven_partial(root,proof.get("associated_partial"))
            # Only the exact verified, single-link old audio path is unlinked.
            # JSON is replaced, not removed; ambiguous alternates and unrelated
            # old partials remain, regardless of their filenames.
            ap.unlink()
            removed=st.st_size
        try:after=pool.stats()
        except (OSError,ValueError,sqlite3.Error):after=before_stats
        return dict(converted=int(created),verified=1,removed_files=int(removed>0)+int(associated_removed>0),
                    active_reader_retained=reader_retained,
                    associated_removed_files=int(associated_removed>0),
                    associated_removed_bytes=associated_removed,
                    associated_retained=int(bool(proof.get("associated_partial_retained"))),
                    removed_bytes=removed+associated_removed,original_bytes=proof["source_bytes"],
                    logical_bytes=new["logical_bytes"],
                    inserted_blob_bytes=after["unique_blob_bytes"]-before_stats["unique_blob_bytes"],
                    db_physical_change=after["db_physical_bytes"]-before_stats["db_physical_bytes"],
                    excluded_reuse=sum(bool(p.get("reuse_excluded")) for p in new["reusable_parts"]))
    except BaseException:
        # If replacement became visible, the new refs are live. Never
        # release them on a later failure; source remains for explicit retry.
        if recipe is not None:
            if not published:pool.discard(recipe)
            elif not created:
                # os.replace can succeed before a later fsync/error. Verify
                # the actual live manifest before removing provisional refs.
                try:
                    current=_read_json(mp)
                    live=(current.get("pool_owner")==owner and current.get("pool_generation")==generation)
                except (OSError,ValueError):
                    live=True
                if not live:pool.release(owner,generation)
        raise
    finally:
        if swap_locked:lib._POOL_AUDIO_READ_LOCK.release()


def _scan(book_id,digest=None):
    from . import library as lib,pool_corpus
    root,meta,digest=_book_target(book_id,digest)
    candidates=[];blockers=[];legacy_bytes=0;legacy_chunks=0;blocked_count=0
    voice_root=root/"voices"
    dirs=[]
    if voice_root.is_dir():
        for v in voice_root.iterdir():
            if (v/"chapters").is_dir():dirs.append((v.name,v/"chapters"))
    if (root/"chapters").is_dir():dirs.append(("",root/"chapters"))
    for variant,folder in sorted(dirs,key=lambda x:x[0]):
        try:folder=_safe_path(folder,root=root)
        except (OSError,ValueError):
            # Do not follow links into unrelated directories.
            continue
        stems={}
        for f in folder.iterdir():
            if f.suffix.lower().lstrip(".") in _AUDIO_EXTS and _CHUNK_STEM.fullmatch(f.stem) and f.is_file():
                stems.setdefault(f.stem,[]).append(f)
        for stem,files in sorted(stems.items()):
            chapter,chunk=map(int,_CHUNK_STEM.fullmatch(stem).groups())
            legacy_chunks+=1
            legacy_bytes+=sum(f.stat().st_size for f in files)
            mp=folder/(stem+".json")
            sp=folder/f"{chapter:06d}.json"
            reason=None
            try:
                if not variant:raise ValueError("旧目录层级需先安全登记音色版本")
                mp=_safe_path(mp,root=root,file=True);sp=_safe_path(sp,root=root,file=True)
                m,summary=_read_json(mp),_read_json(sp)
                _validate_book_chunk(book_id,variant,chapter,chunk,m,summary,meta)
                if pool_corpus.is_virtual(m):
                    proof=m.get("legacy_migration") or {}
                    name=proof.get("source_name")
                    match=[f for f in files if f.name==name and f.stat().st_size==proof.get("source_bytes")]
                    if len(match)!=1 or not proof.get("source_sha256"):
                        raise ValueError("新清单旁存在无法确认归属的旧实体音频")
                    ap=match[0]
                else:
                    _validate_layout(m)
                    fmt=audio.normalize_format(m.get("format") or m.get("ext") or "")
                    if fmt not in {"opus","wav","flac"}:raise ValueError("不支持旧音频格式")
                    ext=str(m.get("ext") or audio.FORMAT_EXT[fmt]).lower().lstrip(".")
                    match=[f for f in files if f.suffix.lower()=="."+ext and f.stat().st_size==_integer(m["bytes"])]
                    if len(match)!=1:raise ValueError("旧清单与音频格式或大小不一致")
                    ap=match[0]
                ap=_safe_path(ap,root=root,file=True)
                candidates.append(dict(variant=variant,chapter=chapter,chunk=chunk,manifest=mp,
                                       audio=ap,summary=sp))
                if len(files)>1:reason="另有无法确认归属的同名格式，不自动删除"
            except (OSError,ValueError,KeyError,TypeError,RuntimeError) as exc:reason=str(exc)
            if reason:
                blocked_count+=1
                if len(blockers)<100:blockers.append(dict(variant=variant,chapter=chapter,chunk=chunk,reason=reason))
    return dict(book_id=book_id,book_md5=digest,work_id=lib._work_id(meta),
                storage_key=hashlib.sha256(os.path.normcase(str(root)).encode()).hexdigest(),
                legacy_chunks=legacy_chunks,legacy_bytes=legacy_bytes,eligible_chunks=len(candidates),
                blocked_chunks=blocked_count,has_legacy=bool(legacy_chunks),
                blockers=blockers),candidates


def _job_file(book_id):
    root,_,_=_book_target(book_id)
    return _safe_path(root/"pool-migration-job.json",root=root)


def _public_job(book_id):
    job=_JOBS.get(book_id)
    if job is not None:return copy.deepcopy(job)
    try:
        job=_read_json(_job_file(book_id))
        if job.get("status")=="running":job=dict(job,status="interrupted",message="重启后可继续未迁移旧块")
        return job
    except (OSError,ValueError,KeyError):return None


def migration_status(book_id,book_md5=None,*,fresh=False):
    from . import library as lib,pool_corpus
    tick=time.monotonic()
    with _JOB_LOCK:
        cached=_STATUS_CACHE.get((book_id,book_md5))
    if not fresh and cached and tick-cached[0]<5:
        data=copy.deepcopy(cached[1])
    else:
        data,_=_scan(book_id,book_md5)
        with _JOB_LOCK:
            _STATUS_CACHE[(book_id,book_md5)]=(tick,copy.deepcopy(data))
    with _JOB_LOCK:
        job=_public_job(book_id)
    busy=lib.generation_busy()
    data.update(active_blocked=busy,can_start=bool(data["eligible_chunks"] and not busy and pool_corpus.enabled()),
                job=job)
    return data


def list_migration_status():
    from . import library as lib
    rows=[];seen=set()
    # Unlike library.list_books, do not trigger legacy voice migration for a
    # read-only dashboard. Exact registered aliases share one physical key.
    book_ids=list((lib._load_index().get("books") or {}))
    canonical=[bid for bid in book_ids if lib._canonical_book_id(bid)==bid]
    for bid in canonical:
        try:
            row=migration_status(bid)
            if row["storage_key"] in seen:continue
            seen.add(row["storage_key"])
            if row["has_legacy"] or row.get("job"):rows.append(row)
        except (OSError,ValueError,RuntimeError):continue
    return {"books":rows,"active_blocked":lib.generation_busy()}


def _persist_job(job):
    with _JOB_LOCK:
        if _JOBS.get(job["book_id"]) is not job:return
        snapshot=copy.deepcopy(job)
        try:_durable_json(_job_file(job["book_id"]),snapshot)
        except (OSError,ValueError):pass


def _run_migration(job,candidates):
    from . import library as lib
    try:
        for candidate in candidates:
            with _JOB_LOCK:
                if job.get("stop_requested"):break
            try:
                result=_apply_candidate(job["book_id"],job["book_md5"],candidate)
                with _JOB_LOCK:
                    for k,v in result.items():job[k]=int(job.get(k,0))+int(v)
                    for flag,reason in (
                        ("active_reader_retained","正在播放旧音频，保留原件，可稍后继续清理"),
                        ("associated_retained","关联旧断点身份不完整，保留未验证数据"),
                    ):
                        if result.get(flag):
                            job["error_count"]+=1
                            if len(job["errors"])<100:
                                job["errors"].append({**{k:candidate[k] for k in ("variant","chapter","chunk")},
                                                      "reason":reason})
            except Exception as exc:
                # Only isolated per-chunk errors; remaining sources retain
                # their own data. No cross-book deletion or global GC.
                with _JOB_LOCK:
                    job["error_count"]+=1
                    if len(job["errors"])<100:
                        job["errors"].append({**{k:candidate[k] for k in ("variant","chapter","chunk")},
                                              "reason":str(exc)})
            with _JOB_LOCK:
                job["processed"]+=1
                _STATUS_CACHE.clear()
            _persist_job(job)
        with _JOB_LOCK:
            terminal="stopped" if job.get("stop_requested") else (
                "completed_with_errors" if job["error_count"] or job.get("blocked_chunks") or job.get("active_reader_retained") or job.get("associated_retained") else "done")
    except BaseException:
        terminal="completed_with_errors"
        with _JOB_LOCK:job["error_count"]+=1
    finally:
        # Whole-job measurements include bytes staged by failed chunks and
        # SQLite/WAL page allocation changes; don't claim negative/positive
        # savings solely from the successful per-chunk logical byte totals.
        try:
            from . import pool_corpus
            pool=pool_corpus.get_pool()
            final=pool.stats() if pool else {}
            with _JOB_LOCK:
                job["pool_after_unique_blob_bytes"]=int(final.get("unique_blob_bytes",0))
                job["pool_after_db_physical_bytes"]=int(final.get("db_physical_bytes",0))
                job["actual_pool_blob_delta"]=job["pool_after_unique_blob_bytes"]-job["pool_before_unique_blob_bytes"]
                job["actual_db_physical_delta"]=job["pool_after_db_physical_bytes"]-job["pool_before_db_physical_bytes"]
        except (OSError,ValueError,sqlite3.Error):
            with _JOB_LOCK:
                job["actual_pool_blob_delta"]=None;job["actual_db_physical_delta"]=None
        with _JOB_LOCK:
            lib.end_pool_migration()
            job["status"]=terminal
            job["finished_at"]=time.time()
            _STATUS_CACHE.clear()
        _persist_job(job)


def start_migration(book_id,book_md5,remove_originals=False):
    from . import library as lib,pool_corpus
    if remove_originals is not True:
        raise ValueError("需确认转换成功后删除已验证旧音频")
    if not pool_corpus.enabled():raise ValueError("共享语料池已关闭")
    if not lib.begin_pool_migration():
        raise RuntimeError("已有合成或迁移任务正在运行")
    launched=False
    try:
        data,candidates=_scan(book_id,book_md5)
        if not candidates:
            raise ValueError("没有可安全迁移的旧语料，请先查看阻塞原因")
        pool=pool_corpus.get_pool()
        before=pool.stats() if pool else {}
        job=dict(id="pool-migration-"+uuid.uuid4().hex,book_id=book_id,book_md5=book_md5,
                 pool_before_unique_blob_bytes=int(before.get("unique_blob_bytes",0)),
                 pool_before_db_physical_bytes=int(before.get("db_physical_bytes",0)),
                 selected_legacy_bytes=data["legacy_bytes"],
                 status="running",total=len(candidates),processed=0,converted=0,verified=0,
                 removed_files=0,removed_bytes=0,inserted_blob_bytes=0,db_physical_change=0,
                 blocked_chunks=data["blocked_chunks"],error_count=0,errors=[],
                 stop_requested=False,started_at=time.time())
        with _JOB_LOCK:
            _JOBS[book_id]=job
            _STATUS_CACHE.clear()
        _persist_job(job)
        thread=threading.Thread(target=_run_migration,args=(job,candidates),daemon=True,
                                name="legacy-pool-migration")
        thread.start();launched=True
        data.update(active_blocked=True,can_start=False,job=copy.deepcopy(job))
        return data
    finally:
        if not launched:lib.end_pool_migration()


def stop_migration(book_id,book_md5):
    _book_target(book_id,book_md5)
    with _JOB_LOCK:
        job=_JOBS.get(book_id)
        if job and job.get("status")=="running":job["stop_requested"]=True
    return migration_status(book_id,book_md5)
