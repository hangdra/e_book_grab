"""Local SenseVoice checks of published, independently addressed speech parts."""
import json
import logging
import os
import re
import threading
import time
import unicodedata
import uuid
from collections import deque
from contextlib import ExitStack, closing
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path

import numpy as np

from ..platform import audio, paths
from . import identity, pool_corpus, quality_issues, quality_regen as regen, quality_review, review_coord

log = logging.getLogger(__name__)
_asr_lock = threading.Lock()
_lock = threading.Condition()
_queue = deque()
_initial = dict(running=False, paused=False, counting=False, total=0, checked=0, cached=0,
                failed=0, skipped=0, errors=0, error="", timed=0, seconds=0.0)
_state = _initial.copy()


def pause(value):
    with _lock:
        if not _state["running"]:
            raise ValueError("当前没有检测任务")
        _state["paused"] = value
        _lock.notify_all()
    return status()


def _checkpoint():
    with _lock:
        _lock.wait_for(lambda: not _state["paused"])


def model_dir():
    return Path(os.getenv("SENSEVOICE_MODEL_DIR") or
                paths.models_dir() / "sensevoice-zh-en-ja-ko-yue-2024-07-17-int8")


def unavailable():
    if find_spec("sherpa_onnx") is None:
        return "缺少 sherpa-onnx，请在合成环境安装 synthesis/requirements.txt 中的识别依赖"
    for name in ("model.int8.onnx", "tokens.txt"):
        if not (model_dir() / name).is_file():
            return f"缺少模型文件 {model_dir() / name}"
    return ""


@lru_cache(maxsize=1)
def _model(folder):
    import sherpa_onnx
    return sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(folder / "model.int8.onnx"), tokens=str(folder / "tokens.txt"),
        language="zh", use_itn=True, num_threads=2, provider="cpu")


def recognize(pcm, rate):
    with _asr_lock:
        model = _model(model_dir())
        stream = model.create_stream()
        stream.accept_waveform(int(rate), np.ascontiguousarray(pcm, dtype=np.float32))
        model.decode_stream(stream)
        return stream.result.text.strip()


_ASR_BATCH=8


def recognize_many(clips):
    """Bound CPU recognition memory and isolate a failed multi-stream decode."""
    results={}
    for start in range(0,len(clips),_ASR_BATCH):
        batch=clips[start:start+_ASR_BATCH]
        if len(batch)>1:
            try:
                with _asr_lock:
                    model=_model(model_dir())
                    streams=[]
                    for _,pcm,rate in batch:
                        stream=model.create_stream()
                        stream.accept_waveform(int(rate),np.ascontiguousarray(pcm,dtype=np.float32))
                        streams.append(stream)
                    model.decode_streams(streams)
                    texts=[stream.result.text.strip() for stream in streams]
                results.update((row[0],text) for row,text in zip(batch,texts,strict=True))
                continue
            except Exception:
                log.debug("SenseVoice 多流识别失败，逐条隔离",exc_info=True)
        for i,pcm,rate in batch:
            try:results[i]=recognize(pcm,rate)
            except Exception as exc:results[i]=exc
    return results


# Additional narration codes supplement, never replace, dictionary readings.
_NARRATION_READINGS = {
    char: syllable
    for syllable, chars in (
        ("ta1", "他她它牠祂"),
        ("liang2", "梁良"),
        ("xiao1", "萧蕭霄"),
        ("liu4", "六"),
        ("shi4", "是事市式试世視视室示"),
        ("li4", "立力利例历歷厉厲"),
        ("yan2", "颜顏言岩严嚴炎研"),
    )
    for char in chars
}


@lru_cache(maxsize=16384)
def _reading(char):
    if not unicodedata.name(char, "").startswith("CJK UNIFIED IDEOGRAPH-"):
        return frozenset()
    from pypinyin import Style, pinyin
    result = pinyin(char, style=Style.TONE3, heteronym=True, neutral_tone_with_five=True,
                    errors="ignore")
    codes = set(result[0]) if result else set()
    if char in _NARRATION_READINGS:
        codes.add(_NARRATION_READINGS[char])
    return frozenset(codes)


def _optional_er(s,i):
    # A suffix must attach to a preceding character within the same phrase.
    return (s[i] in "儿兒" and i>0 and unicodedata.name(s[i-1],"").startswith("CJK UNIFIED IDEOGRAPH-")
            and s[i-1] not in "女男孤婴嬰幼胎育患宠寵孙孫侄"
            and s[i+1:i+2] not in set("子童女科媳孙孫时時歌戏戲茶"))


_DIGITS = "零一二三四五六七八九"
_NUMBER = re.compile(r"[0-9]+(?:\.[0-9]+)?")


def _number_words(digits):
    if len(digits)>16 or digits.startswith("0"):
        return "".join(_DIGITS[int(d)] for d in digits)
    out=[]
    zero=False
    for i,d in enumerate(digits):
        place=len(digits)-i-1
        if d=="0":
            zero=True
        else:
            if zero:
                out.append("零")
            if not (place%4==1 and d=="1" and not out):
                out.append(_DIGITS[int(d)])
            out.append(("", "十", "百", "千")[place%4])
            zero=False
        if place and place%4==0 and any(x!="0" for x in digits[max(0,i-3):i+1]):
            out.append(("", "万", "亿", "万亿")[place//4])
    return "".join(out)


def _numbers(s,other,spans=None):
    text=unicodedata.normalize("NFKC",s).casefold()
    def expand(m):
        number,point,fraction=m[0].partition(".")
        words=_number_words(number)
        if len(number)==4 and text[m.end():].startswith("年"):
            year="".join(_DIGITS[int(d)] for d in number)
            if year+"年" in other.replace("〇","零"):
                words=year
        if point:
            words+="点"+"".join(_DIGITS[int(d)] for d in fraction)
        if spans is not None and len(text)==len(s):
            spans.append((m.start(),m.end(),words))
        return words
    text=_NUMBER.sub(expand,text)
    return re.sub(r"[两兩](?=[百千万亿])","二",text.replace("〇","零"))


def matches(expected, heard):
    a = _numbers(expected,heard)
    b = "".join(c for c in _numbers(heard,expected) if c.isalnum())
    if not b:
        return False
    # Keep both alignments when an optional suffix could match the next syllable.
    positions = {0}
    for i,x in enumerate(a):
        if not x.isalnum():
            continue
        following = positions.copy() if _optional_er(a,i) else set()
        for j in positions:
            if j<len(b) and (x==b[j] or not _reading(x).isdisjoint(_reading(b[j]))):
                following.add(j+1)
        if not following:
            return False
        positions = following
    return len(b) in positions


def catalog(lib):
    result = []
    books = dict(lib._load_index().get("books") or {})
    aliases = {}
    for book in books:
        aliases.setdefault(lib._book_dir_key(book), []).append(book)
    for ids in aliases.values():
        book = lib._preferred_book_id(ids) if len(ids) > 1 else ids[0]
        info = books[book]
        for variant, voice in (lib._load_voices(book, migrate=False).get("voices") or {}).items():
            result.append(dict(book=book, name=info.get("name") or book, variant=variant,
                               voice=voice.get("voice_name") or variant, speed=voice.get("speed", 1)))
    return result


def _token(book, revision, variant, ch, idx, n, asset, text):
    return quality_review._digest(["sense-v1", book, revision, variant, ch, idx, n, asset, text])


def mark_replaced(db, row, asset):
    detail = json.loads(row["detail"])
    token = _token(row["book"], detail["book_revision"], row["variant"], row["chapter"],
                   detail["sentence_index"], row["part"], asset, detail["text"])
    if token != row["token"] and db.execute("SELECT 1 FROM sense_checks WHERE token=?", (token,)).fetchone():
        # A concurrent scan may already have checked the new, published asset.
        # Keep its verdict and the original token's history on the old asset.
        return db.execute("UPDATE sense_checks SET status='replaced' WHERE token=? AND asset=?",
                          (row["token"], row["asset"])).rowcount
    return db.execute("""UPDATE sense_checks SET token=?,asset=?,status='replaced',heard='',detail='{}'
                         WHERE token=? AND asset=? AND status='suspect'""",
                      (token, asset, row["token"], row["asset"])).rowcount


def _plan(lib, book, variant, chapter=None, chunk=None):
    """Count cached parts now and retain only outstanding positions per published chunk."""
    lib.validate_id(book)
    lib.validate_variant(variant)
    meta = lib._read_book(book)
    entry = lib._load_voices(book, migrate=False)["voices"].get(variant)
    if not meta or not entry:
        raise ValueError("书籍或音色已变更，请刷新")
    size = lib._entry_chunk_sentences(entry, meta)
    revision = meta.get("md5") or identity.book_md5(meta["chapters"])
    pool = pool_corpus.get_pool()
    if not pool:
        raise ValueError("尚无共享池语料")
    chapters = meta["chapters"]
    for key in ([str(chapter)] if chapter is not None else chapters):
        ch, data = int(key), chapters[key]
        lines = data["sentences"]
        chapter_hash = identity.chapter_md5(lines)
        for k in ([chunk] if chunk is not None else range((len(lines) + size - 1) // size)):
            _checkpoint()
            path = lib.chunk_manifest_path(book, variant, ch, k)
            m = pool_corpus.read_manifest(path)
            if not m:
                if path.exists():
                    _state["skipped"] += 1
                continue
            if (not pool_corpus.is_virtual(m) or m.get("pool_owner") != pool_corpus.owner(path)
                    or m.get("hash") != lib._hash_sentences(lines[k*size:(k+1)*size])
                    or len(m["pool"]["parts"]) != len(m["segments"])):
                _state["skipped"] += 1
                continue
            missing = []
            with closing(pool._checkpoint_connection()) as db:
                for i, (seg, part) in enumerate(zip(m["segments"], m["pool"]["parts"])):
                    _checkpoint()
                    idx, n = seg["index"], seg["part_index"]
                    text = seg.get("n_text") or seg.get("text") or lines[idx]
                    token = _token(book, revision, variant, ch, idx, n, part["asset_id"], text)
                    if not _checked(db,token):
                        missing.append(i)
            count = len(m["segments"])
            with _lock:
                _state["total"] += count
                _state["cached"] += count - len(missing)
                _state["checked"] += count - len(missing)
            if missing:
                yield (book, variant, ch, k, revision, chapter_hash, size, m["pool_generation"], missing)


def _checked(db,token):
    # Older scans stored only a transcript verdict. Preserve manual decisions
    # and replacement jobs, but refresh untouched results once.
    return db.execute("""SELECT 1 FROM sense_checks s WHERE token=? AND
        (status NOT IN ('pass','suspect') OR json_type(detail,'$.qc_issue') IS NOT NULL
         OR EXISTS(SELECT 1 FROM quality_regenerations r WHERE r.token=s.token))""",(token,)).fetchone()


def _check_chunk(lib, book, variant, ch, k, revision, chapter_hash, size, generation, missing):
    _checkpoint()
    pool = pool_corpus.get_pool()
    meta = lib._read_book(book)
    m = pool_corpus.read_manifest(lib.chunk_manifest_path(book, variant, ch, k))
    if not meta or not m or m.get("pool_generation") != generation:
        raise ValueError("统计后语料已改变，请重新检测")
    lines = meta["chapters"][str(ch)]["sentences"]
    if identity.chapter_md5(lines) != chapter_hash:
        raise ValueError("统计后章节已改变，请重新检测")
    cp = m.get("pending_checkpoint") or {}
    with closing(pool._checkpoint_connection()) as db:
        for start in range(0,len(missing),_ASR_BATCH):
            started=time.monotonic()
            batch=[]
            cache={}
            for i in missing[start:start+_ASR_BATCH]:
                _checkpoint()
                seg, part = m["segments"][i], m["pool"]["parts"][i]
                idx, n = seg["index"], seg["part_index"]
                asset = part["asset_id"]
                text = seg.get("n_text") or seg.get("text") or lines[idx]
                token = _token(book, revision, variant, ch, idx, n, asset, text)
                if _checked(db,token):
                    with _lock:
                        _state["checked"] += 1
                        _state["cached"] += 1
                    continue
                try:
                    if not 0 <= idx < len(lines) or idx // size != k or seg.get("md5") != identity.sentence_md5(lines[idx]):
                        raise ValueError("分句身份不符")
                    pcm, rate = pool._read_asset(db, asset, cache, portable=True)
                except (OSError, ValueError, RuntimeError) as exc:
                    with _lock:
                        _state["errors"] += 1
                        _state["failed"] += 1
                        _state["error"] = f"{book} 第{ch+1}章 第{idx+1}句：{str(exc)[:200]}"
                    continue
                batch.append((i,pcm,rate,idx,n,asset,text,token,part))
            if not batch:continue
            reports,heard_by_id,issues=regen._check_window((r[0],r[1],r[2],r[6],True) for r in batch)
            with pool._tx() as writer:
                for i,pcm,rate,idx,n,asset,text,token,part in batch:
                    heard=heard_by_id[i]
                    if isinstance(heard,Exception):raise heard
                    if isinstance(reports.get(i),Exception):raise reports[i]
                    qc_issue=issues.get(i,"")
                    verdict = "pass" if matches(text, heard) and not qc_issue else "suspect"
                    detail = dict(book_id=book, book_name=meta.get("name") or book, variant_id=variant,
                              book_revision=revision, chapter=ch, chapter_revision=chapter_hash,
                              sentence_index=idx, text=text, config_key=m.get("sense_config"),
                              actual_seed=part.get("seed"),qc_issue=qc_issue)
                    inserted = writer.execute("""INSERT OR IGNORE INTO sense_checks
                        SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,?,? WHERE EXISTS
                        (SELECT 1 FROM refs WHERE owner=? AND generation=? AND position=? AND asset=?)
                        ON CONFLICT(token) DO UPDATE SET status=excluded.status,heard=excluded.heard,detail=excluded.detail
                        WHERE sense_checks.status IN ('pass','suspect')
                          AND json_type(sense_checks.detail,'$.qc_issue') IS NULL
                          AND NOT EXISTS(SELECT 1 FROM quality_regenerations r WHERE r.token=sense_checks.token)""",
                        (token, book, variant, ch, k, idx % size, n, asset, cp.get("owner"),
                         cp.get("generation"), m["pool_owner"], i, verdict, heard if verdict == "suspect" else "",
                         json.dumps(detail, ensure_ascii=False) if verdict == "suspect" else '{"qc_issue":""}',
                         m["pool_owner"], generation, i, asset)).rowcount
                    if not inserted and not db.execute("SELECT 1 FROM sense_checks WHERE token=?", (token,)).fetchone():
                        raise ValueError("语料引用已改变，请重新检测")
            with _lock:
                _state["checked"] += len(batch)
                _state["timed"] += len(batch)
                _state["seconds"] += time.monotonic() - started


def _scan(lib, tasks):
    plan = []
    for task in tasks:
        _checkpoint()
        try:
            plan.extend(_plan(lib, *task))
        except Exception as exc:
            log.exception("SenseVoice 统计中断")
            with _lock:
                _state["errors"] += 1
                _state["error"] = str(exc)[:300]
    with _lock:
        _state["counting"] = False
    for chunk in plan:
        before = _state["checked"] + _state["failed"]
        try:
            _check_chunk(lib, *chunk)
        except Exception as exc:
            log.exception("SenseVoice 检测中断")
            with _lock:
                _state["failed"] += len(chunk[-1]) - (_state["checked"] + _state["failed"] - before)
                _state["errors"] += 1
                _state["error"] = str(exc)[:300]


def _worker():
    from . import library
    while True:
        with _lock:
            if not _queue:
                _state.update(running=False, paused=False, counting=False)
                _lock.notify_all()
                return
            _state["counting"] = True
            tasks = list(dict.fromkeys(_queue))
            _queue.clear()
        _scan(library, tasks)


def schedule(tasks):
    reason = unavailable()
    if reason:
        raise ValueError(reason)
    with _lock:
        if not _state["running"]:
            _state.update(_initial, running=True, counting=True, scan_id=uuid.uuid4().hex)
            threading.Thread(target=_worker, name="sense-check", daemon=True).start()
        _queue.extend(tasks)
    return {"queued": len(tasks)}


def after_batch(items,stop,progress):
    tasks=[(item["book_id"],item["variant_id"],ch)
           for item in items for ch in item["chapters"]]
    if not tasks:
        raise ValueError("没有可自检的章节")
    with _lock:
        schedule(tasks)
        while _state["running"]:
            if stop.is_set():
                return "已停止等待，自检队列可在分句自检页管理"
            d=status()
            progress("自检已暂停" if d["paused"] else "自检统计中" if d["percent"] is None
                     else f"分句自检 {d['percent']}%（{d['done']}/{d['total']}）")
            _lock.wait(timeout=0.5)
        if _state["errors"] or _state["failed"] or _state["skipped"]:
            raise ValueError(_state["error"] or "存在检测失败或无法核验的片段")
        return "分句自检完成，疑似问题请到分句自检页复核"


def setting_path():
    return paths.data_dir() / "sense-auto.json"


def enabled():
    path = setting_path()
    return not path.exists() or json.loads(path.read_text("utf-8")) is True


def on_publish(book, variant, chapter, chunk):
    if enabled() and not unavailable():
        schedule([(book, variant, chapter, chunk)])


def status():
    with _lock:
        data = dict(_state, pending=len(_queue))
    done = data["checked"] + data["failed"]
    total = data["total"]
    remaining = max(0, total - done)
    data["done"] = done
    data["percent"] = None if data["counting"] or not total else (1000 * done // total) / 10
    data["eta_seconds"] = None
    if data["percent"] is not None:
        if not remaining:
            data["eta_seconds"] = 0
        elif data["timed"]:
            data["eta_seconds"] = max(1, round(remaining * data["seconds"] / data["timed"]))
    return dict(data, unavailable=unavailable(), auto=enabled())


_LIVE = """ FROM sense_checks s LEFT JOIN quality_regenerations r ON r.token=s.token
    WHERE EXISTS (SELECT 1 FROM refs f INDEXED BY refs_asset WHERE f.owner=s.published_owner
                  AND f.position=s.position AND f.asset=s.asset)"""

# Re-evaluate historical flags from saved transcripts without writing on GET.
# An explicitly queued or in-flight replacement retains its original state.
_VERDICT = """CASE WHEN s.status='suspect' AND (r.state IS NULL OR r.state='failed')
    THEN CASE WHEN coalesce(json_extract(s.detail,'$.qc_issue'),'')='' AND sense_matches(json_extract(s.detail,'$.text'),s.heard)
              THEN 'pass' ELSE 'suspect' END ELSE s.status END"""


def _run_summary(db,run_id):
    states=dict(db.execute("""SELECT coalesce(r.state,'superseded'),count(*) FROM sense_runs t
        LEFT JOIN quality_regenerations r ON r.token=t.token AND r.nonce=t.nonce
        WHERE t.run_id=? GROUP BY 1""",(run_id,)))
    total=sum(states.values())
    pending=sum(states.get(k,0) for k in ("queued","running","prepared"))
    return dict(batch_size=regen.synth.settings.batch_size,window=regen._last_windows.get(run_id),
                total=total,done=total-pending,passed=states.get("succeeded",0),
                         failed=states.get("failed",0),superseded=states.get("superseded",0))


def run_summary(run_id):
    with ExitStack() as stack:
        db=quality_issues._db(stack,pool_corpus.root()/"pool.sqlite3","sense_runs")
        return _run_summary(db,run_id) if db is not None else {}


def page(book, variant, offset, selection=False, include_unavailable=False,run_id="",failed_only=False,*,targets=None):
    from . import library
    idle=not library.generation_slot_reserved()
    result = dict(status(), items=[], counts={})
    clause = _LIVE + (" AND s.book=? AND s.variant=?" if book else "")
    args = (book, variant) if book else ()
    if targets is not None:
        # Match exact pairs, including when two books share the same voice.
        clause+=" AND (s.book,s.variant) IN (SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]') FROM json_each(?))"
        args=(*args,json.dumps(targets))
    with ExitStack() as stack:
        db = quality_issues._db(stack, pool_corpus.root() / "pool.sqlite3", "sense_checks")
        if db is None:
            return [] if selection else result
        db.create_function("sense_matches", 2, matches, deterministic=True)
        if run_id and regen._table(db,"sense_runs"):
            result["regen"]=_run_summary(db,run_id)
            if failed_only:
                clause+=" AND r.state='failed' AND r.nonce IN (SELECT nonce FROM sense_runs WHERE run_id=?)"
                args=(*args,run_id)
        elif failed_only:
            return [] if selection else result
        suspects = clause + " AND s.status='suspect' AND " + _VERDICT + "='suspect'"
        if selection:
            rows = db.execute("SELECT s.token,s.owner" + suspects +
                              " AND (r.state IS NULL OR r.state='failed') ORDER BY s.book,s.variant,s.chapter,s.chunk,s.sentence,s.part", args)
            if include_unavailable:
                return [[row[0], bool(row[1])] for row in rows]
            return [row[0] for row in rows if row[1]]
        result["counts"] = dict(db.execute("SELECT " + _VERDICT + ",count(*)" + clause + " GROUP BY 1", args))
        for row in db.execute("SELECT s.*,r.state,r.error" + suspects +
                              " ORDER BY s.book,s.variant,s.chapter,s.chunk,s.sentence,s.part LIMIT 50 OFFSET ?",
                              (*args, offset)):
            detail = json.loads(row["detail"])
            detail["resumable"]=idle and row["state"] in ("queued","running","prepared")
            if row["state"]=="failed" and regen._table(db,"sense_candidates"):
                c=db.execute("""SELECT c.nonce,c.heard FROM sense_candidates c JOIN quality_regenerations r
                    ON c.token=r.token AND c.nonce=r.nonce WHERE c.token=?""",(row["token"],)).fetchone()
                if c:
                    detail.update(candidate=c[0],candidate_heard=c[1])
            chars = set(detail["text"] + row["heard"])
            detail["speech_ok"]=matches(detail["text"],row["heard"])
            readings = {c: sorted(_reading(c)) for c in chars if _reading(c)}
            detail["optional_er"] = [i for i in range(len(detail["text"])) if _optional_er(detail["text"],i)]
            detail["numbers"]=[[],[]]
            _numbers(detail["text"],row["heard"],detail["numbers"][0])
            _numbers(row["heard"],detail["text"],detail["numbers"][1])
            result["items"].append(dict(detail, readings=readings, token=row["token"], part=row["part"],
                                        heard=row["heard"], state=row["state"], error=row["error"],
                                        can_regen=bool(row["owner"])))
    return result


def save_candidate(pool,req,last_seed,pcm,rate,seed,heard):
    import zlib
    blob=zlib.compress(np.asarray(pcm,dtype="<f4").tobytes(),1)
    with pool._tx() as db:
        changed=db.execute("""UPDATE quality_regenerations SET state='failed',updated_at=?,error=?,seed=?
            WHERE token=? AND nonce=? AND state='running'""",
            (regen._now(),"候选音频质检通过，识别仍有差异，原音未变。请对比试听后决定。",last_seed,req["token"],req["nonce"]))
        if changed.rowcount:
            db.execute("INSERT OR REPLACE INTO sense_candidates VALUES(?,?,?,?,?,?)",
                       (req["token"],req["nonce"],rate,seed,heard,blob))


def candidate_audio(db,token,nonce):
    import zlib
    row=db.execute("""SELECT c.* FROM sense_candidates c JOIN quality_regenerations r
        ON c.token=r.token AND c.nonce=r.nonce JOIN sense_checks s ON s.token=r.token
        WHERE c.token=? AND c.nonce=? AND r.state='failed' AND s.status='suspect'
        AND s.asset=r.expected_asset""",(token,nonce)).fetchone()
    if not row:
        raise ValueError("候选已失效，请刷新")
    return np.frombuffer(zlib.decompress(row["pcm"]),dtype="<f4").copy(),row["rate"],row["seed"]


def adopt(lib,token,nonce):
    pool=pool_corpus.get_pool()
    if not pool or not lib.try_acquire_generation_slot():
        raise RuntimeError("正在合成或维护，请稍后重试")
    try:
        with pool._tx() as db:
            pcm,rate,seed=candidate_audio(db,token,nonce)
            req=dict(regen._regen(db,token))
            db.execute("UPDATE quality_regenerations SET state='running',error=NULL WHERE token=?",(token,))
        try:
            regen._replace(lib,pool,req,pcm,seed,None)
            with closing(pool._checkpoint_connection()) as db:
                result=regen._regen(db,token)
                if not result or result["nonce"]!=nonce or result["state"]!="succeeded":
                    raise ValueError("候选未发布，请刷新后核对原音")
        except Exception:
            with pool._tx() as db:
                db.execute("""UPDATE quality_regenerations SET state='failed',error='采用失败，请刷新'
                    WHERE token=? AND nonce=? AND state='running'""",(token,nonce))
            raise
        with pool._tx() as db:
            db.execute("DELETE FROM sense_candidates WHERE token=? AND nonce=?",(token,nonce))
        return dict(count=1)
    finally:
        lib.release_generation_slot()


def preview(token,candidate=""):
    pool = pool_corpus.get_pool()
    if not pool:
        raise ValueError("尚无语料")
    with closing(pool._checkpoint_connection()) as db:
        row = db.execute("SELECT s.asset" + _LIVE + " AND s.token=? AND s.status='suspect'", (token,)).fetchone()
        if not row:
            raise ValueError("语料已变更，请刷新")
        if candidate:
            pcm,rate,_=candidate_audio(db,token,candidate)
        else:
            pcm, rate = pool._read_asset(db, row[0], {}, portable=True)
    return audio.to_wav_bytes(pcm, rate)


def act(lib, tokens, action, max_attempts=None):
    if action not in ("approve", "ignore", "regenerate"):
        raise ValueError("未知复核操作")
    pool = pool_corpus.get_pool()
    if not pool or not tokens:
        raise ValueError("请选择待复核语料")
    own = False
    run_id=uuid.uuid4().hex if action=="regenerate" else ""
    if action == "regenerate":
        if unavailable():
            raise ValueError(unavailable())
        own = lib.try_acquire_generation_slot()
        if not own and not review_coord.active():
            raise RuntimeError("正在合成或维护，请稍后重试")
    try:
        with review_coord.gate, pool._tx() as db:
            db.create_function("sense_matches", 2, matches, deterministic=True)
            waiting=review_coord.reserve_request() if run_id and not own else None
            nonces=[]
            if run_id:
                db.execute("""CREATE TABLE IF NOT EXISTS sense_runs(
                    run_id TEXT,token TEXT,nonce TEXT UNIQUE,max_attempts INTEGER,attempts INTEGER DEFAULT 0,
                    PRIMARY KEY(run_id,token))""")
                if max_attempts is None:
                    max_attempts=1+max(regen.quality.seed_retries(),regen.quality.slow_retries())
            for token in dict.fromkeys(tokens):
                row = db.execute("SELECT s.asset,s.owner,r.state,r.nonce" + _LIVE +
                                 " AND s.token=? AND " + _VERDICT + "='suspect'", (token,)).fetchone()
                if own and row and len(tokens)==1 and row["state"] in ("queued","running","prepared"):
                    # Explicitly resume only this occurrence, retaining its attempt budget.
                    nonces.append(row["nonce"])
                    run_id=""
                    continue
                if not row or row["state"] in ("queued", "running", "prepared"):
                    raise ValueError("所选语料已变更或已排队，请刷新")
                db.execute("DELETE FROM sense_candidates WHERE token=?",(token,))
                if action != "regenerate":
                    verdict = "approved" if action == "approve" else "ignored"
                    db.execute("UPDATE sense_checks SET status=? WHERE token=?", (verdict, token))
                else:
                    if not row["owner"]:
                        raise ValueError("缺少原始合成配置，无法安全重合成")
                    stamp = regen._now()
                    nonce=uuid.uuid4().hex
                    nonces.append(nonce)
                    db.execute("INSERT INTO sense_runs(run_id,token,nonce,max_attempts) VALUES(?,?,?,?)",
                               (run_id,token,nonce,max_attempts))
                    db.execute("""INSERT INTO quality_regenerations VALUES(?,?,?,?,?,?,NULL,NULL,NULL,NULL)
                        ON CONFLICT(token) DO UPDATE SET nonce=excluded.nonce,state='queued',
                        requested_at=excluded.requested_at,updated_at=excluded.updated_at,error=NULL""",
                        (token, nonce, "queued", row["asset"], stamp, stamp))
            if waiting is not None:
                waiting.append(("分句自检",tuple(nonces)))
        if own:
            regen.start_requests(lib,[("分句自检",tuple(nonces))])
            own = False
        return dict(count=len(set(tokens)),**({"run_id":run_id} if run_id else {}))
    finally:
        if own:
            lib.release_generation_slot()
