"""在清洗工作区按章节扫描正文，应用前重新核对快照。"""
import hashlib
import json
import os
from pathlib import Path
import re
import time

from .errors import ApiError


def chapter_revision(row):
    fields = [row.get("id"), row["idx"], row["title"], row["content"]]
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


def prediction_chapter(server, data):
    key, idx = data.get("book_id"), data.get("chapter")
    if not isinstance(key, str) or type(idx) is not int or idx < 0:
        raise ApiError("章节无效。", 400)
    service = server.service
    with service._state_lock:
        if ":" in key:
            from .local_books import source
            from synthesis.src.novel_tts.services.book_import import parse_book
            name, text = source(server, key)
            parsed = parse_book(text)
            if idx >= len(parsed["chapters"]):
                raise ApiError("章节不存在。", 404)
            item = parsed["chapters"][idx]
            row = dict(idx=idx, title=item.get("title"), content=item["text"])
        else:
            row = service.db.get_chapter(key, idx, include_content=True)
        if not row or row.get("kind") == "volume" or not row.get("content"):
            raise ApiError("找不到该章正文。", 404)
        if chapter_revision(row) != data.get("revision"):
            raise ApiError("该章节已变化，请刷新匹配结果后再编辑。", 409)
        if "content" not in data:
            return dict(content=row["content"])
        before = predict_book(service, [row], data) if "minimum" in data else None
        if ":" in key:
            body = service._manual_chapter_text(data["content"], None)
            result = save_prediction_copy(service, name, parsed, idx, body)
            key = result["copy_id"]
            idx = result["mapping"][idx]["chapter"]
        else:
            service.replace_chapter(key, idx, content=data["content"])
            result = {"ok": True}
        if before is not None:
            updated = service.db.get_chapter(key, idx, include_content=True)
            result["before"] = before
            result["after"] = predict_book(service, [updated], data)
        return result


def save_prediction_copy(service, name, parsed, idx, body):
    """Keep shared sources independent and avoid reprocessing unrelated chapters."""
    from uuid import uuid4
    from .database import now_utc

    key = uuid4().hex
    url = "upload://" + key
    rows = []
    now = now_utc()

    def append(kind, title, content):
        number = len(rows) + 1
        rows.append(dict(idx=number, kind=kind, title=title, content=content,
                         url=f"{url}/chapters/{number}", crawled_at=now,
                         word_count=len(re.sub(r"\s", "", content))))

    volumes = iter(parsed["volumes"])
    volume = next(volumes, None)
    for i, chapter in enumerate(parsed["chapters"]):
        while volume and volume["from"] == i:
            append("volume", volume["title"], "")
            volume = next(volumes, None)
        append("chapter", chapter["title"], body if i == idx else chapter["text"])
    title = name + " · 修订"
    service.db.create_book(book_id=key, source_url=url, directory_url=url, title=title,
                           author="", status="completed", chapters=rows, complete_snapshot=True)
    mapping = [dict(chapter=r["idx"], revision=chapter_revision(r))
               for r in service.db.get_all_chapters(key) if r["kind"] == "chapter"]
    return dict(copy_id=key, title=title, mapping=mapping)


def predict_book(service, rows, payload):
    from synthesis.src.novel_tts.frontend.speech import predict
    from synthesis.src.novel_tts.services import book_import, markup_config

    folder = Path(os.getenv("EBOOK_TTS_DATA_DIR") or service.data_dir / "synthesis")
    try:
        cfg = json.loads((folder / "readaloud/inline-markup.json").read_text("utf8"))
    except (ValueError, OSError):
        cfg = {}
    engines, _, quotes, _ = markup_config._normalize(cfg, strict=False)
    engine = os.getenv("NOVEL_TTS_ENGINE", "qwen3tts").lower()
    revisions = {}

    def chapters():
        for row in rows:
            revisions[row["idx"]] = chapter_revision(row)
            yield row["idx"], row["title"], book_import.chapter_sentences({"text": row["content"]})

    try:
        result = predict(chapters(), payload.get("minimum"), payload.get("maximum"),
                       split_markup=engines.get(engine, False), split_dialogue=quotes.get(engine, True))
        for group in result["groups"]:
            for sample in group["samples"]:
                sample["revision"] = revisions[sample["chapter"]]
        return result
    except ValueError as exc:
        raise ApiError(str(exc), 400) from exc


def search_book(book_id, rows, payload):
    import regex

    pattern = payload.get("pattern")
    replacement = payload.get("replacement", "")
    mode = payload.get("mode", "literal")
    if (not isinstance(pattern, str) or not pattern or not isinstance(replacement, str)
            or mode not in ("literal", "regex")):
        raise ApiError("请填写查找内容并选择文字或正则模式。", 400)
    digest = hashlib.sha256(json.dumps([book_id, pattern, replacement, mode]).encode())
    selected = payload.get("selected")
    if "selected" in payload:
        if (not isinstance(selected, list) or not selected
                or any(type(i) is not int or i < 0 for i in selected)):
            raise ApiError("请选择要替换的匹配项。", 400)
        selected = set(selected)
    changes = []
    samples = []
    preview_limit = 100 if payload.get("limit_preview") is True else None
    count = 0
    deadline = time.monotonic() + 20
    try:
        compiled = regex.compile(pattern, regex.MULTILINE) if mode == "regex" else regex.compile(regex.escape(pattern))
        for row in rows:
            text = row["content"]
            digest.update(json.dumps([row["id"], row["idx"], text], ensure_ascii=False).encode())
            revision = None
            pieces = []
            pos = 0
            size = 0
            for match in compiled.finditer(text, timeout=2):
                if time.monotonic() > deadline:
                    raise TimeoutError
                start, end = match.span()
                if start == end:
                    raise ApiError("不支持匹配空字符串，请收紧查找条件。", 400)
                value = match.expand(replacement) if mode == "regex" else replacement
                count += 1
                if selected is not None and count - 1 not in selected:
                    continue
                size += start - pos + len(value)
                if size > max(2_000_000, len(text) * 10):
                    raise ApiError("替换后章节过大，请检查替换内容。", 400)
                pieces.extend((text[pos:start], value))
                pos = end
                if selected is None and (preview_limit is None or count <= preview_limit):
                    if revision is None:
                        revision = chapter_revision(row)
                    samples.append(dict(chapter=row["idx"], revision=revision, offset=start,
                                        title=row["title"], before=text[max(0, start-5):start],
                                        text=text[start:end], after=text[end:end+5], value=value))
            if pos:
                pieces.append(text[pos:])
                result = "".join(pieces)
                if result != text:
                    changes.append((row["idx"], result, len(re.sub(r"\s", "", result))))
    except TimeoutError as exc:
        raise ApiError("匹配超时，请简化表达式。", 400) from exc
    except (regex.error, IndexError, ValueError, OverflowError, RecursionError) as exc:
        raise ApiError(f"表达式或替换内容无效，{exc}", 400) from exc
    if selected is not None and max(selected) >= count:
        raise ApiError("匹配项已变化，请重新查找。", 409)
    return dict(count=count, samples=samples, revision=digest.hexdigest(), changed=len(changes)), changes


def run(service, action, payload):
    ids = payload.get("book_ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i for i in ids):
        raise ApiError("请至少选择一本书。", 400)
    if action == "replace" and (len(ids) != 1 or payload.get("confirm") is not True):
        raise ApiError("请在查找后逐本确认替换。", 400)
    if action == "replace" and payload.get("limit_preview") is True:
        if "selected" not in payload and payload.get("replace_all") is not True:
            raise ApiError("请勾选预览项或确认替换全部匹配。", 400)
        if isinstance(payload.get("selected"), list) and any(
                type(i) is int and i >= 100 for i in payload["selected"]):
            raise ApiError("只能勾选预览范围内的匹配项。", 400)
    results = []
    for key in dict.fromkeys(ids):
        book = service.db.get_book(key)
        if not book:
            raise ApiError("书籍不存在，请刷新书库。", 404)
        rows = [row for row in service.db.get_all_chapters(key)
                if row["kind"] == "chapter" and row.get("content")]
        if action == "predict":
            info = predict_book(service, rows, payload)
        else:
            info, changes = search_book(key, rows, payload)
            if action == "replace":
                if service.db.active_tasks_for_book(key):
                    raise ApiError("该书正有任务运行，请稍后重新查找。", 409)
                if info["revision"] != payload.get("revision"):
                    raise ApiError("正文或替换条件已变化，请重新查找。", 409)
                if any(not text.strip() for _, text, _ in changes):
                    raise ApiError("替换将清空整章正文，请修改条件。", 400)
                if changes:
                    backup = service._backup_before_preprocess([book])
                    if not backup:
                        raise ApiError("无法创建备份，未替换。", 500)
                    shelf = getattr(service, "reader_shelf", None)
                    if shelf:
                        from reader_app import edit_audio
                        bridge = edit_audio.before_cleaning(shelf, key)
                    service.db.save_chapter_cleaning_results(
                        key, changes, history_rule=(payload.get("mode", "literal"),
                                                    payload["pattern"], payload.get("replacement", "")))
                    info["simplified_invalidated"] = service._invalidate_simplified(key)
                    if shelf and bridge:
                        edit_audio.after_cleaning(shelf, key, bridge)
                    info["backup_dir"] = backup.relative_to(service.data_dir).as_posix()
        results.append(dict(book_id=key, name=book["title"], **info))
    return {"results": results}
