"""Bounded, exact compressed asset transport for trusted LAN corpus downloads."""
from contextlib import closing
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import zipfile

MAX_CHUNKS=16
MAX_BUNDLE=32*1024*1024
MAX_META=4*1024*1024
FORMAT="reader-pool-transfer-v1"
HASH=re.compile(r"[0-9a-f]{64}")

class TransferError(ValueError):pass

def digest(data):return hashlib.sha256(data).hexdigest()
def dumps(data):return json.dumps(data,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode("utf-8")
def owner_for(path):return digest(os.path.normcase(str(Path(path).resolve())).encode("utf8"))
def _sha(value):
    if not isinstance(value,str) or not HASH.fullmatch(value):raise TransferError("无效语料 SHA256")
    return value

def _int(value,lower=0,upper=1000000000):
    if type(value) is not int or not lower<=value<=upper:raise TransferError("无效语料几何")
    return value

def _ordered(recipe):
    # Playback only needs original immutable compressed assets, their exact
    # sample locations, format and gain. No remote global cache keys are imported.
    if recipe.get("version")!=1 or recipe.get("format") not in {"opus","wav","flac"}:raise TransferError("不支持语料配方")
    rate=_int(recipe.get("sample_rate"),1,192000)
    n=_int(recipe.get("count"),1,rate*1800)
    gain=float(recipe.get("gain",0))
    if not math.isfinite(gain) or not 0<=gain<=100:raise TransferError("无效语料增益")
    parts=[];end=0
    for p in recipe.get("parts") or []:
        first=_int(p.get("start"),end,n);size=_int(p.get("count"),1,n)
        if first+size>n:raise TransferError("语料越界")
        end=first+size
        parts.append(dict(asset_id=_sha(p.get("asset_id")),start=first,count=size))
    if not parts or len(parts)>4096:raise TransferError("无效语料片段数量")
    return dict(version=1,sample_rate=rate,count=n,gain=gain,format=recipe["format"],
                bitrate=_int(recipe.get("bitrate",0),0,2000000),parts=parts)

_ASSET_FIELDS=("id","pack","start","count","raw_hash","decoded_hash","partial_hash")
_PACK_FIELDS=("id","rate","count","format","bitrate","bytes")

def _asset_dict(row):
    a={k:row[k] for k in _ASSET_FIELDS}
    for k in ("id","pack","raw_hash","decoded_hash","partial_hash"):_sha(a[k])
    _int(a["start"]);_int(a["count"],1)
    return a

def _pack_dict(row):
    p={k:row[k] for k in _PACK_FIELDS}
    _sha(p["id"]);rate=_int(p["rate"],1,192000);_int(p["count"],1,rate*600)
    if p["format"] not in {"opus","wav","flac"}:raise TransferError("不支持压缩格式")
    _int(p["bitrate"],0,2000000);_int(p["bytes"],1,MAX_BUNDLE)
    return p

def _check_full(a,p,part,recipe):
    # Only independent complete packs: do not send unrelated/padded source
    # material from a legacy shared multi-sentence compressed container.
    if (a["pack"]!=p["id"] or a["start"]!=0 or a["count"]!=p["count"] or
        part["count"]!=a["count"] or p["rate"]!=recipe["sample_rate"] or p["format"]!=recipe["format"]):
        raise TransferError("旧式/非完整独立语料需兼容下载")

def export(lib,book_id,chapter,voice,indices,chapter_md5):
    from . import pool_corpus
    ids=list(dict.fromkeys(indices))
    if not ids or len(ids)>MAX_CHUNKS or any(type(i) is not int or i<0 for i in ids):
        raise TransferError("每次限选 1–16 个分块")
    # Preserve the established file/migration protection; SQLite read
    # snapshot pins the actual BLOBs while the package is composed.
    with lib._POOL_AUDIO_READ_LOCK:
        book_id=lib.validate_id(book_id)
        meta=lib._read_book(book_id)
        if not meta:raise FileNotFoundError("书籍不存在")
        cm=(meta.get("chapters") or {}).get(str(chapter))
        if not cm or cm.get("md5")!=chapter_md5 or not voice:
            raise TransferError("书籍章节内容或分句已变化，请重新加载")
        detail=lib.chapter_detail(book_id,chapter,voice)
        if detail.get("variant_id")!=voice:raise TransferError("音色版本已变化")
        available={c["index"]:c for c in detail["chunks"] if c.get("ready") and c.get("storage_kind")==pool_corpus.KIND}
        path=pool_corpus.root()/"pool.sqlite3"
        if not path.is_file():raise FileNotFoundError("共享语料池不存在")
        envelope=dict(protocol=FORMAT,book_id=book_id,book_md5=meta.get("md5"),chapter=chapter,
                      chapter_md5=chapter_md5,variant=voice,chunks=[],assets={},packs={})
        blobs={};bytes_total=0
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=20)) as db:
            db.row_factory=sqlite3.Row;db.execute("BEGIN")
            for i in ids:
                info=available.get(i)
                if info is None:continue
                mp=lib.chunk_manifest_path(book_id,voice,chapter,i)
                manifest=pool_corpus.read_manifest(mp)
                lines=cm.get("sentences") or []
                if (not pool_corpus.is_virtual(manifest) or not lines or
                    manifest.get("hash")!=lib._hash_sentences(lines[info["first"]:info["first"]+info["count"]])
                    or manifest.get("first")!=info["first"] or manifest.get("count")!=info["count"]
                    or manifest.get("pool_owner")!=owner_for(mp)):continue
                try:
                    recipe=_ordered(manifest["pool"])
                    actual=list(db.execute("SELECT position,asset FROM refs WHERE owner=? AND generation=? ORDER BY position",
                                           (manifest["pool_owner"],manifest["pool_generation"])))
                    if [tuple(r) for r in actual]!=[(n,p["asset_id"]) for n,p in enumerate(recipe["parts"])]:continue
                    aa={};pp={};bb={}
                    for part in recipe["parts"]:
                        aid=part["asset_id"]
                        a=envelope["assets"].get(aid) or aa.get(aid)
                        if a is None:
                            r=db.execute("SELECT * FROM assets WHERE id=?",(aid,)).fetchone()
                            if r is None:raise TransferError("语料不存在")
                            a=_asset_dict(r);aa[aid]=a
                        pk=a["pack"];p=envelope["packs"].get(pk) or pp.get(pk)
                        if p is None:
                            r=db.execute("SELECT * FROM packs WHERE id=?",(pk,)).fetchone()
                            if r is None:raise TransferError("压缩语料不存在")
                            p=_pack_dict(r)
                            b=r["blob"]
                            if len(b)!=p["bytes"] or digest(b)!=pk:raise TransferError("压缩语料校验失败")
                            pp[pk]=p;bb[pk]=b
                        _check_full(a,p,part,recipe)
                    extra=sum(map(len,bb.values()))
                    if bytes_total+extra>MAX_BUNDLE-MAX_META:break
                    # Existing per-chunk timeline is preserved, while internal
                    # source ownership and lookup keys are not copied.
                    public={k:v for k,v in manifest.items() if k not in
                         ("pool","pool_owner","pool_generation","pending_checkpoint","reusable_parts")}
                    public["pool"]=recipe
                    public["remote_generation"]=manifest["pool_generation"]
                    envelope["chunks"].append(public)
                    envelope["assets"].update(aa);envelope["packs"].update(pp);blobs.update(bb);bytes_total+=extra
                except (TransferError,KeyError,TypeError,OverflowError):
                    continue # only this unsupported/corrupt block falls back.
    raw=dumps(envelope)
    if len(raw)>MAX_META:raise TransferError("语料目录过大")
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,"w",compression=zipfile.ZIP_STORED) as z:
        z.writestr("manifest.json",raw)
        for pk,b in blobs.items():z.writestr("packs/"+pk+".bin",b)
    value=buf.getvalue()
    if len(value)>MAX_BUNDLE:raise TransferError("语料包过大，请使用更少分块")
    return value

def _load_bundle(data,book_id,remote_chapter,md5,voice,expected):
    if not isinstance(data,bytes) or not 0<len(data)<=MAX_BUNDLE:raise TransferError("语料包大小异常")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            infos=z.infolist()
            if (not infos or len(infos)>65537 or len({i.filename for i in infos})!=len(infos)
                    or any(i.compress_type!=zipfile.ZIP_STORED for i in infos)
                    or sum(i.file_size for i in infos)>MAX_BUNDLE):
                raise TransferError("不支持的语料包结构")
            if z.getinfo("manifest.json").file_size>MAX_META:raise TransferError("语料包索引过大")
            doc=json.loads(z.read("manifest.json"))
            if (doc.get("protocol"),doc.get("book_id"),doc.get("chapter"),doc.get("chapter_md5"),doc.get("variant")) != (FORMAT,book_id,remote_chapter,md5,voice):
                raise TransferError("语料包的内容、切分或音色版本不符")
            chunks=doc["chunks"];assets=doc["assets"];packs=doc["packs"]
            if not isinstance(chunks,list) or len(chunks)>MAX_CHUNKS:raise TransferError("语料包分块数量错误")
            blobs={};used_assets=set();used_packs=set();seen=set()
            for m in chunks:
                i=m["chunk"];_int(i)
                if i in seen or i not in expected:raise TransferError("语料包分块与所选不一致")
                seen.add(i);want=expected[i]
                if (m.get("chapter"),m.get("variant_id"),m.get("first"),m.get("count"))!=(remote_chapter,voice,want["first"],want["count"]):
                    raise TransferError("分句或章块范围已变化")
                if m.get("storage_kind")!="pool_manifest_v1" or not isinstance(m.get("segments"),list):
                    raise TransferError("语料时间轴丢失")
                rec=m["pool"]=_ordered(m["pool"])
                if m.get("sample_rate")!=rec["sample_rate"]:raise TransferError("时间轴采样率不一致")
                duration=round(rec["count"]*1000/rec["sample_rate"])
                if abs(duration-_int(m.get("duration_ms"),1))>1:raise TransferError("音频长度与配方不符")
                for seg in m["segments"]:
                    if not want["first"]<=_int(seg["index"])<want["first"]+want["count"]:
                        raise TransferError("错误句子位置")
                    if _int(seg["start_ms"])+_int(seg["duration_ms"],0)>duration+2:raise TransferError("错误句子时间轴")
                for part in rec["parts"]:
                    aid=part["asset_id"];a=_asset_dict(assets[aid]);pk=a["pack"]
                    if a["id"]!=aid:raise TransferError("语料 ID 不符")
                    p=_pack_dict(packs[pk])
                    if p["id"]!=pk:raise TransferError("压缩包 ID 不符")
                    _check_full(a,p,part,rec)
                    used_assets.add(aid);used_packs.add(pk)
            if set(assets)!=used_assets or set(packs)!=used_packs or {i.filename for i in infos}!={"manifest.json",*("packs/"+p+".bin" for p in used_packs)}:
                raise TransferError("语料包含无关数据")
            for pk,p in packs.items():
                b=z.read("packs/"+pk+".bin")
                if len(b)!=p["bytes"] or digest(b)!=pk:raise TransferError("压缩语料 SHA256 校验失败")
                blobs[pk]=b
            return chunks,assets,packs,blobs
    except (zipfile.BadZipFile,KeyError,TypeError,OverflowError,AttributeError,UnicodeError,json.JSONDecodeError) as exc:
        raise TransferError("语料包损坏") from exc

def receive(pool,data,book_id,remote_chapter,md5,voice,expected,local_chapter,folder,write):
    """Persist exact compressed bytes and local refs first, then manifests.
    Input ZIP is never extracted to disk. Don't import remote global reuse keys.
    """
    chunks,assets,packs,blobs=_load_bundle(data,book_id,remote_chapter,md5,voice,expected)
    if not chunks:return {}
    folder=Path(folder).resolve();receipts={};remap={};manifests=[]
    with pool._tx() as db:
        # Exact pack SHA/BLOB is the portable integrity authority. The source
        # decoded hash is retained; local playback may differ by codec rounding.
        db.execute("""CREATE TABLE IF NOT EXISTS imported_asset_proof(
             asset TEXT PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE,
             pack TEXT NOT NULL,source_decoded_hash TEXT NOT NULL)""")
        for pk,p in packs.items():
            want=(pk,blobs[pk],p["rate"],p["count"],p["format"],p["bitrate"],p["bytes"])
            row=db.execute("SELECT id,blob,rate,count,format,bitrate,bytes FROM packs WHERE id=?",(pk,)).fetchone()
            if row is None:db.execute("INSERT INTO packs VALUES(?,?,?,?,?,?,?)",want)
            elif tuple(row)!=want:raise TransferError("本地同 ID 压缩语料不一致")
        for aid,a in assets.items():
            payload=tuple(a[k] for k in _ASSET_FIELDS)
            row=db.execute("SELECT id,pack,start,count,raw_hash,decoded_hash,partial_hash FROM assets WHERE id=?",(aid,)).fetchone()
            if row is not None and tuple(row)!=payload:
                # Same raw waveform can be encoded differently across machines.
                # Preserve local asset & refs, use deterministic different id.
                local=digest(dumps(["imported",payload]))
                payload=(local,*payload[1:])
                row=db.execute("SELECT id,pack,start,count,raw_hash,decoded_hash,partial_hash FROM assets WHERE id=?",(local,)).fetchone()
                if row is not None and tuple(row)!=payload:raise TransferError("本地语料冲突")
            local=payload[0];remap[aid]=local
            if row is None:
                db.execute("INSERT INTO assets VALUES(?,?,?,?,?,?,?)",payload)
                db.execute("INSERT INTO imported_asset_proof VALUES(?,?,?)",(local,a["pack"],a["decoded_hash"]))
        for m in chunks:
            i=m["chunk"];stem=f"c{local_chapter:04d}-{i:03d}"
            path=folder/(stem+".json")
            recipe=m["pool"]
            for part in recipe["parts"]:part["asset_id"]=remap[part["asset_id"]]
            owner=owner_for(path)
            gen=digest(dumps([book_id,remote_chapter,voice,i,m.pop("remote_generation",None),recipe]))
            prior=[tuple(r) for r in db.execute("SELECT position,asset FROM refs WHERE owner=? AND generation=? ORDER BY position",(owner,gen))]
            wanted=[(n,p["asset_id"]) for n,p in enumerate(recipe["parts"])]
            if prior and prior!=wanted:raise TransferError("本地语料索引冲突")
            db.executemany("INSERT OR IGNORE INTO refs VALUES(?,?,?,?)",
                           [(owner,gen,n,a) for n,a in wanted])
            m.update(chapter=local_chapter,remote_chapter=remote_chapter,pool_owner=owner,pool_generation=gen,portable_pool_transfer=1,
                     source_book_id=book_id,source_chapter_md5=md5,source_variant_id=voice)
            fmt=recipe["format"];ext=".opus" if fmt=="opus" else "."+fmt
            m.update(format=fmt,ext=ext[1:],bytes=int(m.get("logical_bytes") or m.get("bytes") or 0))
            # Existing reader list and playback resolve nonexistent physical
            # filename via its virtual manifest, as in the local corpus path.
            manifests.append((path,m))
            segs=m.get("segments") or []
            receipts[i]=dict(index=i,first=m["first"],count=m["count"],duration_ms=m["duration_ms"],bytes=m["bytes"],
                             file=stem+ext,manifest=stem+".json",sample=str(segs[0].get("text",""))[:200] if segs else "")
    for path,m in manifests:
        old=None
        if path.is_file():
            try:old=json.loads(path.read_text(encoding="utf8"))
            except (ValueError,OSError):pass
        if old!=m:write(path,dumps(m)+b"\n")
        # If replacing an invalid prior virtual receipt, release only its
        # exact path-owned generation after the new manifest is durable.
        if (isinstance(old,dict) and old.get("pool_owner")==m["pool_owner"]
                and old.get("pool_generation") and old["pool_generation"]!=m["pool_generation"]):
            try:pool.release(old["pool_owner"],old["pool_generation"])
            except (OSError,ValueError,sqlite3.Error):pass
    return receipts
