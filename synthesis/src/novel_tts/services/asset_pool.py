"""Immutable independent compressed audio BLOBs with occurrence references and staging pins.

Every asset is an independently decodable bitstream; only this pool may be collected. A prepared recipe stays pinned until
published/discarded, including across process crashes. All access uses a SQLite
write transaction as a conservative cross-process read/GC gate. No long-lived
or untracked file handles escape the API.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import tempfile
import uuid
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager, closing
from pathlib import Path

import numpy as np

from ..platform import audio


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _quantize(data):
    data = np.asarray(data, dtype=np.float32)
    if data.ndim != 1 or not np.isfinite(data).all():
        raise ValueError("asset PCM must be finite mono audio")
    return np.clip(np.rint(data * 32768.0), -32768, 32767).astype("<i2")


def _hash_pcm(data):
    return _digest(_quantize(data).tobytes())


def _partial_hash(data):
    """Hash after the same canonical quantization used by partials.append_part."""
    return _digest(np.rint(np.clip(np.asarray(data, dtype=np.float32), -1.0, 1.0) * 32767.0).astype("<i2").tobytes())


def _integer(value):
    if isinstance(value, bool) or int(value) != value:
        raise ValueError("sample positions must be integers")
    return int(value)


class AssetPool:
    @staticmethod
    def exists(root):
        return (Path(root) / "pool.sqlite3").is_file()

    def __init__(self, root, cache_bytes=64 * 1024 * 1024):
        self._cache_limit = max(0, int(cache_bytes))
        self._pcm_cache = OrderedDict()
        self._pcm_cache_bytes = 0
        self._pcm_cache_lock = threading.RLock()
        # In-process committed scope revisions for the read-only chapter
        # coverage cache. One update per committed transaction, not per PCM.
        self._coverage_lock=threading.Lock()
        self._coverage_epoch=0
        self._coverage_scope_revisions=OrderedDict()
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "pool.sqlite3"
        new_pool=not self.db_path.exists()
        with closing(sqlite3.connect(self.db_path, timeout=120)) as db, db:
            db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS packs (
                  id TEXT PRIMARY KEY, blob BLOB NOT NULL,
                  rate INTEGER NOT NULL, count INTEGER NOT NULL,
                  format TEXT NOT NULL, bitrate INTEGER NOT NULL,
                  bytes INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS assets (
                  id TEXT PRIMARY KEY, pack TEXT NOT NULL REFERENCES packs(id),
                  start INTEGER NOT NULL, count INTEGER NOT NULL,
                  raw_hash TEXT NOT NULL, decoded_hash TEXT NOT NULL, partial_hash TEXT NOT NULL);
                -- Cover per-pack ownership/lookups without scanning every asset or reading audio.
                CREATE INDEX IF NOT EXISTS assets_pack_id ON assets(pack,id);
                CREATE INDEX IF NOT EXISTS packs_bytes ON packs(bytes);
                CREATE INDEX IF NOT EXISTS asset_raw ON assets(raw_hash, count);
                CREATE INDEX IF NOT EXISTS asset_decoded ON assets(decoded_hash, count);
                CREATE INDEX IF NOT EXISTS asset_partial ON assets(partial_hash, count);
                CREATE TABLE IF NOT EXISTS refs (
                  owner TEXT NOT NULL, generation TEXT NOT NULL,
                  position INTEGER NOT NULL, asset TEXT NOT NULL REFERENCES assets(id),
                  PRIMARY KEY(owner,generation,position));
                CREATE INDEX IF NOT EXISTS refs_asset ON refs(asset);
                CREATE TABLE IF NOT EXISTS staged (
                  token TEXT NOT NULL, asset TEXT NOT NULL REFERENCES assets(id),
                  PRIMARY KEY(token,asset));
                CREATE INDEX IF NOT EXISTS staged_asset ON staged(asset);
                CREATE TABLE IF NOT EXISTS keys (
                  kind INTEGER NOT NULL, key TEXT NOT NULL,
                  asset TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
                  PRIMARY KEY(kind,key,asset));
                CREATE TABLE IF NOT EXISTS pending_chunks (
                  owner TEXT NOT NULL, generation TEXT NOT NULL,
                  scope TEXT NOT NULL, chapter INTEGER NOT NULL, chunk INTEGER NOT NULL,
                  group_hash TEXT NOT NULL, config_key TEXT NOT NULL,
                  rate INTEGER NOT NULL, format TEXT NOT NULL, bitrate INTEGER NOT NULL,
                  PRIMARY KEY(owner,generation));
                CREATE INDEX IF NOT EXISTS pending_scope ON pending_chunks(scope,chapter,chunk);
                CREATE TABLE IF NOT EXISTS pending_parts (
                  owner TEXT NOT NULL, generation TEXT NOT NULL, sentence INTEGER NOT NULL, part INTEGER NOT NULL,
                  asset TEXT NOT NULL REFERENCES assets(id), key TEXT NOT NULL, reuse_key TEXT NOT NULL,
                  slot INTEGER NOT NULL, seed INTEGER, count INTEGER NOT NULL, raw_peak REAL NOT NULL,
                  PRIMARY KEY(owner,generation,sentence,part),
                  FOREIGN KEY(owner,generation) REFERENCES pending_chunks(owner,generation) ON DELETE CASCADE);
                CREATE INDEX IF NOT EXISTS pending_asset ON pending_parts(asset);
                CREATE TABLE IF NOT EXISTS pending_readings (
                  owner TEXT NOT NULL, generation TEXT NOT NULL, sentence INTEGER NOT NULL, part INTEGER NOT NULL,
                  spoken TEXT NOT NULL, PRIMARY KEY(owner,generation,sentence,part),
                  FOREIGN KEY(owner,generation,sentence,part)
                    REFERENCES pending_parts(owner,generation,sentence,part) ON DELETE CASCADE);
                -- Accepted soft candidate, pinned by exact pending occurrence.
                -- Marker and occurrence commit together; no provisional global key.
                CREATE TABLE IF NOT EXISTS pending_slow (
                  owner TEXT NOT NULL, generation TEXT NOT NULL, sentence INTEGER NOT NULL, part INTEGER NOT NULL,
                  base_seed INTEGER, budget INTEGER NOT NULL, attempts INTEGER NOT NULL,
                  best_rate REAL NOT NULL, state TEXT NOT NULL, reuse_excluded INTEGER NOT NULL DEFAULT 0,
                  PRIMARY KEY(owner,generation,sentence,part),
                  FOREIGN KEY(owner,generation,sentence,part)
                    REFERENCES pending_parts(owner,generation,sentence,part) ON DELETE CASCADE,
                  CHECK(budget BETWEEN 1 AND 10), CHECK(attempts BETWEEN 0 AND budget),
                  CHECK(best_rate>0), CHECK(state IN ('pending','final')));
                CREATE INDEX IF NOT EXISTS pending_slow_state ON pending_slow(state,owner,generation);
                -- Manual acceptance belongs to one exact occurrence and does not
                -- grant global reuse. The audit outlives checkpoint release.
                CREATE TABLE IF NOT EXISTS quality_approvals (
                  issue_id TEXT NOT NULL, token TEXT NOT NULL,
                  owner TEXT NOT NULL,generation TEXT NOT NULL,sentence INTEGER NOT NULL,part INTEGER NOT NULL,
                  asset TEXT NOT NULL, approved_at TEXT NOT NULL, detail TEXT NOT NULL,
                  PRIMARY KEY(issue_id,token));
                CREATE INDEX IF NOT EXISTS quality_approval_occurrence ON quality_approvals(owner,generation,sentence,part,asset);
                CREATE INDEX IF NOT EXISTS quality_approval_token ON quality_approvals(token);
                CREATE TABLE IF NOT EXISTS audio_changes(
                  seq INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, previous INTEGER NOT NULL,
                  chapter INTEGER NOT NULL, chunk INTEGER NOT NULL, position INTEGER NOT NULL,
                  generation TEXT NOT NULL, created TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS audio_changes_scope ON audio_changes(scope,seq);
                CREATE TABLE IF NOT EXISTS audio_heads(scope TEXT PRIMARY KEY,epoch TEXT NOT NULL,seq INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS sense_checks(
                  token TEXT PRIMARY KEY, book TEXT, variant TEXT, chapter INTEGER, chunk INTEGER,
                  sentence INTEGER, part INTEGER, asset TEXT, owner TEXT, generation TEXT,
                  published_owner TEXT, position INTEGER, status TEXT, heard TEXT, detail TEXT);
                CREATE INDEX IF NOT EXISTS sense_book ON sense_checks(book,variant,chapter,chunk);
                CREATE TABLE IF NOT EXISTS sense_candidates(
                    token TEXT PRIMARY KEY, nonce TEXT NOT NULL, rate INTEGER NOT NULL,
                    seed INTEGER, heard TEXT NOT NULL, pcm BLOB NOT NULL);
                CREATE INDEX IF NOT EXISTS sense_status ON sense_checks(status,book);
                CREATE TABLE IF NOT EXISTS quality_regenerations(
                  token TEXT PRIMARY KEY, nonce TEXT NOT NULL, state TEXT NOT NULL, expected_asset TEXT NOT NULL,
                  requested_at TEXT NOT NULL, updated_at TEXT NOT NULL, error TEXT,
                  result_asset TEXT, seed INTEGER, plan TEXT,
                  CHECK(state IN ('queued','running','prepared','succeeded','failed')));
                CREATE INDEX IF NOT EXISTS quality_regeneration_state ON quality_regenerations(state,requested_at);

                CREATE TABLE IF NOT EXISTS pending_slow_quality (
                  owner TEXT NOT NULL,generation TEXT NOT NULL,sentence INTEGER NOT NULL,part INTEGER NOT NULL,
                  assessment TEXT NOT NULL,
                  PRIMARY KEY(owner,generation,sentence,part),
                  FOREIGN KEY(owner,generation,sentence,part)
                    REFERENCES pending_slow(owner,generation,sentence,part) ON DELETE CASCADE);
            """)
            if new_pool:db.execute("CREATE INDEX IF NOT EXISTS keys_asset ON keys(asset)")

    @contextmanager
    def _tx(self):
        db = sqlite3.connect(self.db_path, timeout=120)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _decode(self, path, rate, count, fmt):
        if fmt in ("wav", "flac"):
            pcm, actual_rate = audio.load_wav(path)
        else:
            with tempfile.TemporaryDirectory(dir=self.root) as td:
                wav = audio.transcode_to_wav(path, Path(td) / "decoded.wav", rate)
                pcm, actual_rate = audio.load_wav(wav)
        if actual_rate != rate or len(pcm) != count:
            raise ValueError(f"pack sample count/rate mismatch: {len(pcm)}/{actual_rate} != {count}/{rate}")
        return np.asarray(pcm, dtype=np.float32)

    def _cached_decode(self, blob_id, blob, rate, count, fmt):
        # Caller has already verified that this immutable BLOB exists and its
        # bytes hash to blob_id. Never use cache entries instead of DB lookup.
        key = (blob_id, rate, count, fmt)
        with self._pcm_cache_lock:
            hit = self._pcm_cache.get(key)
            if hit is not None:
                self._pcm_cache.move_to_end(key)
                return hit
        with tempfile.TemporaryDirectory(dir=self.root) as td:
            path = Path(td) / ("asset." + audio.FORMAT_EXT[fmt])
            path.write_bytes(blob)
            decoded = self._decode(path, rate, count, fmt)
        decoded.flags.writeable = False
        if decoded.nbytes <= self._cache_limit:
            with self._pcm_cache_lock:
                # Another reader may have installed the same immutable result.
                hit = self._pcm_cache.get(key)
                if hit is not None:
                    self._pcm_cache.move_to_end(key)
                    return hit
                self._pcm_cache[key] = decoded
                self._pcm_cache_bytes += decoded.nbytes
                while self._pcm_cache_bytes > self._cache_limit:
                    _, old = self._pcm_cache.popitem(last=False)
                    self._pcm_cache_bytes -= old.nbytes
        return decoded

    def _read_asset(self, db, asset_id, cache, *, portable=False):
        row = db.execute("""SELECT a.*,p.rate,p.count AS pack_count,p.format,p.bytes
                             FROM assets a JOIN packs p ON p.id=a.pack WHERE a.id=?""",
                         (asset_id,)).fetchone()
        if row is None:
            raise FileNotFoundError(f"unknown pool asset: {asset_id}")
        if row["pack"] not in cache:
            blob = db.execute("SELECT blob FROM packs WHERE id=?", (row["pack"],)).fetchone()[0]
            if len(blob) != row["bytes"] or _digest(blob) != row["pack"]:
                raise ValueError(f"asset BLOB corrupted: {row['pack']}")
            cache[row["pack"]] = self._cached_decode(row["pack"], blob, row["rate"], row["pack_count"], row["format"])
        piece = cache[row["pack"]][row["start"]:row["start"] + row["count"]]
        if len(piece) != row["count"]:
            raise ValueError(f"asset sample verification failed: {asset_id}")
        if _hash_pcm(piece) != row["decoded_hash"]:
            # Only exact SHA-verified imported compressed packs may be decoded
            # by another platform's codec. Its integer PCM rounding can differ.
            # Native generation/reuse keeps the original strict hash policy.
            proof = None
            if portable and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='imported_asset_proof'").fetchone():
                proof=db.execute("SELECT 1 FROM imported_asset_proof WHERE asset=? AND pack=? AND source_decoded_hash=?",
                                 (asset_id,row["pack"],row["decoded_hash"])).fetchone()
            if not proof:raise ValueError(f"asset verification failed: {asset_id}")
        return piece.copy(), row["rate"]

    def prepare(self, pcm, rate, parts, gain=1.0, fmt="opus", bitrate=0):
        """Stage exact integer-sample recipe; caller must publish or discard.

        Input audio is pre-gain PCM. All input samples must belong to one of the
        ordered parts or be zero-valued gaps. Unsupported codecs/count mismatches fail
        closed so the caller can keep legacy storage instead.
        """
        input_pcm = np.asarray(pcm, dtype=np.float32)
        raw = _quantize(input_pcm)
        rate = _integer(rate)
        gain = float(gain)
        fmt = str(fmt).lower().strip()
        if fmt not in ("wav", "flac", "opus"):
            raise ValueError(f"unsupported pack codec: {fmt}")
        if rate <= 0 or not len(raw) or not math.isfinite(gain) or gain < 0:
            raise ValueError("invalid pack rate, length or gain")
        bitrate = (int(bitrate) or audio.DEFAULT_BITRATE[fmt]) if fmt == "opus" else 0
        if bitrate < 0:
            raise ValueError("invalid bitrate")
        rows = []
        end = 0
        for p in parts:
            start, count = _integer(p["start"]), _integer(p["count"])
            if start < end or count <= 0 or start + count > len(raw) or np.any(raw[end:start]):
                raise ValueError("parts must not overlap; uncovered gaps must be zero")
            piece = raw[start:start + count]
            digest = _digest(piece.tobytes())
            row = dict(start=start, count=count, key=str(p.get("key") or ""),
                       reuse_key=str(p.get("reuse_key") or ""),
                       variant_slot=int(p.get("variant_slot", 0)))
            rows.append((row, digest, piece, _partial_hash(input_pcm[start:start+count])))
            end = start + count
        if not rows or np.any(raw[end:]):
            raise ValueError("uncovered tail must be zero and at least one asset is required")
        token = uuid.uuid4().hex
        with self._tx() as db:
            pending = {}
            verified = {}
            cache = {}
            for row, digest, piece, partial in rows:
                if digest in verified:
                    row["asset_id"] = verified[digest]
                    continue
                hits = db.execute("""SELECT a.id FROM assets a JOIN packs p ON a.pack=p.id
                       WHERE (a.raw_hash=? OR a.decoded_hash=? OR a.partial_hash=?) AND a.count=?
                         AND p.rate=? AND p.format=? AND p.bitrate=?
                       ORDER BY CASE WHEN a.raw_hash=? THEN 0 ELSE 1 END, a.id""",
                      (digest, digest, partial, row["count"], rate, fmt, bitrate, digest))
                for hit in hits:
                    try:
                        self._read_asset(db, hit["id"], cache)
                    except (OSError, ValueError, RuntimeError):
                        continue
                    verified[digest] = row["asset_id"] = hit["id"]
                    break
                else:
                    asset_id = _digest(f"{rate}:{fmt}:{bitrate}:{digest}".encode())
                    # A corrupt file must not silently acquire additional refs.
                    if db.execute("SELECT 1 FROM assets WHERE id=?", (asset_id,)).fetchone():
                        raise ValueError(f"asset already exists but is unreadable: {asset_id}")
                    pending[asset_id] = (digest, piece)
                    verified[digest] = row["asset_id"] = asset_id
            # Encode each unique asset as a standalone stream. No codec state
            # or container boundaries are shared between different sentences.
            for asset_id, (digest, piece) in pending.items():
                packed = piece.astype(np.float32) / 32768.0
                ext = audio.FORMAT_EXT[fmt]
                with tempfile.TemporaryDirectory(dir=self.root) as td:
                    tmp = Path(td) / f"asset.{ext}"
                    audio.save_encoded(tmp, packed, rate, fmt, bitrate)
                    decoded = self._decode(tmp, rate, len(packed), fmt)
                    if fmt != "opus" and not np.array_equal(_quantize(decoded), _quantize(packed)):
                        raise ValueError("lossless asset changed PCM")
                    blob = tmp.read_bytes()
                pack_id = _digest(blob)
                db.execute("INSERT OR IGNORE INTO packs VALUES(?,?,?,?,?,?,?)",
                           (pack_id, sqlite3.Binary(blob), rate, len(packed), fmt, bitrate, len(blob)))
                db.execute("INSERT INTO assets VALUES(?,?,?,?,?,?,?)",
                           (asset_id, pack_id, 0, len(piece), digest,
                            _hash_pcm(decoded), _partial_hash(decoded)))
            for row, _, _, _ in rows:
                db.execute("INSERT OR IGNORE INTO staged VALUES(?,?)", (token, row["asset_id"]))
        return dict(version=1, sample_rate=rate, count=len(raw), gain=gain, format=fmt,
                    bitrate=bitrate, stage=token, parts=[r for r, _, _, _ in rows])


    def prepare_migration_opus(self,pcm,rate,parts,gain=1.0,bitrate=24000,*,workers=2,group_size=5):
        """Reader-only, independently encoded whole-sentence assets.

        Reuse only exact PCM matches. The source is already geometry-verified.
        Batch codec work is bounded, happens outside the SQL writer, and never
        aliases adjacent audio. Every encoded output has a verified PCM hash.
        All staged references are committed in one short transaction.
        """
        from concurrent.futures import ThreadPoolExecutor

        rate=_integer(rate);bitrate=_integer(bitrate);gain=float(gain)
        workers=max(1,min(2,_integer(workers)))
        group_size=max(1,min(5,_integer(group_size)))
        raw=_quantize(pcm)
        if rate<=0 or bitrate<=0 or not math.isfinite(gain) or gain<0 or not len(raw):
            raise ValueError("invalid migration PCM, rate, gain or bitrate")
        rows=[];unique={};end=0
        for p in parts:
            start,n=_integer(p["start"]),_integer(p["count"])
            if p.get("key") or p.get("reuse_key"):
                raise ValueError("historical migration must not register synthesis keys")
            if start!=end or n<=0 or start+n>len(raw):
                raise ValueError("historical migration must exactly cover PCM")
            piece=raw[start:start+n];digest=_digest(piece.tobytes())
            row=dict(start=start,count=n,key="",reuse_key="",variant_slot=0)
            rows.append((row,digest));end=start+n
            if digest not in unique:
                packed=piece.astype(np.float32)/32768.0
                unique[digest]=dict(raw=piece,rate=rate,fmt="opus",bitrate=bitrate,digest=digest,
                    partial=_partial_hash(packed),snap=None,encoded=False,reused_asset=False,encode_ms=0.,verify_ms=0.)
        if not rows or end!=len(raw):raise ValueError("historical migration has uncovered PCM")
        # Exact raw/decoded hash, independent asset, compatible codec/rate.
        # Read BLOB snapshots, never hold a writer while decoding existing assets.
        with closing(self._checkpoint_connection()) as db:
            for p in unique.values():
                hits=db.execute("""SELECT a.id FROM assets a JOIN packs p ON p.id=a.pack
                     WHERE (a.raw_hash=? OR a.decoded_hash=?) AND a.count=? AND a.start=0 AND a.count=p.count
                     AND p.rate=? AND p.format='opus' AND p.bitrate=?
                     ORDER BY CASE WHEN a.raw_hash=? THEN 0 ELSE 1 END,a.id""",
                     (p["digest"],p["digest"],len(p["raw"]),rate,bitrate,p["digest"])).fetchall()
                for hit in hits:
                    snap=self._snapshot_asset(db,hit["id"])
                    if snap is None:continue
                    try:self._verify_snapshot(snap)
                    except (OSError,ValueError,RuntimeError):continue
                    p["snap"]=snap;p["reused_asset"]=True;break
        missing=[p for p in unique.values() if p["snap"] is None]
        groups=[];group=[];samples=0;sample_cap=rate*240
        for p in missing:
            n=len(p["raw"])
            if group and (len(group)>=group_size or samples+n>sample_cap):
                groups.append(group);group=[];samples=0
            group.append(p);samples+=n
        if group:groups.append(group)

        def single(p,packed):
            with tempfile.TemporaryDirectory(dir=self.root) as td:
                path=Path(td)/"asset.ogg"
                audio.save_encoded(path,packed,rate,"opus",bitrate)
                decoded=self._decode(path,rate,len(packed),"opus")
                return path.read_bytes(),decoded

        def encode_group(batch):
            pieces=[p["raw"].astype(np.float32)/32768.0 for p in batch]
            tick=time.perf_counter()
            if len(batch)>1:
                try:outputs,enc,verify=audio.encode_verify_opus_batch(pieces,rate,bitrate,self.root)
                except (OSError,RuntimeError,ValueError):
                    # A failed batch is never partly committed. Retry each
                    # independent stream under the same exact checks.
                    outputs=[single(p,pcm) for p,pcm in zip(batch,pieces)]
                    enc=(time.perf_counter()-tick)*1000.;verify=0.
            else:
                outputs=[single(batch[0],pieces[0])]
                enc=(time.perf_counter()-tick)*1000.;verify=0.
            if len(outputs)!=len(batch):raise ValueError("Opus batch result count mismatch")
            return batch,outputs,enc,verify

        def cache_verified(p,decoded):
            # This cache is not persistence proof. Every publication read still
            # re-fetches/validates stored BLOB SHA and exact decoded PCM hash.
            # It saves only redundant process startup and decoding.
            snap=p["snap"];cache_key=(snap["pack"],rate,snap["pack_count"],"opus")
            decoded=np.asarray(decoded,dtype=np.float32)
            if decoded.nbytes>self._cache_limit:return
            decoded.flags.writeable=False
            with self._pcm_cache_lock:
                old=self._pcm_cache.pop(cache_key,None)
                if old is not None:self._pcm_cache_bytes-=old.nbytes
                self._pcm_cache[cache_key]=decoded
                self._pcm_cache_bytes+=decoded.nbytes
                while self._pcm_cache_bytes>self._cache_limit:
                    _,old=self._pcm_cache.popitem(last=False);self._pcm_cache_bytes-=old.nbytes

        # Only two groups are in flight; release decoded result arrays into the
        # normal bounded 64MiB immutable cache as soon as each wave finishes.
        if groups:
            with ThreadPoolExecutor(max_workers=workers,thread_name_prefix="reader-opus") as executor:
                for i in range(0,len(groups),workers):
                    futures=[executor.submit(encode_group,g) for g in groups[i:i+workers]]
                    for future in futures:
                        batch,outputs,enc,verify=future.result()
                        for p,(blob,decoded) in zip(batch,outputs):
                            self._encoded_checkpoint(p,blob,decoded,enc/len(batch),verify/len(batch))
                            cache_verified(p,decoded)
                    # Future objects retain their returned decoded arrays; the
                    # next wave must not also retain this one.
                    del future,futures,batch,outputs,decoded

        token=uuid.uuid4().hex
        with self._tx() as db:
            for p in unique.values():
                # Revalidate immutable concurrent rows and BLOB checksums;
                # no codec, temporary files or model work inside this txn.
                self._insert_checkpoint_asset(db,p)
                aid=p["snap"]["id"]
                db.execute("INSERT OR IGNORE INTO staged VALUES(?,?)",(token,aid))
            for row,digest in rows:row["asset_id"]=unique[digest]["snap"]["id"]
        return dict(version=1,sample_rate=rate,count=len(raw),gain=gain,format="opus",
                    bitrate=bitrate,stage=token,parts=[r for r,_ in rows])

    def _checkpoint_connection(self):
        db=sqlite3.connect(self.db_path.as_uri()+"?mode=ro",uri=True,timeout=15)
        db.row_factory=sqlite3.Row
        return db

    @staticmethod
    def _checkpoint_metadata(row):
        if row is None:return None
        meta=dict(asset_id=row["asset"],count=row["count"],raw_peak=row["raw_peak"],
                  seed=row["seed"],key=row["key"],reuse_key=row["reuse_key"],
                  variant_slot=row["slot"],sentence=row["sentence"],part=row["part"])
        if "manual_approved" in row.keys() and row["manual_approved"]:meta["manual_approved"]=True
        if "slow_state" in row.keys() and row["slow_state"] is not None:
            meta.update(soft_pending=row["slow_state"]=="pending",soft_base_seed=row["slow_base_seed"],
                        soft_budget=int(row["slow_budget"]),soft_attempts=int(row["slow_attempts"]),
                        soft_best_rate=float(row["slow_best_rate"]),soft_reuse_excluded=bool(row["slow_reuse_excluded"]))
            if "slow_assessment" in row.keys() and row["slow_assessment"]:
                meta["soft_assessment"]=json.loads(row["slow_assessment"])
        return meta

    _PENDING_META_SQL="""SELECT p.*,s.state AS slow_state,s.base_seed AS slow_base_seed,
            s.budget AS slow_budget,s.attempts AS slow_attempts,s.best_rate AS slow_best_rate,
            s.reuse_excluded AS slow_reuse_excluded,z.assessment AS slow_assessment,
            EXISTS(SELECT 1 FROM quality_approvals q WHERE q.owner=p.owner AND q.generation=p.generation
                AND q.sentence=p.sentence AND q.part=p.part AND q.asset=p.asset) AS manual_approved
        FROM pending_parts p LEFT JOIN pending_slow s
        ON p.owner=s.owner AND p.generation=s.generation AND p.sentence=s.sentence AND p.part=s.part
        LEFT JOIN pending_slow_quality z ON p.owner=z.owner AND p.generation=z.generation AND p.sentence=z.sentence AND p.part=z.part"""

    def checkpoint_get(self, owner, generation, ident):
        with closing(self._checkpoint_connection()) as db:
            row=db.execute(self._PENDING_META_SQL+""" JOIN assets a ON a.id=p.asset
                            WHERE p.owner=? AND p.generation=? AND p.sentence=? AND p.part=?""",
                           (owner,generation,*ident)).fetchone()
            return self._checkpoint_metadata(row)

    def checkpoint_get_all(self,owner,generation):
        with closing(self._checkpoint_connection()) as db:
            rows={(r["sentence"],r["part"]):self._checkpoint_metadata(r) for r in db.execute(
                self._PENDING_META_SQL+" WHERE p.owner=? AND p.generation=?",(owner,generation))}
            if rows:
                for sentence,part,spoken in db.execute(
                        "SELECT sentence,part,spoken FROM pending_readings WHERE owner=? AND generation=?",
                        (owner,generation)):
                    if (sentence,part) in rows:
                        rows[sentence,part]["spoken"]=spoken
            return rows

    @staticmethod
    def _save_reading(db,checkpoint,position):
        if checkpoint.get("corrected_input"):
            db.execute("INSERT INTO pending_readings VALUES(?,?,?,?,?)",
                       (*position,checkpoint["corrected_input"]))

    @staticmethod
    def _same_pending(meta,key,reuse_key,slot):
        return meta and meta["key"]==key and meta["reuse_key"]==reuse_key and meta["variant_slot"]==slot

    def _snapshot_asset(self,db,asset_id):
        row=db.execute("""SELECT a.id,a.pack,a.start,a.count,a.raw_hash,a.decoded_hash,a.partial_hash,
                          p.blob,p.rate,p.count AS pack_count,p.format,p.bitrate,p.bytes
                          FROM assets a JOIN packs p ON p.id=a.pack WHERE a.id=?""",(asset_id,)).fetchone()
        return dict(row) if row is not None else None

    def _verify_snapshot(self,row):
        if len(row["blob"])!=row["bytes"] or _digest(row["blob"])!=row["pack"]:
            raise ValueError("pending asset BLOB corrupted")
        full=self._cached_decode(row["pack"],row["blob"],row["rate"],row["pack_count"],row["format"])
        piece=full[row["start"]:row["start"]+row["count"]]
        if len(piece)!=row["count"] or _hash_pcm(piece)!=row["decoded_hash"]:
            raise ValueError("pending asset PCM verification failed")
        return piece.copy()

    def checkpoint_read(self,owner,generation,metadata):
        # Fetch an immutable BLOB snapshot under read-only SQLite, then decode
        # outside any write lock. Pending refs are the durable GC protection.
        with closing(self._checkpoint_connection()) as db:
            row=db.execute("""SELECT asset,count FROM pending_parts WHERE owner=? AND generation=?
                            AND sentence=? AND part=?""",(owner,generation,metadata["sentence"],metadata["part"])).fetchone()
            if row is None or row["asset"]!=metadata["asset_id"] or row["count"]!=metadata["count"]:
                raise ValueError("pending occurrence changed or was removed")
            snap=self._snapshot_asset(db,row["asset"])
        if snap is None:raise FileNotFoundError("pending asset missing")
        return self._verify_snapshot(snap)

    def _prepare_checkpoint(self,checkpoint,ident,key,reuse_key,slot,pcm,seed=None,raw_peak=None,asset_id=None,soft=None,
                            *,replace_existing=False):
        owner,generation=checkpoint["owner"],checkpoint["generation"]
        sentence,part=map(_integer,ident)
        if sentence<0 or part<0:raise ValueError("invalid pending occurrence position")
        rate,fmt,bitrate=checkpoint["rate"],checkpoint["format"],checkpoint["bitrate"]
        key,reuse_key,slot=str(key),str(reuse_key or ""),_integer(slot)
        if not key or slot<0:raise ValueError("invalid checkpoint key/slot")
        seed=None if seed is None else _integer(seed)
        if soft is not None:
            budget=_integer(soft["budget"]);best_rate=float(soft["rate"])
            if not 1<=budget<=10 or not math.isfinite(best_rate) or best_rate<=0:
                raise ValueError("invalid slow candidate budget/rate")
            assessment=soft.get("assessment")
            if assessment is not None:self._assessment_json(assessment)
            soft=dict(budget=budget,rate=best_rate,assessment=assessment)
        original=np.asarray(pcm,dtype=np.float32)
        raw=_quantize(original)
        if not len(raw):raise ValueError("empty pending audio")
        peak=float(np.max(np.abs(original))) if raw_peak is None else float(raw_peak)
        if not math.isfinite(peak) or peak<0:raise ValueError("invalid pending peak")
        prior=self.checkpoint_get(owner,generation,(sentence,part))
        encoded=False;reused_asset=False;encode_ms=verify_ms=tx_ms=0.0;inserted_bytes=0
        if prior is not None:
            if not self._same_pending(prior,key,reuse_key,slot):
                raise ValueError("pending occurrence key/variant changed")
            # Ordinary resume never edits a durable occurrence. Only an
            # explicit soft compare-and-swap may prepare an alternative.
            if not replace_existing:
                return {"result":dict(prior,encoded=False,reused_asset=True,encode_ms=0.0,verify_ms=0.0,tx_ms=0.0,inserted_bytes=0)}
        digest=_digest(raw.tobytes());partial=_partial_hash(original)
        with closing(self._checkpoint_connection()) as db:
            if asset_id:
                candidates=[asset_id]
            else:
                candidates=[r[0] for r in db.execute("""SELECT a.id FROM assets a JOIN packs p ON p.id=a.pack
                    WHERE (a.raw_hash=? OR a.decoded_hash=? OR a.partial_hash=?) AND a.count=?
                    AND p.rate=? AND p.format=? AND p.bitrate=?
                    ORDER BY CASE WHEN a.raw_hash=? THEN 0 ELSE 1 END,a.id LIMIT 8""",
                    (digest,digest,partial,len(raw),rate,fmt,bitrate,digest))]
            snapshots=[self._snapshot_asset(db,a) for a in candidates]
        snap=None
        for candidate in snapshots:
            if (candidate is None or candidate["rate"]!=rate or candidate["format"]!=fmt or
                    candidate["bitrate"]!=bitrate or candidate["count"]!=len(raw) or
                    not (digest in (candidate["raw_hash"],candidate["decoded_hash"]) or partial==candidate["partial_hash"])):
                continue
            tick=time.perf_counter()
            try:self._verify_snapshot(candidate)
            except (OSError,ValueError,RuntimeError):continue
            finally:verify_ms+=(time.perf_counter()-tick)*1000.0
            snap=candidate;reused_asset=True;break
        if asset_id and snap is None:
            raise ValueError("explicit reused asset does not match checkpoint PCM/profile")
        return dict(checkpoint=checkpoint,owner=owner,generation=generation,
                    sentence=sentence,part=part,rate=rate,fmt=fmt,bitrate=bitrate,
                    key=key,reuse_key=reuse_key,slot=slot,seed=seed,peak=peak,raw=raw,
                    digest=digest,partial=partial,snap=snap,encoded=False,reused_asset=reused_asset,
                    encode_ms=encode_ms,verify_ms=verify_ms,soft=soft)

    def _encoded_checkpoint(self,p,blob,decoded,encode_ms,verify_ms):
        raw,rate,fmt,bitrate,digest=p["raw"],p["rate"],p["fmt"],p["bitrate"],p["digest"]
        if len(decoded)!=len(raw) or not np.isfinite(decoded).all():
            raise ValueError("pending asset invalid decoded PCM")
        if fmt!="opus" and not np.array_equal(_quantize(decoded),raw):
            raise ValueError("lossless pending asset changed PCM")
        p["snap"]=dict(id=_digest(f"{rate}:{fmt}:{bitrate}:{digest}".encode()),pack=_digest(blob),
                       start=0,count=len(raw),raw_hash=digest,decoded_hash=_hash_pcm(decoded),
                       partial_hash=_partial_hash(decoded),blob=blob,rate=rate,pack_count=len(raw),
                       format=fmt,bitrate=bitrate,bytes=len(blob))
        p["encoded"]=True
        p["encode_ms"]+=encode_ms
        p["verify_ms"]+=verify_ms

    def _encode_checkpoint_single(self,p):
        if p.get("snap") is not None:
            return
        # Codec and full geometry verification never hold the SQLite writer.
        raw,rate,fmt,bitrate=p["raw"],p["rate"],p["fmt"],p["bitrate"]
        packed=raw.astype(np.float32)/32768.0
        with tempfile.TemporaryDirectory(dir=self.root) as td:
            target=Path(td)/("asset."+audio.FORMAT_EXT[fmt])
            tick=time.perf_counter()
            audio.save_encoded(target,packed,rate,fmt,bitrate)
            enc=(time.perf_counter()-tick)*1000.0
            tick=time.perf_counter()
            decoded=self._decode(target,rate,len(raw),fmt)
            verify=(time.perf_counter()-tick)*1000.0
            blob=target.read_bytes()
        self._encoded_checkpoint(p,blob,decoded,enc,verify)

    def _insert_checkpoint_asset(self,db,p):
        rate,fmt,bitrate=p["rate"],p["fmt"],p["bitrate"]
        raw,digest,partial,snap=p["raw"],p["digest"],p["partial"],p["snap"]
        reused_asset=p["reused_asset"];inserted_bytes=0
        existing_asset=self._snapshot_asset(db,snap["id"])
        if existing_asset is not None:
            reused_asset=True
            if (existing_asset["rate"]!=rate or existing_asset["format"]!=fmt or
                existing_asset["bitrate"]!=bitrate or existing_asset["count"]!=len(raw) or
                not (digest in (existing_asset["raw_hash"],existing_asset["decoded_hash"]) or partial==existing_asset["partial_hash"]) or
                len(existing_asset["blob"])!=existing_asset["bytes"] or
                _digest(existing_asset["blob"])!=existing_asset["pack"]):
                raise ValueError("concurrent pool asset failed immutable checksum")
        else:
            inserted=db.execute("INSERT OR IGNORE INTO packs VALUES(?,?,?,?,?,?,?)",
                       (snap["pack"],sqlite3.Binary(snap["blob"]),rate,snap["pack_count"],fmt,bitrate,snap["bytes"])).rowcount
            inserted_bytes=snap["bytes"] if inserted else 0
            pack=db.execute("SELECT rate,count,format,bitrate,bytes,blob FROM packs WHERE id=?",(snap["pack"],)).fetchone()
            if tuple(pack)[:5]!=(rate,snap["pack_count"],fmt,bitrate,snap["bytes"]) or _digest(pack["blob"])!=snap["pack"]:
                raise ValueError("existing compressed BLOB geometry/checksum mismatch")
            db.execute("INSERT INTO assets VALUES(?,?,?,?,?,?,?)",
                       (snap["id"],snap["pack"],snap["start"],snap["count"],snap["raw_hash"],snap["decoded_hash"],snap["partial_hash"]))
        return reused_asset,inserted_bytes

    def _commit_checkpoint(self,db,p):
        # This body is also used for batch transactions. All PCM inspection and
        # compression happened outside the write lock; revalidate races here.
        checkpoint=p["checkpoint"]
        owner,generation=p["owner"],p["generation"]
        sentence,part=p["sentence"],p["part"]
        rate,fmt,bitrate=p["rate"],p["fmt"],p["bitrate"]
        key,reuse_key,slot=p["key"],p["reuse_key"],p["slot"]
        seed,peak,raw=p["seed"],p["peak"],p["raw"]
        digest,partial,snap=p["digest"],p["partial"],p["snap"]
        reused_asset=p["reused_asset"];inserted_bytes=0
        existing=db.execute(self._PENDING_META_SQL+" WHERE p.owner=? AND p.generation=? AND p.sentence=? AND p.part=?",
                            (owner,generation,sentence,part)).fetchone()
        soft_created=False
        if existing is not None:
            meta=self._checkpoint_metadata(existing)
            if not self._same_pending(meta,key,reuse_key,slot):
                raise ValueError("pending occurrence raced with different configuration")
            reused_asset=True
        else:
            reused_asset,inserted_bytes=self._insert_checkpoint_asset(db,p)
            fields=("owner","generation","scope","chapter","chunk","group_hash","config_key","rate","format","bitrate")
            expected=tuple(checkpoint[k] for k in fields)
            db.execute("INSERT OR IGNORE INTO pending_chunks VALUES(?,?,?,?,?,?,?,?,?,?)",expected)
            check=db.execute("SELECT * FROM pending_chunks WHERE owner=? AND generation=?",(owner,generation)).fetchone()
            if tuple(check)!=expected:raise ValueError("pending scope/config collision")
            db.execute("INSERT INTO pending_parts VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (owner,generation,sentence,part,snap["id"],key,reuse_key,slot,seed,len(raw),peak))
            self._save_reading(db,checkpoint,(owner,generation,sentence,part))
            if p.get("soft") is not None:
                soft=p["soft"]
                db.execute("INSERT INTO pending_slow VALUES(?,?,?,?,?,?,?,?,?,0)",
                           (owner,generation,sentence,part,seed,soft["budget"],0,soft["rate"],"pending"))
                if soft.get("assessment") is not None:
                    self._write_assessment(db,(owner,generation,sentence,part),soft["assessment"])
                soft_created=True
            elif not p.get("private_approval"):
                for kind,k in enumerate((key,reuse_key)):
                    if k:db.execute("INSERT OR IGNORE INTO keys VALUES(?,?,?)",(kind,k,snap["id"]))
            row=db.execute(self._PENDING_META_SQL+" WHERE p.owner=? AND p.generation=? AND p.sentence=? AND p.part=?",
                           (owner,generation,sentence,part)).fetchone()
            meta=self._checkpoint_metadata(row)
        return dict(meta,encoded=p["encoded"],reused_asset=reused_asset,soft_created=soft_created,
                    encode_ms=p["encode_ms"],verify_ms=p["verify_ms"],tx_ms=0.0,
                    inserted_bytes=inserted_bytes)

    def _coverage_changed(self,scopes):
        scopes=set(scopes)
        if not scopes:return
        with self._coverage_lock:
            self._coverage_epoch+=1
            for scope in scopes:
                self._coverage_scope_revisions[scope]=self._coverage_epoch
                self._coverage_scope_revisions.move_to_end(scope)
            while len(self._coverage_scope_revisions)>2048:
                self._coverage_scope_revisions.popitem(last=False)

    def checkpoint_coverage_revision(self,scope):
        with self._coverage_lock:
            return self._coverage_scope_revisions.get(scope,0)

    def checkpoint_put(self,checkpoint,ident,key,reuse_key,slot,pcm,seed=None,raw_peak=None,asset_id=None,soft=None):
        p=self._prepare_checkpoint(checkpoint,ident,key,reuse_key,slot,pcm,seed,raw_peak,asset_id,soft)
        if "result" in p:
            return p["result"]
        self._encode_checkpoint_single(p)
        tick=time.perf_counter()
        with self._tx() as db:
            meta=self._commit_checkpoint(db,p)
        self._coverage_changed((checkpoint["scope"],))
        meta["tx_ms"]=(time.perf_counter()-tick)*1000.0
        return meta

    def checkpoint_put_many(self,requests,*,batch_codec=True):
        """Bounded real batch; return metadata or actual exception per request.

        The caller retains part/PCM limits and receives no successful metadata
        until the corresponding transaction committed. On attributable codec
        error, fall back to individually verified streams. Unrelated valid
        pieces remain recoverable, not silently discarded.
        """
        prepared,results=self._prepare_checkpoint_batch(requests,batch_codec=batch_codec)
        return self._commit_checkpoint_batch(requests,prepared,results)

    def _prepare_checkpoint_batch(self,requests,*,batch_codec=True):
        """Encode and verify bounded groups without publishing any references."""
        if not 1<=len(requests)<=8:
            raise ValueError("pending checkpoint transaction batch must contain 1–8 occurrences")
        results=[None]*len(requests)
        prepared={}
        for i,request in enumerate(requests):
            try:
                p=self._prepare_checkpoint(**request)
                if "result" in p:
                    results[i]=p["result"]
                else:
                    prepared[i]=p
            except (OSError,ValueError,RuntimeError,sqlite3.Error) as exc:
                results[i]=exc
        groups={}
        duplicates={}
        leaders={}
        for i,p in prepared.items():
            if p["snap"] is not None:
                continue
            key=(p["rate"],p["fmt"],p["bitrate"],p["digest"],len(p["raw"]))
            if key in leaders:
                duplicates[i]=leaders[key]
                continue
            leaders[key]=i
            groups.setdefault(key[:3],[]).append(i)
        def single(i):
            try:
                self._encode_checkpoint_single(prepared[i])
            except (OSError,ValueError,RuntimeError) as exc:
                results[i]=exc
        for (rate,fmt,bitrate),ids in groups.items():
            if not batch_codec or fmt!="opus" or len(ids)<2:
                for i in ids:single(i)
                continue
            tick=time.perf_counter()
            try:
                parts=[prepared[i]["raw"].astype(np.float32)/32768.0 for i in ids]
                output,encode_ms,verify_ms=audio.encode_verify_opus_batch(parts,rate,bitrate,self.root)
                if len(output)!=len(ids):
                    raise ValueError("Opus batch result count mismatch")
                # Validate all decoded geometry first; no incomplete batch is
                # published and fallback still runs per-stream verification.
                for i,(blob,decoded) in zip(ids,output):
                    if not blob or len(decoded)!=len(prepared[i]["raw"]) or not np.isfinite(decoded).all():
                        raise ValueError("invalid decoded Opus batch result")
                for i,(blob,decoded) in zip(ids,output):
                    self._encoded_checkpoint(prepared[i],blob,decoded,encode_ms/len(ids),verify_ms/len(ids))
                prepared[ids[0]]["codec_batch"]=dict(items=len(ids),encode_ms=encode_ms,verify_ms=verify_ms)
            except (OSError,ValueError,RuntimeError,TimeoutError) as exc:
                # Failed shared process is not evidence that every clip failed.
                # Discard its output and re-run original individual validation.
                for i in ids:
                    prepared[i]["snap"]=None
                    prepared[i]["encoded"]=False
                prepared[ids[0]]["codec_batch_fallback_ms"]=(time.perf_counter()-tick)*1000.0
                for i in ids:single(i)
        for i,leader in duplicates.items():
            if results[leader] is not None:
                # A real per-row encoding failure must remain independently
                # observable; identical PCM can still succeed on another try.
                single(i)
            else:
                prepared[i]["snap"]=prepared[leader]["snap"]
                prepared[i]["reused_asset"]=True
        return prepared,results

    def _commit_checkpoint_batch(self,requests,prepared,results):
        valid=[i for i in prepared if results[i] is None]
        if valid:
            tick=time.perf_counter()
            try:
                with self._tx() as db:
                    committed=[self._commit_checkpoint(db,prepared[i]) for i in valid]
            except (ValueError,sqlite3.IntegrityError):
                # Whole batch rolled back. Isolate row-specific conflicts only;
                # systemic DB failure propagates rather than storming retries.
                failed_ms=(time.perf_counter()-tick)*1000.0
                for n,i in enumerate(valid):
                    mark=time.perf_counter()
                    try:
                        with self._tx() as db:
                            meta=self._commit_checkpoint(db,prepared[i])
                        self._coverage_changed((requests[i]["checkpoint"]["scope"],))
                        meta["tx_ms"]=(time.perf_counter()-mark)*1000.0
                        if n==0:meta["tx_batch_fallback_ms"]=failed_ms
                        results[i]=meta
                    except (ValueError,sqlite3.IntegrityError) as exc:
                        results[i]=exc
            else:
                self._coverage_changed(requests[i]["checkpoint"]["scope"] for i in valid)
                elapsed=(time.perf_counter()-tick)*1000.0
                for i,meta in zip(valid,committed):
                    meta["tx_ms"]=elapsed/len(valid)
                    results[i]=meta
                if len(valid)>1:
                    results[valid[0]]["tx_batch"]=dict(items=len(valid),elapsed_ms=elapsed)
        for i,p in prepared.items():
            meta=results[i]
            if isinstance(meta,dict):
                for key in ("codec_batch","codec_batch_fallback_ms"):
                    if key in p:meta[key]=p[key]
        return results

    def _soft_check(self,db,request):
        cp=request["checkpoint"];sentence,part=request["ident"];expected=request["meta"]
        row=db.execute(self._PENDING_META_SQL+" WHERE p.owner=? AND p.generation=? AND p.sentence=? AND p.part=?",
                       (cp["owner"],cp["generation"],sentence,part)).fetchone()
        meta=self._checkpoint_metadata(row)
        header=db.execute("SELECT * FROM pending_chunks WHERE owner=? AND generation=?",
                          (cp["owner"],cp["generation"])).fetchone()
        fields=("owner","generation","scope","chapter","chunk","group_hash","config_key","rate","format","bitrate")
        if (header is None or tuple(header)!=tuple(cp[k] for k in fields) or meta is None or
                not meta.get("soft_pending") or any(meta.get(k)!=expected.get(k) for k in
                 ("asset_id","key","reuse_key","variant_slot","count","seed","soft_base_seed","soft_budget","soft_attempts","soft_best_rate"))):
            raise ValueError("slow candidate changed or no longer matches exact pending occurrence")
        return meta

    @staticmethod
    def _assessment_json(assessment):
        if not isinstance(assessment,dict):raise ValueError("invalid candidate QC assessment")
        raw=json.dumps(assessment,ensure_ascii=False,allow_nan=False,separators=(",",":"))
        if len(raw.encode("utf8"))>4096:raise ValueError("candidate QC assessment too large")
        return raw

    def _write_assessment(self,db,args,assessment):
        if assessment is None:
            db.execute("DELETE FROM pending_slow_quality WHERE owner=? AND generation=? AND sentence=? AND part=?",args)
        else:
            db.execute("INSERT OR REPLACE INTO pending_slow_quality VALUES(?,?,?,?,?)",(*args,self._assessment_json(assessment)))

    def link_slow_candidate(self,source,targets):
        """Attach already verified provisional audio to exact compatible
        occurrences of the same task. Never expose it to global reuse.
        """
        tick=time.perf_counter()
        out=[]
        with self._tx() as db:
            meta=self._soft_check(db,source)
            original=source["checkpoint"]
            for target in targets:
                cp=target["checkpoint"];sentence,part=target["ident"]
                if (any(cp[k]!=original[k] for k in ("config_key","rate","format","bitrate")) or
                        target["reuse_key"]!=meta["reuse_key"] or target["slot"]!=meta["variant_slot"] or
                        target["base_seed"]!=meta["soft_base_seed"] or sentence<0 or part<0):
                    raise ValueError("incompatible provisional reuse target")
                args=(cp["owner"],cp["generation"],sentence,part)
                fields=("owner","generation","scope","chapter","chunk","group_hash","config_key","rate","format","bitrate")
                expected=tuple(cp[k] for k in fields)
                db.execute("INSERT OR IGNORE INTO pending_chunks VALUES(?,?,?,?,?,?,?,?,?,?)",expected)
                header=db.execute("SELECT * FROM pending_chunks WHERE owner=? AND generation=?",args[:2]).fetchone()
                if header is None or tuple(header)!=expected:
                    raise ValueError("provisional target checkpoint identity mismatch")
                prior=self._checkpoint_metadata(db.execute(self._PENDING_META_SQL+
                    " WHERE p.owner=? AND p.generation=? AND p.sentence=? AND p.part=?",args).fetchone())
                if prior is not None:
                    if (not self._same_pending(prior,target["key"],target["reuse_key"],target["slot"]) or
                            any(prior.get(k)!=meta.get(k) for k in ("asset_id","soft_pending","soft_base_seed",
                                                                  "soft_budget","soft_attempts","soft_best_rate"))):
                        raise ValueError("provisional alias would replace a different durable occurrence")
                    out.append(dict(prior,soft_created=False))
                    continue
                db.execute("INSERT INTO pending_parts VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (*args,meta["asset_id"],target["key"],target["reuse_key"],target["slot"],
                     meta["seed"],meta["count"],meta["raw_peak"]))
                self._save_reading(db,cp,args)
                db.execute("INSERT INTO pending_slow VALUES(?,?,?,?,?,?,?,?,?,0)",
                    (*args,meta["soft_base_seed"],meta["soft_budget"],meta["soft_attempts"],meta["soft_best_rate"],"pending"))
                if meta.get("soft_assessment") is not None:self._write_assessment(db,args,meta["soft_assessment"])
                saved=db.execute(self._PENDING_META_SQL+
                    " WHERE p.owner=? AND p.generation=? AND p.sentence=? AND p.part=?",args).fetchone()
                out.append(dict(self._checkpoint_metadata(saved),soft_created=True))
        self._coverage_changed(r["checkpoint"]["scope"] for r in targets)
        elapsed=(time.perf_counter()-tick)*1000
        return [dict(x,encoded=False,reused_asset=True,encode_ms=0.,verify_ms=0.,
                     inserted_bytes=0,tx_ms=elapsed/max(1,len(out))) for x in out]

    @staticmethod
    def _soft_index_allowed(db,meta,asset):
        # Do not add another globally reusable asset for the same variant
        # slot if another book already established a live candidate.
        for kind,field in enumerate(("key","reuse_key")):
            key=meta[field]
            if not key:continue
            conflict=db.execute("""SELECT 1 FROM keys k WHERE k.kind=? AND k.key=? AND k.asset<>?
                 AND (EXISTS(SELECT 1 FROM refs r WHERE r.asset=k.asset)
                      OR EXISTS(SELECT 1 FROM pending_parts q WHERE q.asset=k.asset)) LIMIT 1""",
                 (kind,key,asset)).fetchone()
            if conflict:return False
        return True

    def advance_slow(self,requests,attempt_seed,*,pcm=None,rate=None,fast=False,assessment=None):
        """Commit one actual seed trial for specified exact soft rows.
        Reuse immutable asset verification and CAS only these pending refs
        and the attempt/best marker together. No published ref/key is changed.
        """
        if not requests:raise ValueError("empty slow retry")
        original=requests[0]["meta"]
        improve=pcm is not None and rate is not None and math.isfinite(float(rate)) and 0<float(rate)<original["soft_best_rate"]
        prepared=None
        if improve:
            if assessment is not None:self._assessment_json(assessment)
            first=requests[0]
            prepared=self._prepare_checkpoint(first["checkpoint"],first["ident"],
                original["key"],original["reuse_key"],original["variant_slot"],pcm,attempt_seed,
                replace_existing=True)
            self._encode_checkpoint_single(prepared)
        with self._tx() as db:
            current=[];active=[]
            for idx,req in enumerate(requests):
                cp=req["checkpoint"];ident=req["ident"];expected=req["meta"]
                args=(cp["owner"],cp["generation"],*ident)
                now=self._checkpoint_metadata(db.execute(self._PENDING_META_SQL+
                    " WHERE p.owner=? AND p.generation=? AND p.sentence=? AND p.part=?",args).fetchone())
                if now and now.get("manual_approved") and not now.get("soft_pending"):
                    # An explicit user accepted this exact original asset
                    # during GPU emission. Return its durable winner unchanged;
                    # no automatic attempt or keys for this occurrence.
                    if (now["asset_id"]!=expected["asset_id"] or
                        not self._same_pending(now,expected["key"],expected["reuse_key"],expected["variant_slot"])):
                        raise ValueError("manual acceptance identity mismatch")
                    current.append(now)
                    continue
                current.append(self._soft_check(db,req));active.append(idx)
            first_cp=requests[0]["checkpoint"]
            if active:
                lead=current[active[0]]
                if any(any(requests[k]["checkpoint"][f]!=first_cp[f] for f in ("config_key","rate","format","bitrate"))
                       or any(current[k][f]!=lead[f] for f in ("asset_id","reuse_key","variant_slot","soft_base_seed",
                                                           "soft_attempts","soft_budget","soft_best_rate")) for k in active):
                    raise ValueError("incompatible slow selection alias")
                base=lead["soft_base_seed"]
                next_seed=None if base is None else (int(base)+lead["soft_attempts"]+1)%(2**32)
                if attempt_seed!=next_seed:raise ValueError("slow retry seed/budget mismatch")
                if prepared is not None:self._insert_checkpoint_asset(db,prepared)
            else:improve=False
            results=[]
            for req,meta in zip(requests,current):
                if meta.get("manual_approved"):
                    results.append(meta);continue
                cp=req["checkpoint"];sentence,part=req["ident"]
                args=(cp["owner"],cp["generation"],sentence,part)
                attempts=meta["soft_attempts"]+1
                asset=meta["asset_id"]
                best=meta["soft_best_rate"]
                if improve:
                    asset=prepared["snap"]["id"];best=float(rate)
                    db.execute("UPDATE pending_parts SET asset=?,count=?,seed=?,raw_peak=? WHERE owner=? AND generation=? AND sentence=? AND part=?",
                               (asset,len(prepared["raw"]),attempt_seed,prepared["peak"],*args))
                    self._write_assessment(db,args,assessment)
                finished=attempts>=meta["soft_budget"] or (improve and fast)
                excluded=False
                if finished:
                    excluded=not self._soft_index_allowed(db,meta,asset)
                    if not excluded:
                        for kind,field in enumerate(("key","reuse_key")):
                            if meta[field]:db.execute("INSERT OR IGNORE INTO keys VALUES(?,?,?)",(kind,meta[field],asset))
                db.execute("UPDATE pending_slow SET attempts=?,best_rate=?,state=?,reuse_excluded=? WHERE owner=? AND generation=? AND sentence=? AND part=?",
                           (attempts,best,"final" if finished else "pending",int(excluded),*args))
                saved=db.execute(self._PENDING_META_SQL+" WHERE p.owner=? AND p.generation=? AND p.sentence=? AND p.part=?",args).fetchone()
                results.append(self._checkpoint_metadata(saved))
        self._coverage_changed(r["checkpoint"]["scope"] for r in requests)
        return results,improve

    def soft_counts(self,scopes):
        counts={}
        with closing(self._checkpoint_connection()) as db:
            for scope in dict.fromkeys(scopes):
                counts[scope]=int(db.execute("""SELECT count(*) FROM pending_chunks c
                    JOIN pending_slow s ON s.owner=c.owner AND s.generation=c.generation
                    WHERE c.scope=? AND s.state='pending'""",(scope,)).fetchone()[0])
        return counts

    def checkpoint_compose(self,checkpoint,parts,gain,count):
        recipe=dict(version=1,sample_rate=checkpoint["rate"],format=checkpoint["format"],
                    bitrate=checkpoint["bitrate"],gain=float(gain),count=_integer(count),parts=[dict(p) for p in parts])
        with closing(self._checkpoint_connection()) as db:
            self._validate(db,recipe)
            rows=db.execute("""SELECT p.asset,p.key,p.reuse_key,p.slot,p.count,s.state,s.reuse_excluded,
                             EXISTS(SELECT 1 FROM quality_approvals q WHERE q.owner=p.owner AND q.generation=p.generation
                               AND q.sentence=p.sentence AND q.part=p.part AND q.asset=p.asset) AS manual FROM pending_parts p
                             LEFT JOIN pending_slow s ON p.owner=s.owner AND p.generation=s.generation
                               AND p.sentence=s.sentence AND p.part=s.part
                             WHERE p.owner=? AND p.generation=? ORDER BY p.sentence,p.part""",
                            (checkpoint["owner"],checkpoint["generation"])).fetchall()
            expected=[(p["asset_id"],str(p.get("legacy_key",p["key"])),str(p.get("legacy_reuse_key",p.get("reuse_key")) or ""),
                       int(p.get("variant_slot",0)),int(p["count"])) for p in parts]
            if [tuple(r)[:5] for r in rows]!=expected:
                raise ValueError("ordered final recipe does not match durable occurrences")
            if any(r["state"]=="pending" for r in rows):
                raise ValueError("slow quality selection pending; do not publish this block")
            for row,part in zip(rows,recipe["parts"]):
                if row["reuse_excluded"] or row["manual"]:
                    part["legacy_key"]=part.get("legacy_key",part.get("key",""))
                    part["legacy_reuse_key"]=part.get("legacy_reuse_key",part.get("reuse_key",""))
                    part["key"]=part["reuse_key"]=""
                    part["reuse_excluded"]="manual_qc" if row["manual"] else "slow_existing_variant"
        return recipe

    def checkpoint_release(self,owner,generation):
        with self._tx() as db:
            count=db.execute("SELECT count(*) FROM pending_parts WHERE owner=? AND generation=?",(owner,generation)).fetchone()[0]
            scope=db.execute("SELECT scope FROM pending_chunks WHERE owner=? AND generation=?",(owner,generation)).fetchone()
            db.execute("DELETE FROM pending_chunks WHERE owner=? AND generation=?",(owner,generation))
        if scope is not None:self._coverage_changed((scope[0],))
        return count

    def checkpoint_scope(self,scope):
        with closing(self._checkpoint_connection()) as db:
            return [dict(r) for r in db.execute("""SELECT c.*,count(p.asset) AS refs
                FROM pending_chunks c JOIN pending_parts p ON c.owner=p.owner AND c.generation=p.generation
                WHERE c.scope=? GROUP BY c.owner,c.generation ORDER BY c.chapter,c.chunk""",(scope,))]

    def checkpoint_coverage_snapshot(self,scope,config_key,rate,fmt,bitrate,known_counts=None,force=False,*,audio_metadata=False):
        """One coherent read-only metadata snapshot; poll only changed
        generations. No audio BLOB is returned or decoded. A committed pending
        part acquired its verified immutable asset in the same transaction.
        """
        known_counts=known_counts or {}
        with closing(self._checkpoint_connection()) as db:
            db.execute("BEGIN")
            headers=[dict(row) for row in db.execute("""SELECT c.owner,c.generation,c.chapter,c.chunk,
                       c.group_hash,count(p.asset) AS refs,
                       sum(CASE WHEN s.state='pending' THEN 1 ELSE 0 END) AS soft_refs
                       FROM pending_chunks c JOIN pending_parts p ON c.owner=p.owner AND c.generation=p.generation
                       LEFT JOIN pending_slow s ON p.owner=s.owner AND p.generation=s.generation
                           AND p.sentence=s.sentence AND p.part=s.part
                       WHERE c.scope=? AND c.config_key=? AND c.rate=? AND c.format=? AND c.bitrate=?
                       GROUP BY c.owner,c.generation""",(scope,config_key,rate,fmt,bitrate))]
            changed=[(h["owner"],h["generation"]) for h in headers if force or
                     known_counts.get((h["owner"],h["generation"]))!=(h["refs"],h["soft_refs"])]
            refs={key:[] for key in changed}
            for first in range(0,len(changed),300):
                subset=changed[first:first+300]
                placeholders=",".join("(?,?)" for _ in subset)
                extra=",p.asset,round(1.0*pack.bytes*a.count/pack.count) AS logical_bytes" if audio_metadata else ""
                query=f"""WITH wanted(owner,generation) AS (VALUES {placeholders})
                    SELECT p.owner,p.generation,p.sentence,p.part,p.key,p.reuse_key,p.slot,p.count{extra},
                           CASE WHEN s.state='pending' THEN 1 ELSE 0 END AS soft_pending
                    FROM wanted w JOIN pending_parts p ON w.owner=p.owner AND w.generation=p.generation
                    JOIN assets a ON p.asset=a.id JOIN packs pack ON a.pack=pack.id
                    LEFT JOIN pending_slow s ON p.owner=s.owner AND p.generation=s.generation
                         AND p.sentence=s.sentence AND p.part=s.part
                    WHERE p.count>0 AND p.count=a.count AND a.start>=0
                    AND a.start+a.count<=pack.count AND pack.bytes>0
                    AND pack.rate=? AND pack.format=? AND pack.bitrate=?"""
                args=tuple(x for pair in subset for x in pair)+(rate,fmt,bitrate)
                for row in db.execute(query,args):
                    refs[(row["owner"],row["generation"])].append(dict(row))
            return headers,refs

    def checkpoint_coverage_exact_snapshot(self,scope,config_key,rate,fmt,bitrate,known_tokens=None):
        """Exact *metadata-only* per-generation change detection for chapter progress.

        The older count+soft-count fingerprint misses same-cardinality edits and
        therefore needed a periodic full Python re-match. Build an unambiguous,
        ordered content token in SQLite instead. Only changed generations cross
        into Python row matching; ordinary external SQLite commits (including
        deletes/replacements) are visible immediately in this single snapshot.
        No schema change, BLOB read, Python UDF, or long-lived read transaction.
        The separately used audio_metadata inventory path is unchanged.
        """
        known_tokens=known_tokens or {}
        with closing(self._checkpoint_connection()) as db:
            db.execute("BEGIN")
            # The correlated, explicitly ordered inner query is intentional:
            # works on SQLite versions before aggregate ORDER BY was added.
            # JSON escapes literal U+001F, so group_concat's separator is never
            # ambiguous, even for unusual strings, quotes or NULL values. Asset
            # identity is part of the token (but not coverage's text matching).
            sql="""SELECT c.owner,c.generation,c.chapter,c.chunk,c.group_hash,
                       coalesce((SELECT group_concat(row_token,char(31)) FROM (
                         SELECT json_array(p.sentence,p.part,
                           CASE WHEN typeof(p.key)='text' THEN p.key ELSE NULL END,
                           CASE WHEN typeof(p.reuse_key)='text' THEN p.reuse_key ELSE NULL END,
                           p.slot,p.count,CASE WHEN s.state='pending' THEN 1 ELSE 0 END,
                           typeof(p.asset),CASE WHEN typeof(p.asset)='text' THEN p.asset ELSE hex(p.asset) END
                         ) AS row_token
                         FROM pending_parts p JOIN assets a ON p.asset=a.id
                         JOIN packs pack ON a.pack=pack.id
                         LEFT JOIN pending_slow s ON p.owner=s.owner AND p.generation=s.generation
                           AND p.sentence=s.sentence AND p.part=s.part
                         WHERE p.owner=c.owner AND p.generation=c.generation
                           AND p.count>0 AND p.count=a.count AND a.start>=0
                           AND a.start+a.count<=pack.count AND pack.bytes>0
                           AND pack.rate=c.rate AND pack.format=c.format AND pack.bitrate=c.bitrate
                         ORDER BY p.sentence,p.part
                       )), '') AS row_tokens
                       FROM pending_chunks c WHERE c.scope=? AND c.config_key=? AND c.rate=?
                         AND c.format=? AND c.bitrate=?
                       ORDER BY c.chapter,c.chunk,c.owner,c.generation"""
            headers=[dict(row) for row in db.execute(sql,(scope,config_key,rate,fmt,bitrate))]
        # Do not retain a read transaction while interpreting the changed rows.
        changed={}
        fields=("sentence","part","key","reuse_key","slot","count","soft_pending")
        for h in headers:
            ident=h["owner"],h["generation"]
            encoded=h.pop("row_tokens")
            signature=(h["chapter"],h["chunk"],h["group_hash"],encoded)
            h["coverage_token"]=signature
            if known_tokens.get(ident)==signature:
                continue
            # The exact serialized metadata is the change token; never hash
            # only cardinality or trust in-process revisions for external IO.
            values=json.loads("["+encoded.replace(chr(31),",")+"]") if encoded else []
            changed[ident]=[dict(zip(fields,value[:len(fields)]),owner=ident[0],generation=ident[1])
                            for value in values]
        return headers,changed

    def import_legacy(self, manifest, source_path, *, allow_unkeyed_full=False):
        """Stage the original compressed bitstream unchanged, with exact slice refs.

        Source is read only. This is a lossless container migration, not a
        re-encoding or an attempt to reconstruct missing audio.
        """
        path = Path(source_path).resolve()
        before = path.stat()
        blob = path.read_bytes()
        rate = _integer(manifest["sample_rate"])
        fmt = str(manifest.get("format") or path.suffix.lstrip(".")).lower()
        fmt = "opus" if fmt in ("ogg", "oga", "opus") else fmt
        if fmt not in ("wav", "flac", "opus") or rate <= 0 or len(blob) != _integer(manifest["bytes"]):
            raise ValueError("legacy format/size/rate mismatch")
        bitrate = (int(manifest.get("bitrate") or audio.DEFAULT_BITRATE[fmt])
                   if fmt == "opus" else 0)
        if bitrate < 0:
            raise ValueError("invalid legacy bitrate")
        # Actual count is decoded once, without assuming rounded ms is exact.
        with tempfile.TemporaryDirectory(dir=self.root) as td:
            tmp = Path(td) / ("native." + audio.FORMAT_EXT[fmt])
            tmp.write_bytes(blob)
            if fmt == "opus":
                tmp = audio.transcode_to_wav(tmp, Path(td) / "decoded.wav", rate)
            pcm, actual_rate = audio.load_wav(tmp)
        if actual_rate != rate or not len(pcm) or pcm.ndim != 1 or not np.isfinite(pcm).all():
            raise ValueError("invalid native PCM rate/count")
        count = len(pcm)
        if "duration_ms" in manifest and abs(int(manifest["duration_ms"]) - round(count * 1000 / rate)) > 2:
            raise ValueError("native decoded duration disagrees with manifest")
        after = path.stat()
        if (before.st_size,before.st_mtime_ns) != (after.st_size,after.st_mtime_ns):
            raise ValueError("legacy source changed while reading")
        if not manifest.get("reusable_parts"):
            raise ValueError("legacy reusable parts missing")
        rows = []
        end = 0
        pack_id = _digest(blob)
        token = uuid.uuid4().hex

        def append(start, n, part=None):
            part = part or {}
            rows.append(dict(start=start, count=n,
                asset_id=_digest(f"native:{pack_id}:{start}:{n}".encode()),
                key=str(part.get("key") or ""), reuse_key=str(part.get("reuse_key") or ""),
                variant_slot=int(part.get("variant_slot", 0))))

        for part in manifest["reusable_parts"]:
            start, n = _integer(part["start"]), _integer(part["count"])
            unkeyed_native=(allow_unkeyed_full and len(manifest["reusable_parts"])==1 and start==0 and n==count)
            if (not part.get("key") and not unkeyed_native) or start < end or n <= 0 or start+n > count:
                raise ValueError("invalid legacy part range/key")
            if start > end:
                append(end, start-end)
            append(start, n, part)
            end = start+n
        if end < count:
            append(end, count-end)

        with self._tx() as db:
            prior = db.execute("SELECT rate,count,format,bytes FROM packs WHERE id=?", (pack_id,)).fetchone()
            if prior is not None and tuple(prior) != (rate,count,fmt,len(blob)):
                raise ValueError("native blob already indexed with other sample geometry")
            db.execute("INSERT OR IGNORE INTO packs VALUES(?,?,?,?,?,?,?)",
                       (pack_id,sqlite3.Binary(blob),rate,count,fmt,bitrate,len(blob)))
            for row in rows:
                start,n = row["start"],row["count"]
                piece = pcm[start:start+n]
                raw = _hash_pcm(piece)
                db.execute("INSERT OR IGNORE INTO assets VALUES(?,?,?,?,?,?,?)",
                           (row["asset_id"],pack_id,start,n,raw,raw,_partial_hash(piece)))
                db.execute("INSERT OR IGNORE INTO staged VALUES(?,?)",(token,row["asset_id"]))
        return dict(version=1,sample_rate=rate,count=count,gain=1.0,format=fmt,
                    bitrate=bitrate,stage=token,native_blob=pack_id,parts=rows)

    def read_native(self, recipe, fmt):
        """Return exact native bytes only for a verified complete original recipe."""
        fmt = str(fmt).lower()
        if fmt in ("ogg","oga"):
            fmt = "opus"
        if not recipe.get("native_blob") or fmt != recipe.get("format"):
            return None
        with self._tx() as db:
            self._validate(db,recipe)
            pack = db.execute("SELECT * FROM packs WHERE id=?", (str(recipe["native_blob"]),)).fetchone()
            if pack is None or pack["format"] != fmt or pack["rate"] != recipe["sample_rate"] or pack["count"] != recipe["count"] or float(recipe["gain"]) != 1.0:
                raise ValueError("invalid native recipe geometry")
            end = 0
            for part in recipe["parts"]:
                row = db.execute("SELECT pack,start,count FROM assets WHERE id=?", (part["asset_id"],)).fetchone()
                if (row is None or row["pack"] != pack["id"] or row["start"] != end
                        or part["start"] != end or row["count"] != part["count"]):
                    raise ValueError("native recipe is not an unchanged full source")
                end += row["count"]
            if end != pack["count"]:
                raise ValueError("native recipe has missing source samples")
            blob = pack["blob"]
            if len(blob) != pack["bytes"] or _digest(blob) != pack["id"]:
                raise ValueError("native blob corrupted")
            return blob

    def _validate(self, db, recipe):
        if recipe.get("version") != 1:
            raise ValueError("unsupported pool recipe version")
        rate = _integer(recipe["sample_rate"])
        gain = float(recipe["gain"])
        if rate <= 0 or not math.isfinite(gain) or gain < 0:
            raise ValueError("invalid recipe gain or sample rate")
        count = 0
        for row in recipe["parts"]:
            n = _integer(row["count"])
            if _integer(row["start"]) < count or n <= 0:
                raise ValueError("invalid recipe offsets")
            asset = db.execute("""SELECT a.count,p.rate FROM assets a JOIN packs p ON a.pack=p.id
                                  WHERE a.id=?""", (row["asset_id"],)).fetchone()
            if asset is None or tuple(asset) != (n, rate):
                raise ValueError("invalid recipe asset")
            count = _integer(row["start"]) + n
        if count > _integer(recipe["count"]) or count <= 0:
            raise ValueError("invalid recipe sample count")

    def validate(self, recipe):
        """Check recipe structure and paths without encoding/decoding."""
        try:
            with closing(sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
                db.execute("BEGIN")
                self._validate(db, recipe)
                for row in recipe["parts"]:
                    pack = db.execute("""SELECT length(p.blob),p.bytes,a.start,a.count,p.count
                        FROM assets a JOIN packs p ON p.id=a.pack WHERE a.id=?""",
                                      (row["asset_id"],)).fetchone()
                    if (pack is None or pack[2] < 0 or pack[2] + pack[3] > pack[4]
                            or pack[0] != pack[1]):
                        return False
            return True
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
            return False

    def validate_manifests(self, manifests, *, payload_metadata=False):
        """Bulk metadata-only equivalent to has_owner + validate.

        Each invocation holds one bounded read snapshot, no waveform/BLOB
        retrieval or decode. SQL IN/VALUES blocks are bounded below SQLite's
        variable limit; missing/corrupt recipe rows remain independently false.
        Optional payload metadata shares this exact geometry query (pack ID,
        encoded bytes, whole-pack flag); default callers retain boolean list.
        """
        if not 1 <= len(manifests) <= 128:
            raise ValueError("validate_manifests requires 1–128 manifests")
        prepared={}
        for i,m in enumerate(manifests):
            try:
                recipe=m["pool"]
                if recipe.get("version")!=1:continue
                rate=_integer(recipe["sample_rate"]);gain=float(recipe["gain"])
                if rate<=0 or not math.isfinite(gain) or gain<0:continue
                count=0;parts=[]
                for row in recipe["parts"]:
                    n=_integer(row["count"]);start=_integer(row["start"]);asset=row["asset_id"]
                    if start<count or n<=0 or not isinstance(asset,str):
                        raise ValueError("invalid recipe offsets/asset")
                    count=start+n;parts.append((asset,n))
                if not 0<count<=_integer(recipe["count"]):continue
                prepared[i]=(str(m["pool_owner"]),str(m["pool_generation"]),rate,parts)
            except (KeyError,TypeError,ValueError,OverflowError):continue
        results=[False]*len(manifests);payload={}
        if not prepared:return (results,payload) if payload_metadata else results
        owners=list(dict.fromkeys((o,g) for o,g,*_ in prepared.values()))
        assets=list(dict.fromkeys(a for _,_,_,parts in prepared.values() for a,_ in parts))
        try:
            with closing(sqlite3.connect(self.db_path.as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
                db.execute("BEGIN")
                found=set();geometry={}
                for start in range(0,len(owners),128):
                    block=owners[start:start+128]
                    vals=",".join("(?,?)" for _ in block)
                    found.update(tuple(r) for r in db.execute(
                        "WITH wanted(owner,generation) AS (VALUES "+vals+") "
                        "SELECT w.owner,w.generation FROM wanted w WHERE EXISTS "
                        "(SELECT 1 FROM refs r WHERE r.owner=w.owner AND r.generation=w.generation)",
                        [x for pair in block for x in pair]))
                for start in range(0,len(assets),400):
                    block=assets[start:start+400]
                    vals=",".join("?" for _ in block)
                    # SQLite length(BLOB) uses stored length; no BLOB returned.
                    for r in db.execute("SELECT a.id,a.count,p.rate,length(p.blob),p.bytes,a.start,p.count"+(",a.pack" if payload_metadata else "")+
                                        " FROM assets a JOIN packs p ON a.pack=p.id WHERE a.id IN ("+vals+")",block):
                        if r[3]==r[4] and r[5]>=0 and r[5]+r[1]<=r[6]:
                            geometry[r[0]]=(r[1],r[2])
                            if payload_metadata:payload[r[0]]=(r[7],r[4],r[5]==0 and r[1]==r[6])
                for i,(owner,generation,rate,parts) in prepared.items():
                    results[i]=(owner,generation) in found and all(geometry.get(a)==(n,rate) for a,n in parts)
            return (results,payload) if payload_metadata else results
        except (OSError,ValueError,TypeError,sqlite3.Error):
            failed=[False]*len(manifests)
            return (failed,{}) if payload_metadata else failed

    def publish(self, owner, generation, recipe, *, max_key_assets=None):
        """Pin every occurrence in this generation, consume the staging pin.

        Existing generations stay pinned until caller confirms manifest swap
        succeeded and explicitly releases older ones.
        """
        owner, generation = str(owner), str(generation)
        with self._tx() as db:
            self._validate(db, recipe)
            existing = list(db.execute("SELECT position,asset FROM refs WHERE owner=? AND generation=? ORDER BY position",
                                       (owner, generation)))
            expected = [(i, r["asset_id"]) for i, r in enumerate(recipe["parts"])]
            if existing and [tuple(x) for x in existing] != expected:
                raise ValueError("generation already exists with different assets")
            for i, row in enumerate(recipe["parts"]):
                # Migrated old occurrences are all preserved; only their
                # reusable key eligibility is capped (never shorten audio or
                # evict another book's established assets). Attribute checks
                # and publication share this SQL transaction.
                if max_key_assets is not None:
                    cap=max(1,min(4,int(max_key_assets)))
                    blocked=int(row.get("variant_slot",0))>=cap
                    for kind,field in enumerate(("key","reuse_key")):
                        if not row.get(field):continue
                        candidates={str(r[0]) for r in db.execute(
                            """SELECT k.asset FROM keys k WHERE k.kind=? AND k.key=?
                               AND (EXISTS (SELECT 1 FROM refs r WHERE r.asset=k.asset)
                                 OR EXISTS (SELECT 1 FROM pending_parts q WHERE q.asset=k.asset))""",
                            (kind,row[field]))}
                        if row["asset_id"] not in candidates and len(candidates)>=cap:blocked=True
                    if blocked:
                        row["legacy_key"]=row.get("key","")
                        row["legacy_reuse_key"]=row.get("reuse_key","")
                        row["key"]=row["reuse_key"]=""
                        row["reuse_excluded"]="migration_variant_cap"
                db.execute("INSERT OR IGNORE INTO refs VALUES(?,?,?,?)",
                           (owner, generation, i, row["asset_id"]))
                for kind, field in enumerate(("key", "reuse_key")):
                    if row.get(field):
                        db.execute("INSERT OR IGNORE INTO keys VALUES(?,?,?)",
                                   (kind, row[field], row["asset_id"]))
            db.execute("DELETE FROM staged WHERE token=?", (str(recipe.get("stage", "")),))

    def has_owner(self, owner, generation):
        """Read-only check that a published owner generation has occurrences."""
        try:
            with closing(sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
                return db.execute("SELECT 1 FROM refs WHERE owner=? AND generation=? LIMIT 1",
                                  (str(owner), str(generation))).fetchone() is not None
        except sqlite3.Error:
            return False

    def discard(self, recipe):
        with self._tx() as db:
            db.execute("DELETE FROM staged WHERE token=?", (str(recipe.get("stage", "")),))

    def release(self, owner, generation=None):
        with self._tx() as db:
            if generation is None:
                return db.execute("DELETE FROM refs WHERE owner=?", (str(owner),)).rowcount
            return db.execute("DELETE FROM refs WHERE owner=? AND generation=?",
                              (str(owner), str(generation))).rowcount

    def read(self, recipe, *, portable=False):
        with closing(self._checkpoint_connection()) as db:
            db.execute("BEGIN")
            self._validate(db, recipe)
            cache = {}
            output = np.zeros(recipe["count"], dtype=np.float32)
            for row in recipe["parts"]:
                start, count = row["start"], row["count"]
                output[start:start+count] = self._read_asset(db, row["asset_id"], cache, portable=portable)[0]
            return output * np.float32(recipe["gain"])

    def lookup(self, requests, rate, semantic=False, *, fmt=None, bitrate=None):
        """Read validated immutable records using a read-only BLOB snapshot."""
        result={}
        with closing(self._checkpoint_connection()) as db:
            for index,_,key in requests:
                hits=db.execute("""SELECT k.asset FROM keys k JOIN assets a ON a.id=k.asset
                    JOIN packs p ON p.id=a.pack WHERE k.kind=? AND k.key=? AND p.rate=?
                    AND (? IS NULL OR p.format=?) AND (? IS NULL OR p.bitrate=?)
                    AND (EXISTS (SELECT 1 FROM refs r WHERE r.asset=k.asset)
                         OR EXISTS (SELECT 1 FROM pending_parts q WHERE q.asset=k.asset))
                    ORDER BY k.asset LIMIT 8""",(int(semantic),key,int(rate),fmt,fmt,bitrate,bitrate)).fetchall()
                snapshots=[self._snapshot_asset(db,r["asset"]) for r in hits]
                for snap in snapshots:
                    if snap is None:continue
                    try:
                        result[index]=self._verify_snapshot(snap)
                        break
                    except (OSError,ValueError,RuntimeError):continue
        return result

    @staticmethod
    def _collectable(db):
        return list(db.execute("""SELECT p.id,p.bytes FROM packs p WHERE NOT EXISTS (
            SELECT 1 FROM assets a WHERE a.pack=p.id AND
                (EXISTS (SELECT 1 FROM refs r WHERE r.asset=a.id)
                 OR EXISTS (SELECT 1 FROM staged s WHERE s.asset=a.id)
                 OR EXISTS (SELECT 1 FROM pending_parts q WHERE q.asset=a.id)))"""))

    def stats(self):
        """Read a coherent WAL snapshot without competing for the writer lock."""
        with closing(sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            reclaim = self._collectable(db)
            scalar = lambda sql: db.execute(sql).fetchone()[0]
            logical = int(round(scalar("""SELECT coalesce(sum(1.0 * p.bytes * a.count / p.count),0) FROM refs r
                         JOIN assets a ON a.id=r.asset JOIN packs p ON p.id=a.pack""")))
            referenced = scalar("""SELECT coalesce(sum(p.bytes),0) FROM packs p
                         WHERE EXISTS (SELECT 1 FROM assets a JOIN refs r ON r.asset=a.id
                                       WHERE a.pack=p.id)""")
            unique = scalar("SELECT coalesce(sum(bytes),0) FROM packs")
            reclaimable_assets = scalar("""SELECT count(*) FROM assets a
                              WHERE NOT EXISTS (SELECT 1 FROM refs r WHERE r.asset=a.id)
                                AND NOT EXISTS (SELECT 1 FROM staged s WHERE s.asset=a.id)
                                AND NOT EXISTS (SELECT 1 FROM pending_parts q WHERE q.asset=a.id)""")
            physical = 0
            for path in (self.db_path, Path(str(self.db_path) + "-wal")):
                try:
                    physical += path.stat().st_size
                except FileNotFoundError:
                    pass
            return dict(packs=scalar("SELECT count(*) FROM packs"),
                        bytes=unique, unique_blob_bytes=unique,
                        logical_reference_bytes=logical, unique_referenced_bytes=referenced,
                        saved_reference_bytes=max(0, logical-referenced),
                        db_physical_bytes=physical,
                        assets=scalar("SELECT count(*) FROM assets"),
                        references=scalar("SELECT count(*) FROM refs"),
                        staged=scalar("SELECT count(*) FROM staged"),
                        pending_chunks=scalar("SELECT count(*) FROM pending_chunks"),
                        pending_refs=scalar("SELECT count(*) FROM pending_parts"),
                        pending_soft_refs=scalar("SELECT count(*) FROM pending_slow WHERE state='pending'"),
                        pending_unique_bytes=scalar("""SELECT coalesce(sum(p.bytes),0) FROM packs p WHERE EXISTS
                              (SELECT 1 FROM assets a JOIN pending_parts q ON q.asset=a.id WHERE a.pack=p.id)"""),
                        pending_only_bytes=scalar("""SELECT coalesce(sum(p.bytes),0) FROM packs p WHERE EXISTS
                              (SELECT 1 FROM assets a JOIN pending_parts q ON q.asset=a.id WHERE a.pack=p.id)
                              AND NOT EXISTS (SELECT 1 FROM assets a JOIN refs r ON r.asset=a.id WHERE a.pack=p.id)"""),
                        pending_logical_bytes=int(round(scalar("""SELECT coalesce(sum(1.0*p.bytes*a.count/p.count),0)
                              FROM pending_parts q JOIN assets a ON a.id=q.asset JOIN packs p ON p.id=a.pack"""))),
                        reclaimable_packs=len(reclaim), reclaimable_assets=reclaimable_assets,
                        reclaimable_bytes=sum(r["bytes"] for r in reclaim))

    def gc(self, dry_run=True):
        """Only unreferenced/unstaged assets can be removed, transactionally.

        BLOBs live in SQLite rather than one file per sentence. Incremental
        vacuum releases free database pages after deletion; WAL checkpoint may
        be deferred by other readers. Logical bytes and disk bytes differ.
        """
        with self._tx() as db:
            rows = self._collectable(db)
            removable = """NOT EXISTS (SELECT 1 FROM refs r WHERE r.asset=assets.id)
                           AND NOT EXISTS (SELECT 1 FROM staged s WHERE s.asset=assets.id)
                           AND NOT EXISTS (SELECT 1 FROM pending_parts q WHERE q.asset=assets.id)"""
            assets = db.execute("SELECT count(*) FROM assets WHERE " + removable).fetchone()[0]
            report = dict(dry_run=bool(dry_run), packs=len(rows), assets=assets,
                          bytes=sum(r["bytes"] for r in rows))
            if not dry_run:
                db.execute("DELETE FROM assets WHERE " + removable)
                db.execute("DELETE FROM packs WHERE NOT EXISTS (SELECT 1 FROM assets a WHERE a.pack=packs.id)")
        if not dry_run:
            with closing(sqlite3.connect(self.db_path, timeout=120)) as db, db:
                db.execute("PRAGMA incremental_vacuum")
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        return report

def materialize_manifest(manifest, dest, root, fmt="wav", bitrate=None, *, pool=None):
    """Materialize a shared manifest to an explicit disposable/export path."""
    if manifest.get("storage_kind") not in ("pool_manifest_v1", "asset_pool"):
        raise ValueError("not a shared asset pool manifest")
    recipe = manifest.get("pool") or manifest.get("recipe") or manifest.get("asset_recipe")
    if not isinstance(recipe, dict) or not AssetPool.exists(root):
        raise ValueError("shared pool recipe/database missing")
    pool = pool or AssetPool(root)
    native = pool.read_native(recipe, fmt) if bitrate is None or int(bitrate) == int(recipe.get("bitrate",0)) else None
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as td:
        tmp = Path(td) / dest.name
        if native is not None:
            tmp.write_bytes(native)
        else:
            pcm = pool.read(recipe, portable=manifest.get("portable_pool_transfer")==1)
            audio.save_encoded(tmp, pcm, int(recipe["sample_rate"]), fmt, bitrate)
        os.replace(tmp, dest)
    return dest
