"""Automatic reference preparation and project-local Qwen listening trials."""
import hashlib
import json
import secrets
import re
from ..services import sense_check
import os
import sqlite3
from pathlib import Path
from contextlib import closing
import numpy as np
from contextlib import ExitStack

from fastapi import HTTPException

from . import acoustics, blind, capture, casting, speaker, store, workflow
from .evaluate import compare
from .scripts import sentence_parts
from .clone_prompt import ClonePrompt

VOICES = ("Serena", "Vivian", "Uncle_Fu", "Ryan", "Aiden", "Ono_Anna", "Sohee", "Eric", "Dylan")
SCENES = dict(A="讲解", B="聊天", C="中英数字", D="自由聊")
SCRIPTS = (
    "雨停了，店门口还挂着一串水珠。“要走了吗？”她问。我把伞靠在墙边，摇了摇头。“再等五分钟吧。等最后一班车开过去，你就能听见海浪了。”",
    "“这张照片是谁拍的？”小夏把相册转了半圈。爷爷凑近看了看，笑着说：“那时候哪有相机啊！你仔细瞧，树下还有我画错的一只鞋呢。”",
    "天还没亮，厨房里已经飘出了米香。“今天怎么起得这么早？”我揉着眼睛问。妈妈递给我一只热乎乎的碗。“快尝尝，你小时候最爱吃的，还记得吗？”",
    "车站的钟慢了两分钟。“我们赶得上吗？”他停下脚步，抬头看了一眼。我从口袋里摸出两张票，忍不住笑了。“你看清楚，咱们买的是明天的车票。”",
    "“灯怎么还亮着？”我推开门，桌上的纸船排成了一行。妹妹抬起头，指着窗外说：“等雨再大一点，我们就能让它们一起出海了。”",
)


RECORDING_CHECKS = {
    "ending": "收声后留白（至少 0.8 秒）",
    "noise": "末尾底噪（与人声相差至少 18 dB）",
    "volume": "录音音量（至少 −50 dBFS）",
    "clipping": "录音和参考片段削波",
    "dereverb": "自动去混响（疑似回声或已标记）",
    "consistent": "去混响前后转写一致",
    "phrase": "按停顿选取完整短句",
}

CHECKS = {
    "sense": "SenseVoice 合成文字检查",
    "fresh": "试听稿不重复录音内容",
    "speaker": "原声与克隆语音的声纹相似度验收",
}


def check_tail(report, disabled):
    if report["valid"]:
        return
    if not report.get("issues"):
        raise ValueError("【录音时长】"+report["verdict"])
    failures = [f"【{RECORDING_CHECKS[k]}】{reason}" for k,reason in report["issues"].items() if k not in disabled]
    if failures:
        raise ValueError("；".join(failures))


def prepare(data, config, force=False, disabled=()):
    rate, x = workflow.decode(data)
    report = acoustics.tail(x, rate)
    check_tail(report, disabled)
    cleaned = "dereverb" not in disabled and (force or report.get("tail_ms", 0) >= 260)
    if cleaned:
        try:
            data, report = acoustics.process(x, rate, config)
        except ValueError as exc:
            raise ValueError(f"【{RECORDING_CHECKS['dereverb']}】{exc}") from exc
        check_tail(report["after"], disabled)
        if "consistent" not in disabled and not report["consistent"]:
            raise ValueError(f"【{RECORDING_CHECKS['consistent']}】去混响前后识别出的文字不一致")
        rate, x = workflow.decode(data)
    if len(x) < 2.5*rate:
        raise ValueError("【参考时长】录音不足 2.5 秒")
    windows = capture.suggest(x, rate)["windows"]
    if "phrase" in disabled:
        windows.append(dict(start=0.,end=min(15.,len(x)/rate)))
    if not windows:
        raise ValueError(f"【{RECORDING_CHECKS['phrase']}】未找到清晰完整的参考短句")
    clipped = False
    for window in windows:
        wav, m = capture.clip(x, rate, window)
        if "clipping" not in disabled and m["peak_dbfs"] >= -.01:
            clipped = True
            continue
        if m.get("heard"):
            return wav, dict(window=window, cleaned=cleaned, report=report,
                             dereverb=config if cleaned else None, transcript=m["heard"],
                             digest=hashlib.sha256(wav).hexdigest())
    if clipped:
        raise ValueError(f"【{RECORDING_CHECKS['clipping']}】参考片段可能削波")
    raise ValueError("【参考转写】未识别出参考文字，无法克隆")


def pool(db, pid):
    names = dict(db.execute("SELECT voice,name FROM voice_names WHERE project=?", (pid,)))
    voices = {}
    for slot, source in db.execute("SELECT slot,source FROM takes WHERE project=? AND confirmed=1 ORDER BY slot", (pid,)):
        voices[source] = dict(source=source, slot=slot, name="Qwen3-Base-"+SCENES[slot[0]]+slot[1])
    for voice in VOICES:
        voices[voice] = dict(voice=voice, name="Qwen3-Custom-"+voice)
    for key, item in voices.items():
        item["name"] = names.get(key, item["name"])
    return voices


def remaining_pool(db, pid, rid):
    used = {key for key, in db.execute("""SELECT COALESCE(json_extract(config,'$.recipe.source'),
        json_extract(config,'$.recipe.voice')) FROM voice_samples WHERE trial=?""", (rid,))}
    used.update(key for key, in db.execute("SELECT voice FROM hidden_voices WHERE project=?", (pid,)))
    return {key:item for key,item in pool(db,pid).items() if key not in used}


def chosen(db, pid, rid):
    return store.require(db.execute("""SELECT s.id,s.config FROM rounds r
        JOIN ballots b ON b.round_id=r.id AND b.token=r.chosen
        JOIN voice_samples s ON s.id=b.asset WHERE r.project=? AND r.id=?""", (pid,rid)).fetchone())


def pick_excerpt(content, mode, previous, repeated, max_sentences=5):
    rng = secrets.SystemRandom()
    lines = [line.strip() for line in content.splitlines() if line.strip()]

    def usable(text):
        return (0 < len(text) <= 120 and text != previous
                and any(c.isalnum() for c in text) and not repeated(text))

    def split_line(line):
        return [part.strip() for sentence in sentence_parts(line)
                for part in re.findall(r'[^，,]+(?:[，,]+[”’」』]*)?', sentence) if part.strip()]

    if mode != "sentences":
        choices = [line for line in lines if len(line) <= 120
                   and (mode == "paragraph" or len(split_line(line)) <= max_sentences)]
        rng.shuffle(choices)
        for text in dict.fromkeys(choices):
            if usable(text):
                return text
        if mode == "paragraph":
            return None
    parts = [part for line in lines for part in split_line(line)]
    starts = list(range(len(parts)))
    rng.shuffle(starts)
    checked = set()
    for start in starts:
        choices = []
        text = ""
        for part in parts[start:start+max_sentences]:
            text += (" " if text and text[-1] == "." else "") + part
            if len(text) > 120:
                break
            choices.append(text)
        rng.shuffle(choices)
        for text in choices:
            if text not in checked and usable(text):
                return text
            checked.add(text)


def library_path():
    root = os.getenv("EBOOK_DATA_DIR")
    if not root:
        tts = os.getenv("NOVEL_TTS_DATA_DIR") or os.getenv("EBOOK_TTS_DATA_DIR")
        if not tts or Path(tts).name != "synthesis":
            return None
        root = Path(tts).parent
    path = (Path(root).expanduser() / "library.sqlite3").resolve()
    if not path.is_file():
        return None
    return path.as_uri()+"?mode=ro"


def books():
    uri = library_path()
    if not uri:
        return []
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=.5)) as db:
            return [dict(id=key, title=title) for key,title in db.execute(
                "SELECT id,title FROM books ORDER BY title,id")]
    except sqlite3.Error:
        return []


def library_script(previous, repeated, source):
    uri = library_path()
    if not uri:
        return None
    book_id = source.get("book_id")
    rng = secrets.SystemRandom()
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=.5)) as db:
            if book_id:
                keys = [r[0] for r in db.execute("""SELECT c.id FROM chapters c
                    JOIN chapter_contents x ON x.chapter_id=c.id WHERE c.book_id=?""",(book_id,))]
                rng.shuffle(keys)
            else:
                low,high = db.execute("""SELECT (SELECT MIN(chapter_id) FROM chapter_contents),
                    (SELECT MAX(chapter_id) FROM chapter_contents)""").fetchone()
                if low is None:
                    return None
                keys = []
                for _ in range(8):
                    keys.extend(r[0] for r in db.execute("""SELECT chapter_id FROM chapter_contents
                        WHERE chapter_id>=? ORDER BY chapter_id LIMIT 4""",(rng.randint(low,high),)))
                keys.append(low)
            for key in dict.fromkeys(keys[:64]):
                row = db.execute("""SELECT b.title,c.title,x.content FROM chapter_contents x
                    JOIN chapters c ON c.id=x.chapter_id JOIN books b ON b.id=c.book_id
                    WHERE x.chapter_id=? AND (? IS NULL OR c.book_id=?)""",(key,book_id,book_id)).fetchone()
                if row:
                    text = pick_excerpt(row[2], source["mode"], previous, repeated, source.get("max_sentences",5))
                    if text:
                        return text, f"《{row[0]}》 · {row[1]}"
    except sqlite3.Error:
        return None


def queue(db, pid, body):
    busy = db.execute("SELECT 1 FROM voice_trials WHERE project=? AND instance=? AND status='running'",
                      (pid,store.INSTANCE)).fetchone()
    if busy:
        raise HTTPException(409,"当前项目正在生成，请等待本轮完成")
    if set(body.disabled) - CHECKS.keys():
        raise HTTPException(422,"未知的盲听检查项")
    if body.variant and not body.previous:
        raise HTTPException(422,"调整版需要原轮次")
    previous = ""
    recipes = []
    if body.promoted is not None:
        if (not body.previous or body.variant or
                len(set(body.promoted)) != len(body.promoted)):
            raise HTTPException(422,"请从同一轮选择不同的音色")
    if body.previous:
        old = store.require(db.execute("""SELECT script,recipes FROM voice_trials WHERE id=? AND project=?
            AND status='ready'""", (body.previous,pid)).fetchone())
        previous = old[0]
        prior = json.loads(old[1])[0]
        for field in ("disabled","threshold","retries","sense_retries"):
            if field not in body.model_fields_set and field in prior:
                setattr(body,field,prior[field])
        body.disabled = [key for key in body.disabled if key in CHECKS]
        if body.variant:
            winner = chosen(db,pid,body.previous)
            base = json.loads(winner["config"])["recipe"]
            base["reuse"] = winner["id"]
            if body.text.strip() and body.text.strip() != previous:
                raise HTTPException(422, "调整版须沿用原稿")
            base["render_only"] = True
            if base["temperature"] == body.temperature and base["gain"] == body.gain:
                raise HTTPException(422,"请改变随机程度或暖声增益")
            recipes = [base, dict(base, render_only=body.temperature == base["temperature"],
                                  temperature=body.temperature, gain=body.gain,
                                  name=base["name"]+" · 调整版")]
        else:
            for key, config, token in db.execute("""SELECT s.id,s.config,b.token FROM voice_samples s
                    JOIN ballots b ON b.round_id=s.trial AND b.asset=s.id
                    WHERE s.trial=? ORDER BY s.position""", (body.previous,)):
                if body.promoted is not None and token not in body.promoted:
                    continue
                recipes.append(dict(json.loads(config)["recipe"], reuse=key))
            if body.promoted is not None and len(recipes) != len(body.promoted):
                raise HTTPException(422,"入选音色不属于这一轮")
    if not body.previous or body.voices:
        if body.previous:
            if body.promoted is None or not db.execute(
                    "SELECT 1 FROM rounds WHERE project=? AND id=? AND chosen IS NOT NULL",
                    (pid,body.previous)).fetchone():
                raise HTTPException(422,"揭晓后才能补选音色")
            available = remaining_pool(db,pid,body.previous)
            if not set(body.voices).issubset(available):
                raise HTTPException(422,"请从其他可用音色中补选")
        else:
            available = pool(db,pid)
        if len(set(body.voices)) != len(body.voices):
            raise HTTPException(422,"请勿重复选择")
        for key in body.voices:
            if key.startswith("sample-"):
                row = store.require(db.execute("""SELECT s.config FROM voice_samples s JOIN rounds r
                    ON r.id=s.trial WHERE r.project=? AND r.chosen IS NOT NULL AND s.id=?""",
                    (pid,key[7:])).fetchone())
                recipe = dict(json.loads(row[0])["recipe"], reuse=key[7:])
            elif key.startswith("pack-"):
                row = store.require(db.execute("""SELECT p.name,s.id,s.config FROM voice_packs p JOIN
                    voice_samples s ON s.id=p.sample WHERE p.project=? AND p.id=?""", (pid,key[5:])).fetchone())
                recipe = dict(json.loads(row["config"])["recipe"], reuse=row["id"], name=row["name"])
            else:
                recipe = dict(store.require(available.get(key)), temperature=.9, gain=0, seed=42)
            recipe["pool_key"] = key
            recipes.append(recipe)
    identities = {(r.get("source") or r.get("voice"), r["temperature"], r["gain"], r["seed"]) for r in recipes}
    if len(identities) != len(recipes):
        raise HTTPException(422,"有重复的音色和参数，请取消勾选重复项")
    minimum = 1 if body.previous and body.promoted is None else 2
    if not minimum <= len(recipes) <= 32:
        raise HTTPException(422,"请选择 2 至 32 个候选")
    text = body.text.strip() or (previous if body.variant else "")
    questions = store.prompt_set(db,pid)
    recorded = set(questions["items"].values()) | set(questions["defaults"].values())
    recorded.update(r[0] for r in db.execute("""SELECT json_extract(x.metrics,'$.heard') FROM takes t
                    JOIN results x ON x.run=t.run WHERE t.project=?""", (pid,)))
    def repeated(script):
        return "fresh" not in body.disabled and any(compare(t,script)["verdict"]=="读法一致" for t in recorded if t)
    source = dict(max_sentences=body.max_sentences, mode=body.mode, book_id=body.book_id, article=body.article)
    if body.previous:
        prior = json.loads(old[1])[0]
        source = prior.get("corpus", {"mode":"auto"})
    elif sum(bool(x) for x in (body.book_id, body.article, text)) > 1:
        raise HTTPException(422,"请只选一种语料来源")
    if body.variant:
        origin = prior.get("script_origin")
    elif text:
        origin = "手动输入"
    elif source.get("article") is not None:
        text = pick_excerpt(source["article"], source["mode"], previous, repeated, source.get("max_sentences",5))
        if not text:
            raise HTTPException(422,"文章没有可用的新片段，请换行、切换抽句或补充内容（每段最多 120 字）")
        origin = "粘贴文章"
    else:
        picked = library_script(previous, repeated, source)
        if picked:
            text, origin = picked
        elif source.get("book_id") or source["mode"] != "auto":
            raise HTTPException(422,"未抽到可用的新片段，请检查书籍正文、切换抽取方式或换书")
        else:
            origin = "内置试听稿（未抽到可用书库片段）"
    if not text:
        options = [s for s in SCRIPTS if s != previous]
        secrets.SystemRandom().shuffle(options)
        text = pick_excerpt("\n".join(options), "auto", previous, repeated, source.get("max_sentences",5)) or ""
    if not any(c.isalnum() for c in text):
        raise HTTPException(422,"请填写有效的试听稿")
    if repeated(text):
        raise HTTPException(422,f"【{CHECKS['fresh']}】请使用没有录过的新稿")
    for recipe in recipes:
        if not body.variant:
            recipe.pop("render_only", None)
        recipe["script_origin"] = origin
        recipe["disabled"] = body.disabled
        recipe["threshold"] = body.threshold
        recipe["retries"] = body.retries
        recipe["sense_retries"] = body.sense_retries
    recipes[0]["corpus"] = source
    rid = store.uid()
    db.execute("INSERT INTO voice_trials VALUES(?,?,?,'running',?,?,NULL)",
               (rid,pid,store.INSTANCE,text,json.dumps(recipes)))
    return rid


def reference(db, pid, recipe):
    if recipe.get("reuse"):
        row = store.require(db.execute("""SELECT s.original,s.config FROM voice_samples s JOIN voice_trials t
            ON t.id=s.trial WHERE t.project=? AND s.id=?""", (pid,recipe["reuse"])).fetchone())
        return row[0], json.loads(row[1])["reference"]
    aid = recipe["source"]
    row = db.execute("SELECT wav,info FROM take_clips WHERE source=?", (aid,)).fetchone()
    if not row:
        raise ValueError("参考未就绪，请在录音页重新处理")
    return row[0], json.loads(row[1])


def matches_script(audio, expected):
    rate, pcm = workflow.decode(audio)
    try:
        heard = sense_check.recognize(pcm, rate)
    except Exception as exc:
        raise ValueError("SenseVoice 识别失败，请检查本机识别模型") from exc
    return compare(expected,heard or "")["verdict"]=="读法一致"


def reject(rid, index, label):
    with store.database() as db:
        db.execute("UPDATE voice_trials SET recipes=json_set(recipes,?,?) WHERE id=?",
                   (f"$[{index}].rejection",label,rid))


def execute(pid, rid):
    with store.CPU, ExitStack() as stack:
        active_name = None
        try:
            with store.database() as db:
                trial = db.execute("SELECT * FROM voice_trials WHERE id=?", (rid,)).fetchone()
                recipes = json.loads(trial["recipes"])
            recipes[0].pop("corpus", None)
            disabled = recipes[0].get("disabled", ())
            references = {}
            sources = {}
            failures = []
            for i, recipe in enumerate(recipes):
                if recipe.get("voice"):
                    continue
                try:
                    with store.database() as db:
                        wav, info = reference(db,pid,recipe)
                        if "speaker" not in disabled:
                            source = recipe["source"]
                            if source not in sources:
                                try:
                                    sources[source] = store.asset(db,pid,source)["wav"]
                                except HTTPException as exc:
                                    raise ValueError("【声纹验收】找不到可校验的来源原录音，请重新选择录音") from exc
                    references[i] = wav, info
                except ValueError as exc:
                    reject(rid,i,str(exc))
                    failures.append(i)
            vectors = {}
            if sources:
                errors = speaker.probe()["errors"]
                if errors:
                    raise ValueError(f"【{CHECKS['speaker']}】ERes2NetV2 · "+"，".join(errors))
                embed = stack.enter_context(speaker.encoder())
                for key, wav in sources.items():
                    vectors[key] = embed(*workflow.decode(wav))
            candidates = []
            stamps = {}
            for i, recipe in enumerate(recipes):
                if i in failures:
                    continue
                active_name = recipe["name"]
                voice = recipe.get("voice")
                source = recipe.get("source")
                wav, info = references.get(i, (None, {}))
                prompt_cache = None if voice else ClonePrompt(pid, source)
                config = workflow.validate({"clone":dict(text=trial["script"], temperature=recipe["temperature"],
                                                        seed=recipe["seed"])})["clone"]
                prior = None
                if recipe.get("reuse"):
                    with store.database() as db:
                        old = store.require(db.execute("""SELECT s.config,s.wav,s.pcm,t.script FROM voice_samples s
                            JOIN voice_trials t ON t.id=s.trial WHERE s.id=? AND t.project=?""",
                            (recipe["reuse"],pid)).fetchone())
                        prior = json.loads(old["config"])
                scores = []
                text_failures = 0
                speaker_failures = 0
                attempt = 0
                while True:
                    reuse = recipe.get("render_only") and attempt == 0
                    config = dict(config, seed=(recipe["seed"] + attempt) % 2147483648)
                    attempt += 1
                    if reuse:
                        if old["script"] != trial["script"]:
                            raise ValueError("调整版须沿用原稿")
                        stamp, metrics, raw = prior["model"], dict(prior["metrics"]), old["pcm"]
                        audio = old["wav"]
                        if prior["recipe"]["gain"]:
                            dry = np.frombuffer(raw, dtype="<f4") / metrics["preview_divisor"]
                            audio = workflow.encode(metrics["rate"],dry)
                        metrics.pop("warmth",None)
                        metrics.pop("speaker",None)
                    else:
                        custom = bool(voice)
                        if custom not in stamps:
                            stamps[custom] = casting.identity(custom)
                        stamp = stamps[custom]
                        expected = prior and prior["metrics"].get("model_sha256")
                        if expected and expected != casting.digest(
                                casting.engine.custom_model_dir() if voice else casting.engine.base_model_dir(),
                                json.dumps(stamp,sort_keys=True)):
                            raise ValueError("本机模型权重已改变，请从候选池选择当前模型")
                        audio, metrics, raw = casting.synthesize(wav,info.get("transcript"),config,stamp,
                                                                lambda: False,voice,prompt_cache=prompt_cache)
                    if not voice and "speaker" not in disabled:
                        result = speaker.score(embed,vectors[source],*workflow.decode(audio))
                        scores.append(result["cosine"])
                        if not result["cosine"] >= recipe["threshold"]:
                            speaker_failures += 1
                            if speaker_failures > recipe["retries"]:
                                reject(rid,i,"声纹不匹配")
                                break
                            continue
                        metrics["speaker"] = dict(result, sha256=speaker.SHA256, controls=[source],
                                                  mode="source", scores=scores, threshold=recipe["threshold"])
                    if recipe["gain"]:
                        audio, metrics["warmth"] = workflow.process(audio,["warmth"],{"warmth":{"gain":recipe["gain"]}})
                    if "sense" not in disabled and not matches_script(audio,trial["script"]):
                        text_failures += 1
                        if text_failures > recipe["sense_retries"]:
                            reject(rid,i,"合成文字不匹配")
                            break
                        continue
                    recipe["seed"] = config["seed"]
                    metrics["attempt"] = attempt
                    key = store.uid()
                    snapshot = dict(recipe=recipe, reference=info, model=stamp, settings=config, metrics=metrics)
                    with store.database() as db:
                        if prompt_cache and not reuse:
                            prompt_cache.persist(db)
                        db.execute("INSERT INTO voice_samples VALUES(?,?,?,?,?,?,?)",
                                   (key,rid,i,json.dumps(snapshot),wav,audio,raw))
                    candidates.append((key,audio))
                    break
            if not candidates:
                active_name = None
                raise ValueError("本轮没有通过检查的音色，请查看淘汰标签")
            active_name = None
            copies = blind.anonymize(candidates)
            with store.database() as db:
                db.execute("INSERT INTO rounds VALUES(?,?,NULL)",(rid,pid))
                for pos,copy in enumerate(copies):
                    db.execute("INSERT INTO ballots VALUES(?,?,?,?,?,?,?,NULL,NULL)",(rid,pos,*copy))
                db.execute("UPDATE voice_trials SET status='ready' WHERE id=?", (rid,))
        except Exception as exc:
            message = (exc.detail if isinstance(exc,HTTPException) else str(exc) if isinstance(exc,ValueError)
                       else "生成失败，请检查本机模型、声纹依赖、显存及服务状态")
            if active_name:
                message = f"音色「{active_name}」 · 【试听合成】{message}"
            with store.database() as db:
                db.execute("UPDATE voice_trials SET status='failed',error=? WHERE id=?", (message,rid))
