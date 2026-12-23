"""语料预览与实际合成共用的文本前端，无需加载模型或音频依赖。"""
from __future__ import annotations

import random
from dataclasses import dataclass, field

from . import clean, markup, normalize


@dataclass
class SpeechPart:
    """一次引擎合成的最小片段：文本 + 该片段生效的情绪标签。"""

    text: str
    emotion: str | None = None
    #: ``dialogue`` / ``narration``（按对白旁白切分时写入）；None 表示未分类。
    kind: str | None = None


@dataclass
class SpeechUnit:
    """对外仍是一个句子/时间轴单元；内部可拆成多个带情绪的片段。"""

    text: str
    parts: list[SpeechPart] = field(default_factory=list)


def _has_speakable(text: str) -> bool:
    return any(ch.isalnum() for ch in text)


def _unit_from_parts(items: list[markup.MarkupPart]) -> SpeechUnit | None:
    """把带情绪归属的字符流规整成 SpeechUnit。

    空白按字符级归一化，保证 ``unit.text == "".join(part.text)``；没有可发声
    字符的片段（孤立引号、标点、空白）合并到相邻片段，避免单独送给引擎，
    也避免切分后丢失或重复文本。
    """
    normalized: list[tuple[str, str | None, str | None]] = []
    seen_nonspace = False
    pending_space_emotion: str | None = None
    pending_space_kind: str | None = None
    has_pending_space = False
    for item in items:
        for ch in item.text:
            if ch.isspace():
                if not seen_nonspace:
                    continue
                if not has_pending_space:
                    pending_space_emotion = item.emotion
                    pending_space_kind = item.kind
                    has_pending_space = True
                continue
            if has_pending_space:
                normalized.append((" ", pending_space_emotion, pending_space_kind))
                pending_space_emotion = None
                pending_space_kind = None
                has_pending_space = False
            normalized.append((ch, item.emotion, item.kind))
            seen_nonspace = True
    if not normalized:
        return None
    plain = "".join(ch for ch, _, _ in normalized)
    if not _has_speakable(plain):
        return None

    parts: list[SpeechPart] = []
    for ch, emotion, kind in normalized:
        if parts and parts[-1].emotion == emotion and parts[-1].kind == kind:
            parts[-1].text += ch
        else:
            parts.append(SpeechPart(text=ch, emotion=emotion, kind=kind))

    merged: list[SpeechPart] = []
    pending_prefix = ""
    for part in parts:
        if not _has_speakable(part.text):
            if merged:
                merged[-1].text += part.text
            else:
                pending_prefix += part.text
            continue
        text = pending_prefix + part.text
        pending_prefix = ""
        if (
            merged
            and merged[-1].emotion == part.emotion
            and merged[-1].kind == part.kind
        ):
            merged[-1].text += text
        else:
            merged.append(SpeechPart(text=text, emotion=part.emotion, kind=part.kind))
    if pending_prefix and merged:
        merged[-1].text += pending_prefix
    if not merged:
        return None
    return SpeechUnit(
        text="".join(part.text for part in merged),
        parts=merged,
    )


def _unit_from_marked_sentence(
    raw_sentence: str,
    *,
    split_markup: bool = True,
    split_dialogue: bool = False,
    legacy: bool = False,
) -> SpeechUnit | None:
    """把一个分句转成可合成单元；返回的 ``text`` 已不含标记。

    ``split_markup=False`` 时只剥离已知标签，不分析情绪、不按标签切段：
    用于不支持 instruct 的引擎，整句始终是一个合成单元。
    """
    raw = (raw_sentence or "").strip()
    if not raw:
        return None
    if not split_markup:
        items = (
            markup.split_dialogue_parts(markup.strip_inline_markup(raw), legacy=legacy)
            if split_dialogue
            else [markup.MarkupPart(text=markup.strip_inline_markup(raw), emotion=None)]
        )
        return _unit_from_parts(items)
    parsed = markup.parse_inline_markup(raw)
    if split_dialogue and not parsed.events:
        # 没有内联标签时，按完整对白 / 旁白边界切分；有标签时以标签作用域为准。
        return _unit_from_parts(markup.split_dialogue_parts(parsed.plain_text, legacy=legacy))
    return _unit_from_parts(parsed.parts)


def _prepared_sentences(sentences: list[str]) -> list[tuple[int, str]]:
    prepared: list[tuple[int, str]] = []
    for i, raw in enumerate(sentences or []):
        text = (raw or "").strip()
        if not text:
            continue
        cleaned = clean.clean_text(text) or text
        normalized = normalize.normalize_for_speech(cleaned).strip() or cleaned
        prepared.append((i, normalized))
    return prepared


def predict(chapters, minimum, maximum, *, split_markup=False, split_dialogue=True):
    """按章节和原文顺序计数，每档等概率无放回抽样，按来源位置展示。上下文不跨章。"""
    if type(minimum) is not int or type(maximum) is not int or not 0 <= minimum <= maximum:
        raise ValueError("字数范围应为非负整数，最少字数不能超过最多字数")
    count = total = 0
    buckets = {}
    for index, title, sentences in chapters:
        parts = []
        for _, text in _prepared_sentences(sentences):
            unit = _unit_from_marked_sentence(
                text, split_markup=split_markup, split_dialogue=split_dialogue
            )
            if unit:
                parts.extend(part.text for part in unit.parts)
        total += len(parts)
        joined = "".join(parts)
        pos = 0
        for text in parts:
            size = sum(ch.isalnum() for ch in text)
            end = pos + len(text)
            if minimum <= size <= maximum:
                count += 1
                group = buckets.setdefault(size, dict(length=size, count=0, samples=[]))
                group["count"] += 1
                n = group["count"]
                slot = n - 1 if n <= 100 else random.randrange(n)
                if slot < 100:
                    sample = dict(chapter=index, title=title, length=size, text=text,
                                  before=joined[max(0, pos - 5):pos], after=joined[end:end + 5],
                                  position=count)
                    if n <= 100:
                        group["samples"].append(sample)
                    else:
                        group["samples"][slot] = sample
            pos = end
    groups = [buckets[k] for k in sorted(buckets)]
    for group in groups:
        group["samples"].sort(key=lambda row: row["position"])
    return dict(count=count, total=total, groups=groups,
                samples=groups[0]["samples"] if len(groups) == 1 else [])
