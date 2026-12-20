"""离线繁体 → 简体转换（OpenCC 1.4.2 词库）。

这里实现的是 OpenCC 的 ``tw2sp`` 转换流程（台湾正体 → 大陆简体词组）：

1. 先把 CJK 兼容表意文字规范成统一汉字；
2. 按 ``TSPhrases`` 做最大正向匹配分词，与 OpenCC 的 mmseg 行为一致；
3. 台湾用语 / 台湾异体字 → OpenCC 标准繁体
   （``TWPhrasesRev`` → ``TWVariantsRevPhrases`` → ``TWVariantsRev``）；
4. 标准繁体 → 简体
   （``TSPhrases`` → ``TSCharactersExt`` → ``TSCharacters``）。

和原来的 2364 字逐字表相比，词库覆盖了 4,000 多个繁体字，并且会用词组
消歧常见多音/多义字，例如「乾隆」不会被转成「干隆」，「瞭解」会转成
「了解」，「著名」和「看著」也会各自得到正确结果。

词典数据位于 ``ebook_crawler/opencc_data/``，来自 OpenCC 项目的
opencc-data 1.4.2（Apache-2.0 许可，详见该目录的 LICENSE 与 README）。
"""

from __future__ import annotations

import re
import threading
from collections import Counter
from pathlib import Path

OPENCC_DATA_VERSION = "1.4.2"
DATA_DIR = Path(__file__).resolve().parent / "opencc_data"

_TERMINAL = ""

# OpenCC tw2sp.json 中用到的词典顺序（见 opencc_data/README.md）。
_NORMALIZATION_FILE = "CJK_Compatibility_Ideographs.txt"
_SEGMENTATION_FILE = "TSPhrases.txt"
_TW_STAGE_FILES = (
    "TWPhrasesRev.txt",
    "TWVariantsRevPhrases.txt",
    "TWVariantsRev.txt",
)
_TS_STAGE_FILES = (
    "TSPhrases.txt",
    "TSCharactersExt.txt",
    "TSCharacters.txt",
)


def _load_dictionary(path: Path) -> dict[str, str]:
    """读取 OpenCC 的 ``key<TAB>value1 value2`` 文本词典。

    一个词条可以给出多个候选值，与 OpenCC 的默认行为一致，只取第一个。
    """
    result: dict[str, str] = {}
    with path.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.rstrip("\r\n")
            if not line or line.startswith("#"):
                continue
            if "\t" not in line:
                continue
            key, raw_values = line.split("\t", 1)
            values = raw_values.split()
            if not key or not values:
                continue
            result[key] = values[0]
    return result


def _build_trie(dictionary: dict[str, str]) -> dict:
    """把 ``dict[str, str]`` 编译成字符前缀树，用于最长前缀匹配。"""
    root: dict = {}
    for key, value in dictionary.items():
        node = root
        for character in key:
            child = node.get(character)
            if child is None:
                child = {}
                node[character] = child
            node = child
        node[_TERMINAL] = value
    return root


def _match_trie(trie: dict, text: str, start: int) -> tuple[str | None, int]:
    """返回从 start 开始的最长词典匹配 (转换结果, 长度)。"""
    node = trie
    value: str | None = None
    length = 0
    position = start
    text_length = len(text)
    while position < text_length:
        node = node.get(text[position])
        if node is None:
            break
        position += 1
        candidate = node.get(_TERMINAL)
        if candidate is not None:
            value = candidate
            length = position - start
    return value, length


class _Group:
    """按 OpenCC 的「顺序词典组 / short_circuit」规则转换一段文本。

    对每个位置按词典顺序尝试：排在前面的词典只要能匹配到前缀就采用它的
    最长匹配，不会再落到后面的词典。这保证例如 ``核心`` 这类词典冲突
    与 OpenCC 的实际结果一致。
    """

    __slots__ = ("_tries",)

    def __init__(self, dictionaries: list[dict[str, str]]) -> None:
        self._tries = tuple(_build_trie(item) for item in dictionaries)

    def convert(self, text: str) -> str:
        if not text:
            return text
        output: list[str] = []
        position = 0
        text_length = len(text)
        while position < text_length:
            for trie in self._tries:
                value, length = _match_trie(trie, text, position)
                if value is not None:
                    output.append(value)
                    position += length
                    break
            else:
                output.append(text[position])
                position += 1
        return "".join(output)


class _PrefixSegmentation:
    """OpenCC ``MaxMatchSegmentation`` 的等价实现。"""

    __slots__ = ("_trie", "_first_characters")

    def __init__(self, dictionary: dict[str, str]) -> None:
        self._trie = _build_trie(dictionary)
        self._first_characters = frozenset(self._trie) - {_TERMINAL}

    def split(self, text: str) -> list[str]:
        if not text:
            return []
        segments: list[str] = []
        text_length = len(text)
        position = 0
        pending_start: int | None = None
        while position < text_length:
            matched = False
            if text[position] in self._first_characters:
                value, length = _match_trie(self._trie, text, position)
                matched = value is not None and length > 0
                if matched:
                    if pending_start is not None:
                        segments.append(text[pending_start:position])
                        pending_start = None
                    segments.append(text[position : position + length])
                    position += length
            if not matched:
                if pending_start is None:
                    pending_start = position
                position += 1
        if pending_start is not None:
            segments.append(text[pending_start:])
        return segments


class TraditionalToSimplifiedConverter:
    """台湾正体 → 大陆简体的离线转换器（OpenCC tw2sp 数据/流程）。"""

    def __init__(self, data_dir: Path | None = None) -> None:
        directory = Path(data_dir) if data_dir is not None else DATA_DIR
        self.data_dir = directory

        normalization = _load_dictionary(directory / _NORMALIZATION_FILE)
        self._normalization = str.maketrans(normalization)

        segmentation_dictionary = _load_dictionary(directory / _SEGMENTATION_FILE)
        self._segmentation = _PrefixSegmentation(segmentation_dictionary)

        tw_stage = [
            _load_dictionary(directory / name) for name in _TW_STAGE_FILES
        ]
        self._tw_group = _Group(tw_stage)

        # TSPhrases 用按长度降序排列的正则表达式做最长匹配；TSCharactersExt /
        # TSCharacters 都只含单字，直接合并成 str.translate 的查找表。
        phrase_dictionary = _load_dictionary(directory / _TS_STAGE_FILES[0])
        self._ts_phrases = phrase_dictionary
        phrase_keys = sorted(phrase_dictionary, key=len, reverse=True)
        self._ts_phrase_pattern = re.compile(
            "|".join(re.escape(key) for key in phrase_keys)
        )
        character_table: dict[int, str] = {}
        for name in _TS_STAGE_FILES[1:]:
            for key, value in _load_dictionary(directory / name).items():
                character_table[ord(key)] = value
        self._ts_characters = character_table

    # ------------------------------------------------------------------ 转换
    def _convert_ts_segment(self, segment: str) -> str:
        """一个分段内：TSPhrases 优先，未命中位置逐字查表。"""
        if not segment:
            return segment
        output: list[str] = []
        position = 0
        length = len(segment)
        while position < length:
            match = self._ts_phrase_pattern.search(segment, position)
            if match is None:
                output.append(segment[position:].translate(self._ts_characters))
                break
            if match.start() > position:
                output.append(
                    segment[position : match.start()].translate(self._ts_characters)
                )
            output.append(self._ts_phrases[match.group(0)])
            position = match.end()
        return "".join(output)

    def convert(self, text: str) -> str:
        if not text:
            return text
        normalized = text.translate(self._normalization)
        segments = self._segmentation.split(normalized)
        converted = [self._tw_group.convert(segment) for segment in segments]
        return "".join(self._convert_ts_segment(segment) for segment in converted)


_DEFAULT_CONVERTER: TraditionalToSimplifiedConverter | None = None
_CONVERTER_LOCK = threading.Lock()


def get_default_converter() -> TraditionalToSimplifiedConverter:
    global _DEFAULT_CONVERTER
    if _DEFAULT_CONVERTER is None:
        with _CONVERTER_LOCK:
            if _DEFAULT_CONVERTER is None:
                _DEFAULT_CONVERTER = TraditionalToSimplifiedConverter()
    return _DEFAULT_CONVERTER


def traditional_to_simplified(text: str) -> str:
    """用内置 OpenCC 词库把繁体文本转成简体（无网络请求）。"""
    if not text:
        return text
    return get_default_converter().convert(text)


_DETECTION_SAMPLE_CHARS = 120_000
# 简体正文里偶尔会出现被 tw2sp 词库改写的词（例如台湾用语），占比很低；
# 繁体正文的改动比例通常远高于这个阈值。
_TRADITIONAL_RATIO_THRESHOLD = 0.01


def _sample_text_for_detection(text: str) -> str:
    """正文很长时只取开头、中间、结尾三段，避免一次性转换整本大书。"""
    if len(text) <= _DETECTION_SAMPLE_CHARS:
        return text
    chunk = _DETECTION_SAMPLE_CHARS // 3
    middle_start = max(0, len(text) // 2 - chunk // 2)
    return (
        text[:chunk]
        + text[middle_start : middle_start + chunk]
        + text[-chunk:]
    )


def _is_cjk(character: str) -> bool:
    code = ord(character)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0x20000 <= code <= 0x2FA1F
    )


def is_simplified_text(text: str) -> bool:
    """判断正文是否已经是简体中文。

    用同一个 OpenCC ``tw2sp`` 词库把抽样文本转成简体：转换后几乎没有变化
    就说明原文已经是简体。只统计汉字位置的差异，标点、数字不会影响判断。

    注意不能把原文和译文按位置 ``zip`` 后逐字比较：tw2sp 会把部分台湾
    用语改写成大陆用语（如「使用者」→「用户」），长度会变化，后面的字符
    全体错位，简体正文也会被误判成繁体。这里按汉字计数，只看有多少汉字
    在转换中消失/改写，不受长度变化影响。
    """
    if not text or not text.strip():
        return True
    sample = _sample_text_for_detection(text)
    converted = traditional_to_simplified(sample)
    if converted == sample:
        return True
    original_counts = Counter(character for character in sample if _is_cjk(character))
    converted_counts = Counter(
        character for character in converted if _is_cjk(character)
    )
    total = sum(original_counts.values())
    if total == 0:
        return True
    unchanged = sum((original_counts & converted_counts).values())
    changed = total - unchanged
    # 很短的正文只要出现一处繁体写法就按繁体处理。
    if total < 50:
        return changed == 0
    return changed / total < _TRADITIONAL_RATIO_THRESHOLD


def is_simplified_title(title: str) -> bool:
    """用内置引擎翻译标题；翻译后和原文一致说明标题本来就是简体。"""
    if not title or not title.strip():
        return True
    return traditional_to_simplified(title) == title
