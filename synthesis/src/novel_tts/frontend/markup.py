"""内联情绪标记（Inline Markup）与对话情绪分析。

标记语法只使用方括号包围的已知情绪标签，例如::

    I couldn't believe it. [excited] We actually won! [sad] But it meant leaving everyone behind

规则：

* 已知标签从出现位置生效；在双引号内时到该双引号结束，在双引号外时到本句结束。
* 标签不是朗读内容，合成前会被剥离。
* 未登记的 ``[xxx]`` 原样保留，避免误删正文里的方括号。
* 自动分析只处理双引号（“”、"..."、「」、『』）内的对白；正文旁白不加标签。
* 自动分析会参考上一句、本句和下一句，优先采用本句的旁白提示（如“怒吼道”）、
  对白本身的语气词与标点，并用相邻语句的上下文做低权重补充。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from . import segment
from .clean import clean_text

MARKUP_VERSION = 2
DOC_FILENAME = "内联情绪标记规范.md"
DOC_RELATIVE_PATH = f"docs/{DOC_FILENAME}"
MIN_EMOTION_SCORE = 1.0
CONTEXT_WEIGHT = 0.6


@dataclass(frozen=True)
class EmotionSpec:
    id: str
    label: str
    instruction: str
    description: str
    examples: tuple[str, ...]


# 顺序既是文档顺序，也是同分时的优先顺序。
EMOTIONS: tuple[EmotionSpec, ...] = (
    EmotionSpec(
        id="happy",
        label="开心",
        instruction="Speak with a bright, cheerful, smiling tone.",
        description="轻盈、愉快、带笑意；适合好消息、轻松打趣。",
        examples=("今天天气真好！", "太好了，我等你好久了。"),
    ),
    EmotionSpec(
        id="sad",
        label="悲伤",
        instruction="Speak softly with a melancholic, downcast and sorrowful tone.",
        description="低沉、缓慢、带失落感；适合告别、遗憾、道歉。",
        examples=("对不起，我必须离开。", "原来最后还是只剩下我一个人。"),
    ),
    EmotionSpec(
        id="excited",
        label="兴奋",
        instruction="Speak with high energy, eagerness and elated excitement.",
        description="高能量、语速略快、情绪上扬；适合胜利、惊喜、期待。",
        examples=("我们赢了！", "真的吗？我马上就到！"),
    ),
    EmotionSpec(
        id="angry",
        label="愤怒",
        instruction="Speak with a forceful, heated and frustrated tone.",
        description="重音明确、带压迫感；适合争执、斥责、威胁。",
        examples=("滚出去！", "你怎么敢这样对我！"),
    ),
    EmotionSpec(
        id="calm",
        label="平静",
        instruction="Speak in a calm, steady and gentle tone.",
        description="稳定、克制、让人安心；适合安慰、解释、日常对话。",
        examples=("没关系，慢慢来。", "别担心，我在这里。"),
    ),
    EmotionSpec(
        id="dramatic",
        label="戏剧化",
        instruction="Speak with heightened theatrical tension and deliberate pauses.",
        description="停顿明显、张力强；适合宣言、关键转折、命运感台词。",
        examples=("从今天起，一切都将改变。", "这是最后一次机会。"),
    ),
    EmotionSpec(
        id="news",
        label="新闻播报",
        instruction="Speak like a clear, authoritative news anchor.",
        description="清晰、客观、有播报感；适合公告、报道、正式说明。",
        examples=("据悉，新的政策将于下月实施。", "本台消息，发布会已经结束。"),
    ),
    EmotionSpec(
        id="proud",
        label="自豪",
        instruction="Speak with a confident, self-assured and proud tone.",
        description="自信、稳稳上扬、带成就感；适合展示成果、赢得认可。",
        examples=("这是我应得的。", "看，我做到了。"),
    ),
    EmotionSpec(
        id="gloomy",
        label="阴郁",
        instruction="Speak in a low, brooding and somber tone.",
        description="暗淡、压抑、偏冷；适合沉重氛围、绝望或压抑独白。",
        examples=("夜色沉了下来，一切都没有声音。", "这里早就没有希望了。"),
    ),
)

_EMOTION_BY_ID = {spec.id: spec for spec in EMOTIONS}
_EMOTION_ORDER = {spec.id: index for index, spec in enumerate(EMOTIONS)}
_TAG_RE = re.compile(r"[\[［]\s*([A-Za-z][A-Za-z0-9_-]*)\s*[\]］]")

_OPEN_QUOTES = {
    "“": "”",
    "「": "」",
    "『": "』",
    '"': '"',
}
_CLOSE_QUOTES = {v: k for k, v in _OPEN_QUOTES.items() if k != v}
_SENTENCE_PUNCT = "。！？!?…‥"
_SPEECH_VERB_WORDS = (
    r"说道|说|问道|问|答道|答|喊道|喊|叫道|叫|吼道|吼|笑道|笑|怒道|怒|"
    r"骂道|骂|念道|念|叹道|叹|喝道|喝|嚷道|嚷|呼道|呼|吟道|吟|"
    r"低语|喃喃|嘀咕|嘟囔"
)
_SPEECH_VERB_END_RE = re.compile(
    rf"(?P<verb>{_SPEECH_VERB_WORDS}|道)$"
)
_SPEECH_SUFFIX_RE = re.compile(
    rf"^[，,]?\s*[\u4e00-\u9fff]{{0,4}}(?P<verb>{_SPEECH_VERB_WORDS}|道)"
)
# 这些字前面的“道”通常不是“说道”的“道”（知道 / 难道 / 味道 …）。
_NON_SPEECH_DAO_PREFIX = set("知难味街门频报公霸厚人通轨")
# 单字动词常见非“说话”用法：名叫/叫做/称叫、学问、想念、吃喝…
_NON_SPEECH_VERB_PREFIX = {
    "叫": set("名做称字"),
    "问": set("学"),
    "念": set("想惦思"),
    "喝": set("吃"),
}


def _speech_verb_match_ok(raw: str, match: re.Match[str]) -> bool:
    """排除“名叫 / 叫做 / 知道 / 学问”等不是说话动词的假阳性。"""
    verb = match.group("verb")
    start = match.start("verb")
    prev = raw[start - 1] if start > 0 else ""
    if verb == "道":
        return prev not in _NON_SPEECH_DAO_PREFIX
    return prev not in _NON_SPEECH_VERB_PREFIX.get(verb, set())


def _speakable_units(text: str) -> int:
    return sum(1 for ch in (text or "") if ch.isalnum())


def _merge_tiny_narration_parts(parts: list["MarkupPart"]) -> list["MarkupPart"]:
    """合并只有两三个字的旁白碎片，避免孤立合成时模型拖长/失控。

    例如 ``“A”，笑道：“B”`` 里的 ``，笑道：`` 只有 2 个可发声字，单独送引擎
    很容易超时或变调；并入相邻片段后语义完整，也减少合成片段数。
    """
    if len(parts) <= 1:
        return parts
    out: list["MarkupPart"] = []
    for part in parts:
        tiny_narration = (
            part.kind == "narration" and _speakable_units(part.text) <= 2
        )
        if tiny_narration and out:
            prev = out[-1]
            out[-1] = MarkupPart(
                text=prev.text + part.text,
                emotion=prev.emotion or part.emotion,
                kind=prev.kind,
            )
        else:
            out.append(part)
    if len(out) >= 2:
        first = out[0]
        if first.kind == "narration" and _speakable_units(first.text) <= 2:
            second = out[1]
            out[1] = MarkupPart(
                text=first.text + second.text,
                emotion=first.emotion or second.emotion,
                kind=second.kind,
            )
            out.pop(0)
    return out


_DIALOGUE_SEP_PUNCT = set("，,、；;：:。！？!?…‥")


def _move_leading_punctuation(
    piece: str, parts: list["MarkupPart"]
) -> str:
    """把紧跟在引号后的逗号/句号等并入前一个对白片段。

    引号外紧跟的标点语法上属于外层叙述，但放到下一个片段开头会形成
    ``，名叫`` 这种以标点开头的碎片；并入前一对白既保留原文顺序，也让
    下一片段从完整词语开始，TTS 更稳定。
    """
    if not piece or not parts or parts[-1].kind != "dialogue":
        return piece
    i = 0
    while i < len(piece) and piece[i].isspace():
        i += 1
    if i >= len(piece) or piece[i] not in _DIALOGUE_SEP_PUNCT:
        return piece
    j = i
    while j < len(piece) and (piece[j] in _DIALOGUE_SEP_PUNCT or piece[j].isspace()):
        j += 1
    prev = parts[-1]
    parts[-1] = MarkupPart(
        text=prev.text + piece[:j],
        emotion=prev.emotion,
        kind=prev.kind,
    )
    return piece[j:]


@dataclass
class MarkupEvent:
    offset: int
    end: int
    emotion: str
    order: int


@dataclass
class MarkupPart:
    text: str
    emotion: str | None = None
    #: ``dialogue`` = 完整双引号对白；``narration`` = 旁白；None = 未分类/混合。
    kind: str | None = None


@dataclass
class ParsedMarkup:
    plain_text: str
    parts: list[MarkupPart]
    events: list[MarkupEvent] = field(default_factory=list)
    unknown_tags: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)

    @property
    def has_markup(self) -> bool:
        return bool(self.events)


@dataclass
class MarkedSegment:
    """按 TTS 分句规则切开的纯文本片段，以及片段内的情绪分段。"""

    text: str
    parts: list[MarkupPart] = field(default_factory=list)


@dataclass
class EmotionDecision:
    emotion: str | None
    confidence: float
    scores: dict[str, float]
    reason: str
    signals: list[str] = field(default_factory=list)
    source: str = "none"


@dataclass
class DialogueAnalysis:
    text: str
    marked_text: str
    emotion: str | None
    confidence: float
    reason: str
    source: str
    scores: dict[str, float]
    already_marked: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "marked_text": self.marked_text,
            "emotion": self.emotion,
            "tag": self.emotion,
            "marker": f"[{self.emotion}]" if self.emotion else None,
            "confidence": self.confidence,
            "reason": self.reason,
            "source": self.source,
            "scores": self.scores,
            "already_marked": self.already_marked,
        }


@dataclass
class SentenceAnalysis:
    index: int
    text: str
    marked_text: str
    kind: str
    emotion: str | None
    emotions: list[str]
    confidence: float
    reason: str
    source: str
    previous: str
    next: str
    dialogues: list[DialogueAnalysis] = field(default_factory=list)
    scores: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "text": self.text,
            "marked_text": self.marked_text,
            "kind": self.kind,
            "delivery": self.kind,
            "emotion": self.emotion,
            "emotions": self.emotions,
            "confidence": self.confidence,
            "reason": self.reason,
            "source": self.source,
            "previous": self.previous,
            "next": self.next,
            "scores": self.scores,
            "dialogues": [item.to_dict() for item in self.dialogues],
        }


@dataclass
class InlineMarkupResult:
    original_text: str
    annotated_text: str
    plain_text: str
    sentences: list[SentenceAnalysis]
    tags: list[str]
    unknown_tags: list[str] = field(default_factory=list)
    version: int = MARKUP_VERSION

    @property
    def changed(self) -> bool:
        return self.annotated_text != self.original_text

    def to_dict(self) -> dict[str, Any]:
        return {
            "original_text": self.original_text,
            "annotated_text": self.annotated_text,
            "marked_text": self.annotated_text,
            "plain_text": self.plain_text,
            "changed": self.changed,
            "tags": self.tags,
            "unknown_tags": self.unknown_tags,
            "version": self.version,
            "sentences": [item.to_dict() for item in self.sentences],
        }


@dataclass
class DialogueSpan:
    start: int
    end: int
    opener: str
    closer: str


def emotion_ids() -> list[str]:
    return [spec.id for spec in EMOTIONS]


def get_emotion(tag: str | None) -> EmotionSpec | None:
    if not tag:
        return None
    return _EMOTION_BY_ID.get(str(tag).strip().lower())


def emotion_instruction(tag: str | None) -> str:
    spec = get_emotion(tag)
    return spec.instruction if spec else ""


def _known_tag_from_match(match: re.Match[str]) -> str | None:
    name = (match.group(1) or "").strip().lower()
    return name if name in _EMOTION_BY_ID else None


def _scan_quote_depth(chars: list[str]) -> dict[str, Any]:
    """只依赖 quote/bracket 配对，返回逐字符前后深度；不平衡时仍返回已扫描部分。"""
    return segment._scan_structure(chars)  # noqa: SLF001


def _event_scope_end(
    chars: list[str],
    info: dict[str, Any],
    start: int,
    depth: int,
) -> int:
    n = len(chars)
    if start >= n:
        return n
    if depth > 0:
        # 在引号/括号内：作用到对应闭合符之前（闭合符本身不朗读）。
        for j in range(start, n):
            if info["depthBefore"][j] == depth and info["depthAfter"][j] < depth:
                return j
        return n
    # 在引号外：作用到当前句末标点之后；没有句末标点时到行尾。
    for j in range(start, n):
        if info["depthBefore"][j] != 0:
            continue
        ch = chars[j]
        if ch in "\n\r":
            return j
        if ch in "。！？!?…；;.":
            k = j + 1
            while (
                k < n
                and info["depthBefore"][k] == 0
                and info["depthAfter"][k] == 0
                and chars[k] in "。！？!?…；;."
            ):
                k += 1
            return k
    return n


def _enclosing_quote_bounds(
    chars: list[str],
    info: dict[str, Any],
    offset: int,
    depth: int,
) -> tuple[int | None, int | None]:
    """返回 offset 所在最内层引号的 (开引号下标, 闭引号下标)。

    只处理引号，不处理普通括号；找不到时返回 ``(None, None)``。
    """
    if depth <= 0:
        return None, None
    opener: int | None = None
    for i in range(min(offset, len(chars)) - 1, -1, -1):
        if info["depthBefore"][i] == depth - 1 and info["depthAfter"][i] == depth:
            if chars[i] in _OPEN_QUOTES:
                opener = i
            break
    closer: int | None = None
    for j in range(offset, len(chars)):
        if info["depthBefore"][j] == depth and info["depthAfter"][j] < depth:
            if chars[j] in _CLOSE_QUOTES or chars[j] == '"':
                closer = j
            break
    return opener, closer


def parse_inline_markup(text: str) -> ParsedMarkup:
    """剥离已知内联标签，返回带情绪归属的纯文本分段。"""
    raw = "" if text is None else str(text)
    plain_chars: list[str] = []
    raw_events: list[tuple[int, int, str]] = []
    unknown: list[str] = []
    pos = 0
    order = 0
    for match in _TAG_RE.finditer(raw):
        plain_chars.extend(raw[pos : match.start()])
        tag = _known_tag_from_match(match)
        if tag is None:
            plain_chars.extend(match.group(0))
            unknown.append(match.group(0))
        else:
            raw_events.append((len(plain_chars), order, tag))
            order += 1
        pos = match.end()
    plain_chars.extend(raw[pos:])
    plain = "".join(plain_chars)

    chars = list(plain)
    info = _scan_quote_depth(chars)
    events: list[MarkupEvent] = []
    for offset, event_order, tag in raw_events:
        depth = int(info["depthBefore"][offset]) if offset < len(chars) else 0
        end = _event_scope_end(chars, info, offset, depth)
        start = offset
        if depth > 0:
            opener, closer = _enclosing_quote_bounds(chars, info, offset, depth)
            if opener is not None:
                # 标签在引号内容最前面（自动标记就是这种情况）时，开引号也属于
                # 该对白片段，否则它会单独落在前一个旁白片段尾部。
                if not plain[opener + 1 : offset].strip():
                    start = opener
            if closer is not None:
                # 闭引号同样归入对白片段，避免出现只有引号的孤立片段。
                end = max(end, closer + 1)
        if end > start:
            events.append(MarkupEvent(offset=start, end=end, emotion=tag, order=event_order))

    # 计算每个区间最终生效的标签：起点最晚者覆盖早先标签；同起点时后写者优先。
    bounds = {0, len(chars)}
    for event in events:
        bounds.add(event.offset)
        bounds.add(event.end)
    sorted_bounds = sorted(b for b in bounds if 0 <= b <= len(chars))
    parts: list[MarkupPart] = []
    for left, right in zip(sorted_bounds, sorted_bounds[1:]):
        if right <= left:
            continue
        active = [
            event
            for event in events
            if event.offset <= left and event.end >= right and event.offset < event.end
        ]
        chosen = max(active, key=lambda item: (item.offset, item.order)) if active else None
        piece = plain[left:right]
        if not piece:
            continue
        emotion = chosen.emotion if chosen else None
        if parts and parts[-1].emotion == emotion:
            parts[-1].text += piece
        else:
            parts.append(MarkupPart(text=piece, emotion=emotion))

    used_tags: list[str] = []
    for event in sorted(events, key=lambda item: item.offset):
        if event.emotion not in used_tags:
            used_tags.append(event.emotion)
    return ParsedMarkup(
        plain_text=plain,
        parts=parts,
        events=events,
        unknown_tags=unknown,
        tags=used_tags,
    )


def strip_inline_markup(text: str) -> str:
    """只去掉已知情绪标签，未知方括号内容保留。"""
    raw = "" if text is None else str(text)

    def _replace(match: re.Match[str]) -> str:
        return "" if _known_tag_from_match(match) else match.group(0)

    # 只做标签剥离，不分析作用域；引擎不支持 instruct 时也用它安全跳过语气处理。
    return _TAG_RE.sub(_replace, raw)


def split_marked_segments(marked_text: str) -> list[MarkedSegment]:
    """先按全文解析标签作用域，再按项目的 TTS 分句规则切开。

    与“先切句、再在每句里解析标签”不同，这个函数会先保留全文的标签
    作用域（例如 ``[sad] 他低下头，眼泪滑落。`` 的悲伤覆盖整句两个分句），
    适合朗读合成入口使用。
    """
    parsed = parse_inline_markup(marked_text)
    sentences = segment.split_sentences(parsed.plain_text)
    if not sentences:
        return []
    runs: list[tuple[int, int, str | None]] = []
    offset = 0
    for part in parsed.parts:
        runs.append((offset, offset + len(part.text), part.emotion))
        offset += len(part.text)
    located = _locate_sentence_spans(parsed.plain_text, sentences)
    out: list[MarkedSegment] = []
    for start, end, sentence in located:
        parts: list[MarkupPart] = []
        for run_start, run_end, emotion in runs:
            left = max(start, run_start)
            right = min(end, run_end)
            if right <= left:
                continue
            piece = parsed.plain_text[left:right]
            if not piece:
                continue
            if parts and parts[-1].emotion == emotion:
                parts[-1].text += piece
            else:
                parts.append(MarkupPart(text=piece, emotion=emotion))
        out.append(MarkedSegment(text=sentence, parts=parts))
    return out


# ---------------------------------------------------------------------------
# 情绪分析
# ---------------------------------------------------------------------------


_CUE_PATTERNS: dict[str, tuple[tuple[str, float], ...]] = {
    "happy": (
        (r"开心|高兴|快乐|幸福|太好了|好棒|真好|真棒|太棒了|喜欢|谢谢|哈哈|嘻嘻|耶", 1.6),
        (r"笑|微笑|笑眯眯|笑得|笑意", 1.0),
        (
            r"\b(?:happy|glad|delighted|wonderful|great|awesome|lovely|yay|haha|"
            r"laugh(?:ing)?|smil(?:e|ing)|thank(?:s| you))\b",
            1.5,
        ),
    ),
    "sad": (
        (r"难过|伤心|悲伤|哭|泪|哽咽|遗憾|失去|离开|走了|对不起|舍不得|心碎|孤独", 1.6),
        (r"低下头|低头|叹了口气|叹气|落寞|只剩", 1.0),
        (
            r"\b(?:sad|sorry|cry(?:ing)?|tears?|heartbroken|goodbye|alone|"
            r"leaving|left behind|can'?t believe|couldn'?t believe|miss (?:you|him|her|them))\b",
            1.5,
        ),
    ),
    "excited": (
        (r"太棒|太好了|终于|赢了|成功|万岁|激动|兴奋|迫不及待|等不及|简直|冲啊", 1.6),
        (r"耶|哇|我们赢了|做到了", 1.5),
        (
            r"\b(?:excited|thrilled|can'?t wait|finally|we (?:did it|won)|won|"
            r"win|winning|amazing|incredible|unbelievable)\b",
            1.5,
        ),
    ),
    "angry": (
        (r"生气|愤怒|气愤|恼火|混蛋|滚出去|闭嘴|可恶|该死|恨|受不了|凭什么|绝不放过|咬牙|怒吼|咆哮|厉声", 2.0),
        (r"滚|怒|吼|骂", 1.0),
        (
            r"\b(?:angry|furious|mad|hate|damn|shut up|get out|how dare|"
            r"ridiculous|unacceptable|never forgive)\b",
            1.7,
        ),
    ),
    "calm": (
        (r"平静|冷静|安静|轻声|低声|慢慢|别怕|别担心|没关系|没事|放心|耐心|稳稳", 1.5),
        (r"好的|可以|没关系|不急", 1.0),
        (
            r"\b(?:calm|quietly|softly|gently|slowly|it'?s okay|it'?s fine|"
            r"don'?t worry|take your time|no problem|relax)\b",
            1.5,
        ),
    ),
    "dramatic": (
        (r"命运|注定|永远|绝不|必须|真相|秘密|世界|一切|生死|最后|此刻|改变", 1.2),
        (r"听着|记住|从今天起|这是最后一次", 1.4),
        (
            r"\b(?:destiny|forever|never|truth|everything|the world|final|"
            r"listen to me|from now on)\b",
            1.3,
        ),
    ),
    "news": (
        (r"据报道|据悉|消息|宣布|公布|记者|新闻|今日电|今日讯|今日快讯|今日要闻|目前|官方|发言人|通报", 1.8),
        (r"本台|最新|发布会|通告", 1.2),
        (
            r"\b(?:report(?:ed|s)?|news|announc(?:e|ed|ement)|according to|"
            r"officials?|today|spokesperson|statement)\b",
            1.7,
        ),
    ),
    "proud": (
        (r"骄傲|自豪|得意|我做到了|应得|不愧|争气|骄傲地|引以为傲", 2.0),
        (r"做到了|成功|赢了|当然", 1.0),
        (
            r"\b(?:proud|pride|did it|deserve|of course|achieved|"
            r"accomplished|best)\b",
            1.6,
        ),
    ),
    "gloomy": (
        (r"阴郁|阴沉|黑暗|阴冷|绝望|孤独|沉重|死寂|枯萎|荒凉|凄凉|夜色|冷风|空洞|无助", 1.6),
        (r"没有希望|一切都结束了|没有人|静得可怕", 1.5),
        (
            r"\b(?:gloomy|dark|darkness|cold|lonely|hopeless|empty|"
            r"silence|silent|desolate|bleak|night fell)\b",
            1.5,
        ),
    ),
}

_COMPILED_CUES: dict[str, tuple[tuple[re.Pattern[str], float], ...]] = {
    emotion: tuple(
        (re.compile(pattern, re.IGNORECASE), weight)
        for pattern, weight in patterns
    )
    for emotion, patterns in _CUE_PATTERNS.items()
}


def _cue_scores(text: str) -> dict[str, float]:
    scores = {spec.id: 0.0 for spec in EMOTIONS}
    if not text:
        return scores
    for emotion, patterns in _COMPILED_CUES.items():
        total = 0.0
        seen: set[str] = set()
        for regex, weight in patterns:
            for match in regex.finditer(text):
                found = match.group(0, 1) if match.lastindex else match.group(0)
                key = (found or "").lower()
                if key in seen:
                    continue
                seen.add(key)
                total += weight
        scores[emotion] += total
    return scores


def _add_scores(target: dict[str, float], source: dict[str, float], factor: float) -> None:
    for emotion, value in source.items():
        target[emotion] = target.get(emotion, 0.0) + value * factor


def _top_signal_details(text: str, factor: float) -> list[str]:
    details: list[str] = []
    for emotion, patterns in _COMPILED_CUES.items():
        for regex, weight in patterns:
            for match in regex.finditer(text):
                details.append(f"{emotion}:{match.group(0)}")
                if len(details) >= 8:
                    return details
    return details


def _score_dialogue(
    dialogue: str,
    narration: str,
    previous: str,
    next_text: str,
) -> EmotionDecision:
    scores = {spec.id: 0.0 for spec in EMOTIONS}
    # 本句对白 + 本句引号外旁白，是判断当前说话方式的主要依据。
    _add_scores(scores, _cue_scores(dialogue), 1.0)
    _add_scores(scores, _cue_scores(narration), 1.0)
    # 前后句只做补充，避免远处的情节词压过本句提示。
    _add_scores(scores, _cue_scores(previous), CONTEXT_WEIGHT)
    _add_scores(scores, _cue_scores(next_text), CONTEXT_WEIGHT * 0.8)

    bangs = dialogue.count("!") + dialogue.count("！")
    if bangs:
        scores["excited"] += 0.35 * min(2, bangs)
        scores["angry"] += 0.2 * min(2, bangs)
    if "……" in dialogue or "..." in dialogue or "…" in dialogue:
        scores["sad"] += 0.25
        scores["gloomy"] += 0.15
        scores["calm"] += 0.1
    if re.search(r"\b[A-Z]{3,}\b", dialogue):
        scores["excited"] += 0.3
    if re.search(r"(?:\?|？).*(?:\?|？)", dialogue):
        scores["excited"] += 0.15

    ranked = sorted(
        scores.items(),
        key=lambda item: (-item[1], _EMOTION_ORDER.get(item[0], 999)),
    )
    best, best_score = ranked[0] if ranked else (None, 0.0)
    if not best or best_score < MIN_EMOTION_SCORE:
        confidence = round(min(0.49, max(0.0, best_score / (MIN_EMOTION_SCORE * 2))), 2)
        return EmotionDecision(
            emotion=None,
            confidence=confidence,
            scores={k: round(v, 2) for k, v in scores.items()},
            reason="未发现足够明确的情绪线索，按自然语气朗读",
            signals=[],
            source="none",
        )

    details = _top_signal_details(dialogue, 1.0)
    if narration.strip():
        details.extend(_top_signal_details(narration, 1.0))
    confidence = round(min(0.99, 0.5 + best_score / 10.0), 2)
    reason = "情绪线索：" + "、".join(details[:4]) if details else f"标点与语气判断为 {best}"
    return EmotionDecision(
        emotion=best,
        confidence=confidence,
        scores={k: round(v, 2) for k, v in scores.items()},
        reason=reason,
        signals=details[:6],
        source="context",
    )


def _quote_spans(text: str) -> list[DialogueSpan]:
    """提取最外层双引号跨度（含中文引号与直引号）。"""
    stack: list[tuple[str, str, int]] = []
    spans: list[DialogueSpan] = []
    for index, ch in enumerate(text):
        if ch in _OPEN_QUOTES:
            if ch == '"' and stack and stack[-1][0] == '"':
                opener, _closer, start = stack.pop()
                if not stack:
                    spans.append(DialogueSpan(start=start + 1, end=index, opener=opener, closer=ch))
                continue
            stack.append((ch, _OPEN_QUOTES[ch], index))
            continue
        if ch in _CLOSE_QUOTES:
            if stack and stack[-1][1] == ch:
                opener, _closer, start = stack.pop()
                if not stack:
                    spans.append(DialogueSpan(start=start + 1, end=index, opener=opener, closer=ch))
    return spans


def _without_spans(text: str, spans: Iterable[DialogueSpan]) -> str:
    out = []
    last = 0
    for span in spans:
        out.append(text[last : span.start - 1])
        last = span.end + 1
    out.append(text[last:])
    return "".join(out)


def _dialogue_marker(raw_content: str) -> str | None:
    for match in _TAG_RE.finditer(raw_content):
        tag = _known_tag_from_match(match)
        if tag:
            return tag
    return None


def _insert_markers(raw: str, insertions: list[tuple[int, str]]) -> str:
    out = raw
    for offset, marker in sorted(insertions, key=lambda item: item[0], reverse=True):
        if marker:
            out = out[:offset] + marker + out[offset:]
    return out


def _sentence_kind(has_dialogue: bool) -> str:
    return "dialogue" if has_dialogue else "narration"


def _looks_like_dialogue(
    raw_sentence: str,
    span: DialogueSpan,
    content_plain: str,
) -> bool:
    """判断一对引号包住的是对白，而不是被引用的专名/术语。

    对白的常见特征：句末标点、引号前有冒号或“说/道/问/答”等提示、
    引号后有“他说/她问道”等转述，或者用户已经显式写了情绪标签。
    像 ``原来龙入海为“南天三奇”之首`` 这种没有句末标点、前后也没有
    说话提示的短引号，视为被引用的专名，不参与自动情绪标记。
    """
    if not content_plain.strip():
        return False
    raw_content = raw_sentence[span.start : span.end]
    if _dialogue_marker(raw_content):
        return True
    if any(ch in content_plain for ch in _SENTENCE_PUNCT):
        return True

    before = raw_sentence[: span.start]
    if before and before[-1] in _OPEN_QUOTES:
        before = before[:-1]
    before = before.rstrip()
    if before.endswith(("：", ":")):
        return True
    match = _SPEECH_VERB_END_RE.search(before)
    if match:
        token = match.group("verb")
        if token != "道":
            if not _speech_verb_match_ok(before, match):
                return False
            return True
        prev = before[match.start() - 1] if match.start() > 0 else ""
        if prev not in _NON_SPEECH_DAO_PREFIX:
            return True

    after = raw_sentence[span.end + 1 :].lstrip()
    suffix = _SPEECH_SUFFIX_RE.match(after)
    return bool(suffix and _speech_verb_match_ok(after, suffix))


def _embedded_character(text: str, span: DialogueSpan) -> bool:
    # 网文常用角引号打断词语，例如“神『色』平静地说”。保留冒号后的对白。
    return (span.end == span.start + 1 and span.start >= 2
            and text[span.start - 1] in "『「"
            and text[span.start - 2].isalnum()
            and text[span.start] not in "啊嗯哦嘿哼喂咦哎呀唉哈哇"
            and not _SPEECH_VERB_END_RE.search(text[:span.start - 1]))


def split_dialogue_parts(text: str, *, legacy: bool = False) -> list[MarkupPart]:
    """按“完整对白 / 旁白”边界切分一段文本，不拆开引号。

    只有在 :func:`_looks_like_dialogue` 判定为对白时，双引号及其内部文字才
    会作为独立的 ``dialogue`` 片段；被引用的专名、术语仍留在旁白片段里。
    返回的片段按原文本顺序排列，文本拼接后与输入完全一致。
    """
    raw = "" if text is None else str(text)
    if not raw:
        return []
    dialogue_spans = [
        span
        for span in _quote_spans(raw)
        if (legacy or not _embedded_character(raw, span)) and _looks_like_dialogue(
            raw,
            span,
            strip_inline_markup(raw[span.start : span.end]).strip(),
        )
    ]
    if not dialogue_spans:
        return [MarkupPart(text=raw, emotion=None, kind="narration")]

    parts: list[MarkupPart] = []
    cursor = 0
    for span in dialogue_spans:
        start = span.start - 1  # 含开引号
        end = span.end + 1  # 含闭引号
        if start < cursor:
            continue
        if start > cursor:
            piece = _move_leading_punctuation(raw[cursor:start], parts)
            if piece:
                parts.append(MarkupPart(text=piece, emotion=None, kind="narration"))
        quote = raw[start:end]
        if quote:
            parts.append(MarkupPart(text=quote, emotion=None, kind="dialogue"))
        cursor = end
    if cursor < len(raw):
        piece = _move_leading_punctuation(raw[cursor:], parts)
        if piece:
            parts.append(MarkupPart(text=piece, emotion=None, kind="narration"))
    return _merge_tiny_narration_parts(
        parts or [MarkupPart(text=raw, emotion=None, kind="narration")]
    )


def _analyze_sentence(
    raw: str,
    *,
    index: int,
    previous: str,
    next_text: str,
    auto: bool,
) -> tuple[str, SentenceAnalysis]:
    raw_sentence = "" if raw is None else str(raw)
    spans = [
        span
        for span in _quote_spans(raw_sentence)
        if _looks_like_dialogue(
            raw_sentence,
            span,
            strip_inline_markup(raw_sentence[span.start : span.end]).strip(),
        )
    ]
    parsed = parse_inline_markup(raw_sentence)
    plain_sentence = parsed.plain_text
    narration = _without_spans(raw_sentence, spans)
    narration_plain = strip_inline_markup(narration)
    dialogues: list[DialogueAnalysis] = []
    insertions: list[tuple[int, str]] = []

    for span in spans:
        content = raw_sentence[span.start : span.end]
        content_plain = strip_inline_markup(content)
        existing = _dialogue_marker(content)
        if existing:
            spec = get_emotion(existing)
            dialogues.append(
                DialogueAnalysis(
                    text=content_plain.strip(),
                    marked_text=content,
                    emotion=existing,
                    confidence=1.0,
                    reason="对白已有内联标记，保持原样",
                    source="explicit",
                    scores={existing: 1.0},
                    already_marked=True,
                )
            )
            continue

        decision = _score_dialogue(
            dialogue=content_plain,
            narration=narration_plain,
            previous=previous,
            next_text=next_text,
        )
        if auto and decision.emotion:
            marker = f"[{decision.emotion}] "
            if content[:1].isspace():
                marker = f"[{decision.emotion}]"
            insertions.append((span.start, marker))
            marked_content = _insert_markers(content, [(0, marker)])
            emotion = decision.emotion
            source = "context"
        else:
            marked_content = content
            emotion = None if not auto else decision.emotion
            source = "none" if not decision.emotion else "detected_only"
        dialogues.append(
            DialogueAnalysis(
                text=content_plain.strip(),
                marked_text=marked_content,
                emotion=emotion,
                confidence=decision.confidence,
                reason=decision.reason,
                source=source,
                scores=decision.scores,
            )
        )

    marked_sentence = _insert_markers(raw_sentence, insertions)
    emotions: list[str] = []
    for item in dialogues:
        if item.emotion and item.emotion not in emotions:
            emotions.append(item.emotion)
    primary = dialogues[0] if dialogues else None
    best_dialogue = max(
        (item for item in dialogues if item.emotion),
        key=lambda item: item.confidence,
        default=primary,
    )
    # 主情绪取最高置信度；用于 UI 的一句话摘要。
    emotion = best_dialogue.emotion if best_dialogue else None
    confidence = best_dialogue.confidence if best_dialogue else 0.0
    reason = best_dialogue.reason if best_dialogue else "正文旁白，按自然语言朗读"
    source = best_dialogue.source if best_dialogue else "narration"
    analysis = SentenceAnalysis(
        index=index,
        text=plain_sentence.strip(),
        marked_text=marked_sentence,
        kind=_sentence_kind(bool(spans)),
        emotion=emotion,
        emotions=emotions,
        confidence=confidence,
        reason=reason,
        source=source,
        previous=previous,
        next=next_text,
        dialogues=dialogues,
        scores=best_dialogue.scores if best_dialogue else {},
    )
    return marked_sentence, analysis


def annotate_sentences(
    sentences: Iterable[str],
    *,
    auto: bool = True,
) -> tuple[list[str], list[SentenceAnalysis]]:
    """对已分句的列表逐句加标记；上下文使用相邻句子。"""
    rows = ["" if item is None else str(item) for item in sentences]
    plains = [strip_inline_markup(item) for item in rows]
    marked_list: list[str] = []
    analyses: list[SentenceAnalysis] = []
    for index, raw in enumerate(rows):
        previous = plains[index - 1] if index > 0 else ""
        next_text = plains[index + 1] if index + 1 < len(rows) else ""
        marked, analysis = _analyze_sentence(
            raw,
            index=index,
            previous=previous,
            next_text=next_text,
            auto=auto,
        )
        marked_list.append(marked)
        analyses.append(analysis)
    return marked_list, analyses


def analyze_sentence_emotion(
    text: str,
    *,
    previous: str = "",
    next_text: str = "",
) -> dict[str, Any]:
    """单句分析入口：返回该句对白情绪、置信度、理由与建议标记文本。"""
    marked, analysis = _analyze_sentence(
        text,
        index=0,
        previous=previous,
        next_text=next_text,
        auto=True,
    )
    payload = analysis.to_dict()
    payload["marked_text"] = marked
    return payload


def analyze_text_emotion(
    text: str,
    *,
    previous: str = "",
    next_text: str = "",
) -> dict[str, Any]:
    """整段分析入口（别名，供 API / 脚本调用）。"""
    data = annotate_inline_markup(
        text,
        auto=True,
        context_before=previous,
        context_after=next_text,
    ).to_dict()
    return data


def _locate_sentence_spans(raw: str, sentences: list[str]) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    cursor = 0
    for sentence in sentences:
        index = raw.find(sentence, cursor)
        if index < 0:
            index = raw.find(sentence)
        if index < 0:
            continue
        spans.append((index, index + len(sentence), sentence))
        cursor = index + len(sentence)
    return spans


def annotate_inline_markup(
    text: str,
    *,
    auto: bool = True,
    context_before: str = "",
    context_after: str = "",
) -> InlineMarkupResult:
    """给整段文本中的双引号对白加内联情绪标记，保留原文空白与布局。

    ``context_before`` / ``context_after`` 可提供段落外的上一句/下一句，
    仅用于首句 / 末句的低权重上下文补充。
    """
    raw = clean_text("" if text is None else str(text))
    if not raw:
        return InlineMarkupResult(
            original_text=raw,
            annotated_text=raw,
            plain_text=raw,
            sentences=[],
            tags=[],
        )
    sentences = segment.split_sentences(raw)
    spans = _locate_sentence_spans(raw, sentences)
    if not spans:
        marked, analysis = _analyze_sentence(
            raw,
            index=0,
            previous=context_before,
            next_text=context_after,
            auto=auto,
        )
        parsed = parse_inline_markup(marked)
        return InlineMarkupResult(
            original_text=raw,
            annotated_text=marked,
            plain_text=parsed.plain_text,
            sentences=[analysis],
            tags=parsed.tags,
            unknown_tags=parsed.unknown_tags,
        )

    raw_sentences = [item[2] for item in spans]
    annotated, analyses = annotate_sentences(raw_sentences, auto=auto)

    if context_before or context_after:
        # 补充首末句的段落外上下文，重新分析这两句（不改变其余句）。
        kept_marked: list[str] = []
        for idx, (raw_sentence, marked_sentence) in enumerate(zip(raw_sentences, annotated)):
            if (idx == 0 and context_before) or (idx == len(annotated) - 1 and context_after):
                prev_idx = idx - 1
                next_idx = idx + 1
                previous = (
                    strip_inline_markup(raw_sentences[prev_idx])
                    if prev_idx >= 0
                    else strip_inline_markup(context_before)
                )
                next_text = (
                    strip_inline_markup(raw_sentences[next_idx])
                    if next_idx < len(raw_sentences)
                    else strip_inline_markup(context_after)
                )
                marked_sentence, analysis = _analyze_sentence(
                    raw_sentence,
                    index=idx,
                    previous=previous,
                    next_text=next_text,
                    auto=auto,
                )
                analyses[idx] = analysis
                # 调用方已提供上下文时，不允许把首末句之外的分析递归影响其它句。
            kept_marked.append(marked_sentence)
        annotated = kept_marked

    pieces: list[str] = []
    last = 0
    for (start, end, _raw_text), marked_sentence in zip(spans, annotated):
        pieces.append(raw[last:start])
        pieces.append(marked_sentence)
        last = end
    pieces.append(raw[last:])
    annotated_text = "".join(pieces)
    parsed = parse_inline_markup(annotated_text)
    return InlineMarkupResult(
        original_text=raw,
        annotated_text=annotated_text,
        plain_text=parsed.plain_text,
        sentences=analyses,
        tags=parsed.tags,
        unknown_tags=parsed.unknown_tags,
    )


def infer_dialogue_emotion(
    dialogue: str,
    *,
    narration: str = "",
    previous: str = "",
    next_text: str = "",
) -> str | None:
    """返回对白（双引号内文本）的情绪标签；无明确情绪时返回 ``None``。"""
    decision = _score_dialogue(
        dialogue=dialogue,
        narration=narration,
        previous=previous,
        next_text=next_text,
    )
    return decision.emotion


# 便于外部脚本按不同语义发现入口。
analyze_dialogue_emotion = infer_dialogue_emotion
annotate_inline_emotions = annotate_inline_markup
add_inline_emotion_markup = annotate_inline_markup
strip_inline_markup_tags = strip_inline_markup


# ---------------------------------------------------------------------------
# 规范文档
# ---------------------------------------------------------------------------


def markup_spec_data() -> dict[str, Any]:
    return {
        "version": MARKUP_VERSION,
        "syntax": "[tag] text",
        "scope": {
            "inside_quote": "从标签位置到当前双引号结束",
            "outside_quote": "从标签位置到当前句结束",
            "restore": "作用域结束后恢复外层/默认语气",
        },
        "required_tags": emotion_ids(),
        "tags": [
            {
                "id": spec.id,
                "label": spec.label,
                "marker": f"[{spec.id}]",
                "instruction": spec.instruction,
                "description": spec.description,
                "examples": list(spec.examples),
            }
            for spec in EMOTIONS
        ],
        "example": (
            "I couldn't believe it. [excited] We actually won! "
            "[sad] But it meant leaving everyone behind"
        ),
        "auto_analysis": {
            "applies_to": "双引号（“”、\"...\"、「」、『』）内的对白",
            "narration": "不加标记，按自然语言朗读",
            "context": "上一句 + 本句 + 下一句；本句对白与旁白提示权重最高",
            "default_without_clear_cue": None,
        },
        "docs": {
            "path": DOC_RELATIVE_PATH,
            "endpoint": "/api/v1/tts/markup/spec?format=md",
            "download_endpoint": "/api/v1/tts/markup/spec.md",
        },
    }


def markup_spec_markdown() -> str:
    lines: list[str] = [
        "# 内联情绪标记（Inline Markup）规范",
        "",
        f"> 标记版本：v{MARKUP_VERSION}。本文件由 `novel_tts.frontend.markup` 生成，"
        "也可通过 `GET /api/v1/tts/markup/spec?format=md` 查询，"
        "或调用 `POST /api/v1/tts/markup/spec/export` 写回本项目。",
        "",
        "## 1. 语法",
        "",
        "在需要指定语气的正文前放一个方括号情绪标签，标签不是朗读内容，合成前会被剥离：",
        "",
        "```text",
        "I couldn't believe it. [excited] We actually won! [sad] But it meant leaving everyone behind",
        "```",
        "",
        "- 标签可写在句首、对白开头或句中对白前；大小写不敏感，统一使用小写。",
        "- 标签后的空白可有可无，`[happy]你好` 与 `[happy] 你好` 等价。",
        "- 未登记的方括号（例如 `[备注]`）不会被当作情绪标记，也不会被删除。",
        "- 自动分析只给双引号内的对白加标签；引号外的旁白保持自然朗读，不添加标签。",
        "",
        "### 作用域",
        "",
        "| 标签位置 | 生效范围 | 结束后 |",
        "|---|---|---|",
        "| 双引号内 | 从标签到当前右引号之前 | 恢复外层/默认语气 |",
        "| 双引号外 | 从标签到当前句末 | 下一句恢复默认语气 |",
        "",
        "因此，系统自动生成的标记会把标签放在对白开头，不会把引号外的旁白带成对白情绪。",
        "",
        "## 2. 支持的情绪标签",
        "",
        "| 标签 | 中文 | 引擎指令（instruct） | 适用场景 |",
        "|---|---|---|---|",
    ]
    for spec in EMOTIONS:
        lines.append(
            f"| `[{spec.id}]` | {spec.label} | {spec.instruction} | {spec.description} |"
        )
    lines.extend(
        [
            "",
            "> “等”表示可以继续扩展：在 `EMOTIONS` 中新增一条 `EmotionSpec` 即可同时用于分析、"
            "文档和合成指令。当前内置就是上表的 9 个标签。",
            "",
            "## 3. 自动分析规则",
            "",
            "`annotate_inline_markup()` / `analyze_text_emotion()` 会按句子分析：",
            "",
            "1. 先按 `R1–R7` 规则分句，保留原文本布局。",
            "2. 只识别最外层双引号对白：中文弯引号 `“”`、直引号 `\"...\"`、`「」`、`『』`。"
            "没有句末标点、引号前后也没有“说/道/问/答”等说话提示的短引号，"
            "视为被引用的专名或术语，不自动加标签。",
            "3. 当前对白本身的语气词/标点 + 本句引号外旁白提示（如“怒吼道”“低声说”）权重最高；"
            "上一句、下一句按较低权重补充上下文。",
            "4. 有足够明确的情绪线索才加标签；没有明确线索时按自然语气朗读，不强行造标签。",
            "5. 已有内联标签的对白保持原样，重复调用不会叠标签。",
            "",
            "示例：",
            "",
            "```text",
            "他攥紧拳头，怒吼道：“滚出去！”",
            "→ 他攥紧拳头，怒吼道：“[angry] 滚出去！”",
            "",
            "她低下头，眼泪滑落：“对不起，我要走了。”",
            "→ 她低下头，眼泪滑落：“[sad] 对不起，我要走了。”",
            "```",
            "",
            "## 4. 合成与朗读",
            "",
            "- Web 端「读音训练场」提供「查看内联标记后文本」与「按标记文本朗读」，朗读台也有同名查看按钮。"
            "界面展示的标记后文本就是随后发给合成接口的文本，前端会显式关闭服务端二次自动标记。",
            "- 合成管线会先解析标记：朗读给引擎的文本不包含 `[happy]` 等标签，"
            "同时把情绪转成引擎的 `instruct` 指令，因此实际朗读文本与“标记后文本”一致。",
            "- 同一句里跨越不同情绪的片段会拆成带各自指令的片段合成，再按原句顺序拼接；"
            "自动标记插在引号内容开头时，开引号、正文与闭引号整体归入对白片段，"
            "只有标点或空白的片段会并入相邻语音片段，不会单独送引擎；"
            "manifest 的 segments[] 按实际送引擎的片段展开，用 index / part_index / part_count / "
            "sentence_text 回溯原句；句末停顿只放在该句最后一个片段。",
            "- 语音后续处理、缓存键与“是否带标记”相关：带标记文本和纯文本不会误用同一份缓存。",
            "- 引擎是否启用内联标记由 `data/readaloud/inline-markup.json` 按引擎配置"
            "（`engines.<引擎名>`，未列出的引擎使用 `default`）："
            "`qwen3tts` / `mlx` 默认 `false`，`mock` 默认 `true`。"
            "为 `false` 时语气处理整体跳过：不自动分析、不按标记切分、不生成 `instruct`，"
            "只剥离已知标签；另有 `quote_aware`（按引擎，默认 `true`）控制无标签时是否按完整对白/旁白切分，"
            "为 `false` 时整句作为一个合成单元。",
            "- 情绪是否产生可听差异取决于引擎是否支持自然语言指令："
            "支持 `instruct` 的 CustomVoice/设计音色会使用情绪指令；"
            "不支持指令的 0.6B CustomVoice 或 Base 克隆引擎即使配置为 `true`，"
            "也只会保持文本一致、忽略情绪色彩。",
            "",
            "## 5. 代码与接口",
            "",
            "Python：",
            "",
            "```python",
            "from novel_tts.frontend.markup import (",
            "    annotate_inline_markup,",
            "    infer_dialogue_emotion,",
            "    strip_inline_markup,",
            ")",
            "",
            "result = annotate_inline_markup('他怒吼道：“滚出去！”')",
            "print(result.annotated_text)       # 带内联标记的文本",
            "print(result.plain_text)           # 去掉标记后的朗读文本",
            "print(infer_dialogue_emotion('滚出去！'))",
            "```",
            "",
            "HTTP：",
            "",
            "| 方法 | 路径 | 说明 |",
            "|---|---|---|",
            "| `GET` | `/api/v1/tts/markup/spec` | 查询标签、作用域、示例；`?format=md` 返回本 Markdown |",
            "| `GET` | `/api/v1/tts/markup/spec.md` | 直接下载/查看本 Markdown |",
            "| `POST` | `/api/v1/tts/markup/spec/export` | 将本规范写回 `docs/内联情绪标记规范.md` |",
            "| `POST` | `/api/v1/tts/markup/annotate` | 输入 `{text, auto_markup?}`，返回标记后文本和逐句分析 |",
            "| `GET` | `/api/v1/reader/inline-markup` | 查询各引擎是否启用内联标记及配置文件路径 |",
            "| `PUT` | `/api/v1/reader/inline-markup` | 更新引擎开关并写回 `inline-markup.json` |",
            "| `DELETE` | `/api/v1/reader/inline-markup` | 恢复默认引擎开关 |",
            "",
            "合成请求（`/v1/audio/speech` 与 `/api/v1/tts`）新增可选字段：",
            "",
            "- `auto_markup`（默认 `true`）：对请求文本自动执行上面的对话情绪分析；"
            "设为 `false` 时只解析调用方自己写的标记。引擎配置为 `false` 时该字段被忽略，"
            "并且不会按标签切分。",
            "- 请求中显式携带的已知标签始终会被解析，标签本身不会被朗读。",
            "",
            "## 6. 查询并写入 .md",
            "",
            "```bash",
            "# 查看 Markdown",
            "curl -s 'http://127.0.0.1:8111/api/v1/tts/markup/spec?format=md'",
            "",
            "# 下载为文件",
            "curl -s 'http://127.0.0.1:8111/api/v1/tts/markup/spec.md' -o inline-markup.md",
            "",
            "# 由服务端写回项目 docs/",
            "curl -s -X POST 'http://127.0.0.1:8111/api/v1/tts/markup/spec/export'",
            "```",
            "",
            "## 7. 已知限制",
            "",
            "- 自动情绪分析是可解释的规则模型，不调用外部大模型；反讽、潜台词和"
            "极短中性对白可能识别不到，可手动补标签。",
            "- 目前只识别双引号对白；单引号 `'...'` 里的英文缩写不会被误认为对白。",
            "- 嵌套引号只分析最外层对白；内层引号随外层一起朗读。",
            "- 引擎配置为 `false` 时不会做内联标记切分与 instruct，整句始终整体合成；"
            "引擎配置为 `true` 但模型不支持 instruct 时，标签只被剥离，情绪色彩不生效。",
            "",
        ]
    )
    return "\n".join(lines)


def write_markup_spec_markdown(path: str | Path | None = None) -> Path:
    """把规范写入 .md；默认写到项目 ``docs/``，供查询和版本管理。"""
    if path is None:
        from ..config import settings  # noqa: PLC0415

        target = settings.root / DOC_RELATIVE_PATH
    else:
        target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(markup_spec_markdown(), encoding="utf-8")
    return target


__all__ = [
    "MARKUP_VERSION",
    "DOC_FILENAME",
    "DOC_RELATIVE_PATH",
    "EMOTIONS",
    "EmotionSpec",
    "MarkupPart",
    "MarkedSegment",
    "ParsedMarkup",
    "EmotionDecision",
    "DialogueAnalysis",
    "SentenceAnalysis",
    "InlineMarkupResult",
    "emotion_ids",
    "get_emotion",
    "emotion_instruction",
    "parse_inline_markup",
    "strip_inline_markup",
    "split_dialogue_parts",
    "split_marked_segments",
    "annotate_sentences",
    "annotate_inline_markup",
    "annotate_inline_emotions",
    "add_inline_emotion_markup",
    "analyze_text_emotion",
    "analyze_sentence_emotion",
    "infer_dialogue_emotion",
    "analyze_dialogue_emotion",
    "markup_spec_data",
    "markup_spec_markdown",
    "write_markup_spec_markdown",
]
