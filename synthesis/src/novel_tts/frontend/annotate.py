"""带注音的中间表示（L3-L4 的输出，供引擎适配器消费）。"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import clean, g2p, normalize, segment


@dataclass
class AnnotatedChar:
    char: str
    pinyin: str | None = None
    confidence: float = 1.0
    source: str = "default"


@dataclass
class AnnotatedSegment:
    text: str
    chars: list[AnnotatedChar]
    pause_after_ms: int = 200
    style: str = "narration"


@dataclass
class AnnotatedText:
    segments: list[AnnotatedSegment]
    warnings: list[str] = field(default_factory=list)
    raw: str = ""


def annotate(text: str) -> AnnotatedText:
    cleaned = clean.clean_text(text)
    normalized = normalize.normalize_for_speech(cleaned)
    sentences = segment.split_sentences(normalized)
    segs: list[AnnotatedSegment] = []
    warnings: list[str] = []
    for sent in sentences:
        chars = [
            AnnotatedChar(char=item["char"], pinyin=item["pinyin"], source="pypinyin" if item["pinyin"] else "default")
            for item in g2p.pinyin_list(sent)
        ]
        segs.append(AnnotatedSegment(text=sent, chars=chars, pause_after_ms=segment.pause_after_ms(sent)))
    if not g2p.available():
        warnings.append("pypinyin 不可用：注音已降级，引擎仍可直接读文本")
    return AnnotatedText(segments=segs, warnings=warnings, raw=normalized)
