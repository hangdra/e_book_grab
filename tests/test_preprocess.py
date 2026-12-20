from __future__ import annotations

import base64
import json
import os
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ebook_crawler.config import Settings
from ebook_crawler.parser import parse_uploaded_txt
from ebook_crawler.preprocess import (
    CONTENT_TARGET,
    PREPROCESS_SETTINGS_KEY,
    TITLE_FIELDS,
    TITLE_TARGET,
    PreprocessError,
    PreprocessScript,
    _loaded_script,
    apply_title_scripts_to_text,
    clean_chapter_content,
    compose_scripts,
    normalize_target,
    rewrite_rows_for_titles,
    run_scripts,
)
from tests.test_service import ApiTestBase


PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "deal_e_book"
ADD_SPACE_SCRIPT = "add_space_to_title.py"
CLEAN_VOLUME_TITLE_SCRIPT = "clean_volume_title.py"
NORMALIZE_SCRIPT = "normalize_volume_chapter.py"
RENUMBER_CHAPTERS_SCRIPT = "renumber_chapters.py"
RENUMBER_VOLUMES_SCRIPT = "renumber_volumes.py"
CLEAN_CONTENT_TITLE_SCRIPT = "clean_content_title.py"
BUNDLED_SCRIPTS = (
    ADD_SPACE_SCRIPT,
    CLEAN_VOLUME_TITLE_SCRIPT,
    NORMALIZE_SCRIPT,
    RENUMBER_CHAPTERS_SCRIPT,
    RENUMBER_VOLUMES_SCRIPT,
    CLEAN_CONTENT_TITLE_SCRIPT,
)


def append_script_source(target: str, marker: str) -> str:
    """生成一个测试用清洗脚本：在每一行后面追加标记。"""
    return (
        "from ebook_crawler.preprocess import PreprocessScript, count_changed_lines\n\n\n"
        "class AppendScript(PreprocessScript):\n"
        "    def get_docs(self):\n"
        f"        return '在每一行后面追加 {marker}'\n"
        "    def get_target(self):\n"
        f"        return {target!r}\n"
        "    def get_changed_line_count(self):\n"
        "        return self._changed\n"
        "    def do_clean(self, lines):\n"
        f"        result = [line + {marker!r} for line in lines]\n"
        "        self._changed = count_changed_lines(lines, result)\n"
        "        return result\n"
    )


class BundledScriptTests(unittest.TestCase):
    def test_bundled_scripts_are_listed_with_target_and_docs(self) -> None:
        scripts = compose_scripts(SCRIPTS_DIR, None)
        self.assertCountEqual(
            [item["name"] for item in scripts], list(BUNDLED_SCRIPTS)
        )
        for item in scripts:
            self.assertTrue(
                set(item["targets"])
                <= {*TITLE_FIELDS, CONTENT_TARGET}
            )
            self.assertIsNone(item["error"])
            self.assertTrue(item["description"].strip())
            self.assertFalse(item["enabled"])
        # 抽象基类是公共模块，不应该出现在设置列表里。
        self.assertNotIn("_base.py", [item["name"] for item in scripts])

    def test_bundled_scripts_inherit_the_abstract_class(self) -> None:
        self.assertTrue(PreprocessScript.__abstractmethods__)
        for name in BUNDLED_SCRIPTS:
            with _loaded_script(SCRIPTS_DIR / name) as script:
                self.assertIsInstance(script, PreprocessScript)
                fields = normalize_target(script.get_target())
                self.assertTrue(fields)
                self.assertTrue(set(fields) <= {*TITLE_FIELDS, CONTENT_TARGET})
                self.assertIsInstance(script.get_docs(), str)
                self.assertTrue(script.get_docs().strip())

    def test_abstract_class_cannot_be_instantiated(self) -> None:
        with self.assertRaises(TypeError):
            PreprocessScript()  # type: ignore[abstract]

    def title_clean(self, name: str, lines: list[str]) -> list[str]:
        return run_scripts(SCRIPTS_DIR, [name], lines, target=TITLE_TARGET)[0]

    def content_title_clean(self, records: list[dict]) -> tuple[list[dict], int]:
        with _loaded_script(SCRIPTS_DIR / CLEAN_CONTENT_TITLE_SCRIPT) as script:
            return script.do_clean(records), script.get_changed_line_count()

    def test_clean_content_title_script_targets_content_only(self) -> None:
        with _loaded_script(SCRIPTS_DIR / CLEAN_CONTENT_TITLE_SCRIPT) as script:
            self.assertEqual(
                normalize_target(script.get_target()), [CONTENT_TARGET]
            )

    def test_clean_content_title_works_with_content_only_records(self) -> None:
        records = [
            {"content": ["第一章 初来", "正文一。"]},
            {"content": ["第3章 重逢", "正文二。"]},
            {"content": ["第123章", "正文三。"]},
            {"content": ["第一章 初来 接下来是正文。", "正文四。"]},
            {"content": ["这是正文。第一章 初来", "正文五。"]},
        ]
        cleaned, changed = self.content_title_clean(records)
        self.assertEqual(
            [item["content"] for item in cleaned],
            [
                ["正文一。"],
                ["正文二。"],
                ["正文三。"],
                ["接下来是正文。", "正文四。"],
                ["这是正文。第一章 初来", "正文五。"],
            ],
        )
        self.assertEqual(changed, 4)

    def test_clean_content_title_removes_chapter_number_and_title_in_first_line(self) -> None:
        records = [
            {"title_level_2": "第一章 初来", "content": ["第一章 初来", "正文一。"]},
            {"title_level_2": "第二章 继续", "content": ["第二章继续", "正文二。"]},
            {"title_level_2": "第三章 重逢", "content": ["第3章 重逢", "正文三。"]},
            {"title_level_2": "第四章 结局", "content": ["第4章结局", "正文四。"]},
            {"title_level_2": "第五章 终章", "content": ["第五章", "正文五。"]},
        ]
        cleaned, changed = self.content_title_clean(records)
        self.assertEqual(
            [item["content"] for item in cleaned],
            [["正文一。"], ["正文二。"], ["正文三。"], ["正文四。"], ["正文五。"]],
        )
        self.assertEqual(
            [item["title_level_2"] for item in cleaned],
            ["第一章 初来", "第二章 继续", "第三章 重逢", "第四章 结局", "第五章 终章"],
        )
        self.assertEqual(changed, 5)

    def test_clean_content_title_tolerates_spaces_fullwidth_and_number_mismatch(self) -> None:
        records = [
            {
                "title_level_2": "第一章 初来",
                "content": ["第 一 章  初 来", "正文一。"],
            },
            {
                "title_level_2": "第２章 重聚",
                "content": ["第２章重聚", "正文二。"],
            },
            {
                "title_level_2": "第一千七百七十九章 云城之乱",
                "content": ["第一千七百四十章云城之『乱』", "正文三。"],
            },
            {
                "title_level_2": "第一百章 開始",
                "content": ["第一百章开始", "正文四。"],
            },
        ]
        cleaned, _changed = self.content_title_clean(records)
        self.assertEqual(
            [item["content"] for item in cleaned],
            [["正文一。"], ["正文二。"], ["正文三。"], ["正文四。"]],
        )

    def test_clean_content_title_keeps_same_line_body_and_hides_sentence_mentions(self) -> None:
        records = [
            {
                "title_level_2": "第一章 初来",
                "content": ["第一章 初来 接下来是正文。", "下一段。"],
            },
            {
                "title_level_2": "第二章 继续",
                "content": ["这是正文。第二章 继续", "下一段。"],
            },
            {
                "title_level_2": "第三章 重逢",
                "content": ["「第三章 重逢」", "下一段。"],
            },
            {
                "title_level_2": "第四章 结局",
                "content": ["第123章 别的标题", "下一段。"],
            },
        ]
        cleaned, changed = self.content_title_clean(records)
        self.assertEqual(
            [item["content"] for item in cleaned],
            [
                ["接下来是正文。", "下一段。"],
                ["这是正文。第二章 继续", "下一段。"],
                ["下一段。"],
                ["下一段。"],
            ],
        )
        self.assertEqual(changed, 3)

    def test_clean_content_title_only_touches_first_nonempty_line(self) -> None:
        records = [
            {
                "title_level_2": "第一章 初来",
                "content": ["第一段正文。", "第一章 初来", "第二段正文。"],
            },
            {
                "title_level_2": "第二章 继续",
                "content": ["", "第二章 继续", "正文二。"],
            },
            {
                "title_level_2": "第三章 重逢",
                "content": [],
            },
        ]
        cleaned, changed = self.content_title_clean(records)
        self.assertEqual(
            [item["content"] for item in cleaned],
            [
                ["第一段正文。", "第一章 初来", "第二段正文。"],
                ["", "正文二。"],
                [],
            ],
        )
        self.assertEqual(changed, 1)

    def test_normalize_splits_volume_and_chapter_on_one_line(self) -> None:
        self.assertEqual(
            self.title_clean(
                NORMALIZE_SCRIPT,
                ["第一卷第一章 初来", "正文。", "第2卷 第二回 再见"],
            ),
            ["第一卷", "第一章 初来", "正文。", "第2卷", "第二回 再见"],
        )
        self.assertEqual(
            self.title_clean(
                NORMALIZE_SCRIPT, ["第一卷 第一章 初来", "正文。"]
            ),
            ["第一卷", "第一章 初来", "正文。"],
        )

    def test_normalize_removes_only_repeated_volume_heading(self) -> None:
        lines = [
            "第一卷 风起云涌",
            "第一章 初来",
            "正文一。",
            "第二卷 潜龙勿用",
            "第二章 再见",
            "正文二。",
            "第一卷 风起云涌",
            "第三章 三见",
            "正文三。",
            "第二卷 潜龙勿用",
            "第四章 四见",
            "正文四。",
        ]
        self.assertEqual(
            self.title_clean(NORMALIZE_SCRIPT, lines),
            [
                "第一卷 风起云涌",
                "第一章 初来",
                "正文一。",
                "第二卷 潜龙勿用",
                "第二章 再见",
                "正文二。",
                "第三章 三见",
                "正文三。",
                "第四章 四见",
                "正文四。",
            ],
        )

    def test_normalize_drops_text_between_repeated_volume_and_next_chapter(self) -> None:
        lines = [
            "第一卷 风起",
            "第一章 开始",
            "正文。",
            "第一卷 风起",
            "多余的说明一",
            "多余的说明二",
            "第二章 继续",
            "正文二。",
        ]
        self.assertEqual(
            self.title_clean(NORMALIZE_SCRIPT, lines),
            ["第一卷 风起", "第一章 开始", "正文。", "第二章 继续", "正文二。"],
        )

    def test_normalize_stops_skipping_at_special_chapter_and_new_volume(self) -> None:
        lines = [
            "第一卷 风起",
            "第一章 开始",
            "第一卷 风起",
            "楔子",
            "楔子正文。",
            "第一卷 风起",
            "说明文字",
            "第二卷 新篇",
            "第二章 新章",
        ]
        self.assertEqual(
            self.title_clean(NORMALIZE_SCRIPT, lines),
            [
                "第一卷 风起",
                "第一章 开始",
                "楔子",
                "楔子正文。",
                "第二卷 新篇",
                "第二章 新章",
            ],
        )

    def test_normalize_stops_skipping_at_chapter_heading_with_punctuation(self) -> None:
        lines = [
            "第一卷 风起",
            "第一章 开始",
            "第一卷 风起",
            "第一章 下一段。",
            "正文。",
        ]
        self.assertEqual(
            self.title_clean(NORMALIZE_SCRIPT, lines),
            ["第一卷 风起", "第一章 开始", "第一章 下一段。", "正文。"],
        )

    def test_normalize_treats_different_number_spellings_as_same_volume(self) -> None:
        lines = [
            "第一卷 甲",
            "第一章 一",
            "第1卷 甲",
            "第二章 二",
            "第１卷",
            "第三章 三",
        ]
        self.assertEqual(
            self.title_clean(NORMALIZE_SCRIPT, lines),
            ["第一卷 甲", "第一章 一", "第二章 二", "第三章 三"],
        )

    def test_normalize_deduplicates_after_splitting_combined_line(self) -> None:
        lines = [
            "第一卷第一章 初来",
            "正文一。",
            "第一卷第二章 重逢",
            "正文二。",
            "第一卷至",
        ]
        self.assertEqual(
            self.title_clean(NORMALIZE_SCRIPT, lines),
            ["第一卷", "第一章 初来", "正文一。", "第二章 重逢", "正文二。"],
        )

    def test_normalize_does_not_skip_non_standard_chapter_titles(self) -> None:
        lines = [
            "第一卷 风起",
            "第一章 开始",
            "第一卷 风起",
            "两千两百零八章天书阁",
            "第二章 继续",
            "第一卷 风起",
            "飞行了大约百万里后，天边尽头外现出一条黑线。",
            "第三章 收尾",
        ]
        self.assertEqual(
            self.title_clean(NORMALIZE_SCRIPT, lines),
            [
                "第一卷 风起",
                "第一章 开始",
                "两千两百零八章天书阁",
                "第二章 继续",
                "飞行了大约百万里后，天边尽头外现出一条黑线。",
                "第三章 收尾",
            ],
        )

    def test_add_space_after_volume_and_chapter_markers(self) -> None:
        lines = [
            "第一卷斜阳如雪",
            "第二卷 风起云涌",
            "第一章初来",
            "第１２章 已有空格",
            "第8回群雄",
            "第五十七节收尾",
            "第十卷",
            "番外 一",
            "第一卷：旧事",
            "第二十二卷“八王世子”",
            " 第三卷魔道入侵 ",
        ]
        self.assertEqual(
            self.title_clean(ADD_SPACE_SCRIPT, lines),
            [
                "第一卷 斜阳如雪",
                "第二卷 风起云涌",
                "第一章 初来",
                "第１２章 已有空格",
                "第8回 群雄",
                "第五十七节 收尾",
                "第十卷",
                "番外 一",
                "第一卷：旧事",
                "第二十二卷“八王世子”",
                " 第三卷 魔道入侵 ",
            ],
        )

    def test_add_space_to_title_handles_chained_markers_and_reports_changes(self) -> None:
        cleaned, changed = run_scripts(
            SCRIPTS_DIR,
            [ADD_SPACE_SCRIPT],
            ["第一卷第一章初来", "第一章 后记", "正文里提到第一卷并不处理", "第二卷再见"],
            target=TITLE_TARGET,
        )
        self.assertEqual(
            cleaned,
            [
                "第一卷 第一章 初来",
                "第一章 后记",
                "正文里提到第一卷并不处理",
                "第二卷 再见",
            ],
        )
        self.assertEqual(changed, 2)
        self.assertEqual(
            self.title_clean(ADD_SPACE_SCRIPT, ["", "   ", "第一卷斜阳"]),
            ["第一卷 斜阳"],
        )

    def test_add_space_to_title_keeps_single_space_and_handles_spaced_number(self) -> None:
        self.assertEqual(
            self.title_clean(
                ADD_SPACE_SCRIPT,
                ["第 1 卷 标题", "第一卷  两个空格", "第 2 卷标题"],
            ),
            ["第 1 卷 标题", "第一卷  两个空格", "第 2 卷 标题"],
        )

    def test_clean_volume_title_removes_embedded_chapter_heading(self) -> None:
        lines = [
            "第十一卷真仙降世第兩千一百八十章 黑白雷球",
            "第一千一百八十一章 蟲變",
        ]
        cleaned, changed = run_scripts(
            SCRIPTS_DIR,
            [CLEAN_VOLUME_TITLE_SCRIPT],
            lines,
            target=TITLE_TARGET,
        )
        self.assertEqual(
            cleaned, ["第十一卷真仙降世", "第一千一百八十一章 蟲變"]
        )
        self.assertEqual(changed, 1)

    def test_clean_volume_title_removes_everything_from_the_first_chapter_marker(self) -> None:
        cleaned, changed = run_scripts(
            SCRIPTS_DIR,
            [CLEAN_VOLUME_TITLE_SCRIPT],
            [
                "第一卷 风起第一章 初来 第二章 再见",
                "第三章 继续",
            ],
            target=TITLE_TARGET,
        )
        self.assertEqual(cleaned, ["第一卷 风起", "第三章 继续"])
        self.assertEqual(changed, 1)

    def test_clean_volume_title_requires_a_separate_chapter_title(self) -> None:
        # 书里没有任何单独的章标题时不能删，避免把唯一的章标题信息丢掉。
        self.assertEqual(
            self.title_clean(
                CLEAN_VOLUME_TITLE_SCRIPT,
                ["第十一卷真仙降世第兩千一百八十章 黑白雷球"],
            ),
            ["第十一卷真仙降世第兩千一百八十章 黑白雷球"],
        )
        # 普通卷标题里的「章」字（文章、印章等）不是章标题，不能误删。
        self.assertEqual(
            self.title_clean(
                CLEAN_VOLUME_TITLE_SCRIPT,
                ["第二卷乱世文章", "第一章 初来", "第一卷 第一章 初来"],
            ),
            ["第二卷乱世文章", "第一章 初来", "第一卷 第一章 初来"],
        )
        # 只有空白分隔的「第X卷 第X章」是正常的卷章粘连，不在这里删。
        self.assertEqual(
            self.title_clean(
                CLEAN_VOLUME_TITLE_SCRIPT,
                ["第一卷第一章 初来", "第二章 继续"],
            ),
            ["第一卷第一章 初来", "第二章 继续"],
        )

    def test_scripts_can_run_in_sequence(self) -> None:
        cleaned, _changed = run_scripts(
            SCRIPTS_DIR,
            [ADD_SPACE_SCRIPT, NORMALIZE_SCRIPT],
            ["第一卷第一章初来", "正文。", "第二卷风起", "第二章再见"],
            target=TITLE_TARGET,
        )
        self.assertEqual(
            cleaned,
            ["第一卷", "第一章 初来", "正文。", "第二卷 风起", "第二章 再见"],
        )

    def test_title_script_cannot_run_as_content_target(self) -> None:
        with self.assertRaises(PreprocessError) as caught:
            run_scripts(
                SCRIPTS_DIR, [ADD_SPACE_SCRIPT], ["正文。"], target=CONTENT_TARGET
            )
        self.assertIn("不能用于正文清洗", str(caught.exception))

    def test_renumber_chapters_fixes_jumps_and_backwards(self) -> None:
        lines = [
            "第620章 甲",
            "第261章 乙",
            "第622章 丙",
            "第623章 丁",
            "番外 一",
            "第1章 新",
        ]
        cleaned, changed = run_scripts(
            SCRIPTS_DIR, [RENUMBER_CHAPTERS_SCRIPT], lines, target=TITLE_TARGET
        )
        self.assertEqual(
            cleaned,
            [
                "第620章 甲",
                "第621章 乙",
                "第622章 丙",
                "第623章 丁",
                "番外 一",
                "第624章 新",
            ],
        )
        self.assertEqual(changed, 2)

    def test_renumber_chapters_keeps_chinese_and_fullwidth_digit_style(self) -> None:
        cleaned, changed = run_scripts(
            SCRIPTS_DIR,
            [RENUMBER_CHAPTERS_SCRIPT],
            ["第六百二十章 甲", "第二百六十一章 乙"],
            target=TITLE_TARGET,
        )
        self.assertEqual(cleaned, ["第六百二十章 甲", "第六百二十一章 乙"])
        self.assertEqual(changed, 1)

        cleaned, changed = run_scripts(
            SCRIPTS_DIR,
            [RENUMBER_CHAPTERS_SCRIPT],
            ["第６２０章 甲", "第２６１章 乙"],
            target=TITLE_TARGET,
        )
        self.assertEqual(cleaned, ["第６２０章 甲", "第６２１章 乙"])
        self.assertEqual(changed, 1)

        cleaned, _changed = run_scripts(
            SCRIPTS_DIR,
            [RENUMBER_CHAPTERS_SCRIPT],
            ["第10章 甲", "第12章 乙"],
            target=TITLE_TARGET,
        )
        self.assertEqual(cleaned, ["第10章 甲", "第11章 乙"])

    def test_renumber_volumes_never_goes_back_or_skips(self) -> None:
        lines = ["第一卷 甲", "第二卷 乙", "第一卷 丙", "第四卷 丁"]
        cleaned, changed = run_scripts(
            SCRIPTS_DIR, [RENUMBER_VOLUMES_SCRIPT], lines, target=TITLE_TARGET
        )
        self.assertEqual(
            cleaned, ["第一卷 甲", "第二卷 乙", "第二卷 丙", "第三卷 丁"]
        )
        self.assertEqual(changed, 2)

        cleaned, changed = run_scripts(
            SCRIPTS_DIR,
            [RENUMBER_VOLUMES_SCRIPT],
            ["第1卷 甲", "第3卷 乙"],
            target=TITLE_TARGET,
        )
        self.assertEqual(cleaned, ["第1卷 甲", "第2卷 乙"])
        self.assertEqual(changed, 1)

        cleaned, changed = run_scripts(
            SCRIPTS_DIR,
            [RENUMBER_VOLUMES_SCRIPT],
            ["第一卷 甲", "第三卷 乙", "第二卷 丙"],
            target=TITLE_TARGET,
        )
        self.assertEqual(cleaned, ["第一卷 甲", "第二卷 乙", "第二卷 丙"])
        self.assertEqual(changed, 1)

    def test_renumber_volumes_keeps_chinese_style(self) -> None:
        cleaned, changed = run_scripts(
            SCRIPTS_DIR,
            [RENUMBER_VOLUMES_SCRIPT],
            ["第一卷 甲", "第三卷 乙"],
            target=TITLE_TARGET,
        )
        self.assertEqual(cleaned, ["第一卷 甲", "第二卷 乙"])
        self.assertEqual(changed, 1)


class RowRewriteTests(unittest.TestCase):
    def test_split_title_creates_volume_and_keeps_chapter_content(self) -> None:
        rows = [
            {
                "idx": 1,
                "title": "第一卷第一章 初来",
                "kind": "chapter",
                "content": "正文一。",
                "url": "url-1",
                "word_count": 4,
                "crawled_at": "2026-01-01T00:00:00+00:00",
                "volume_title_override": None,
            },
            {
                "idx": 2,
                "title": "第二章 继续",
                "kind": "chapter",
                "content": "正文二。",
                "url": "url-2",
                "word_count": 4,
                "crawled_at": "2026-01-01T00:00:00+00:00",
                "volume_title_override": None,
            },
        ]
        new_titles, _changed = run_scripts(
            SCRIPTS_DIR,
            [NORMALIZE_SCRIPT],
            [row["title"] for row in rows],
            target=TITLE_TARGET,
        )
        self.assertEqual(new_titles, ["第一卷", "第一章 初来", "第二章 继续"])
        result = rewrite_rows_for_titles(rows, new_titles, book_id="book-1")
        self.assertEqual(
            [(row["idx"], row["kind"], row["title"]) for row in result],
            [
                (1, "volume", "第一卷"),
                (2, "chapter", "第一章 初来"),
                (3, "chapter", "第二章 继续"),
            ],
        )
        self.assertEqual(result[0]["content"], "")
        self.assertEqual(result[1]["content"], "正文一。")
        self.assertEqual(result[2]["content"], "正文二。")
        self.assertEqual(result[1]["url"], "url-1")
        self.assertNotEqual(result[0]["url"], result[1]["url"])
        self.assertEqual(len({row["url"] for row in result}), 3)

    def test_equal_count_title_rewrite_keeps_chapters_when_volume_titles_repeat(self) -> None:
        rows = [
            {
                "idx": 1,
                "title": "第一卷甲",
                "kind": "volume",
                "content": "",
                "url": "volume-1",
                "word_count": 0,
                "crawled_at": "2026-01-01T00:00:00+00:00",
                "volume_title_override": None,
            },
            {
                "idx": 2,
                "title": "第一章一",
                "kind": "chapter",
                "content": "正文一。",
                "url": "chapter-1",
                "word_count": 4,
                "crawled_at": "2026-01-01T00:00:00+00:00",
                "volume_title_override": None,
            },
            {
                "idx": 3,
                "title": "第一卷 甲",
                "kind": "volume",
                "content": "",
                "url": "volume-2",
                "word_count": 0,
                "crawled_at": "2026-01-01T00:00:00+00:00",
                "volume_title_override": None,
            },
            {
                "idx": 4,
                "title": "第二章二",
                "kind": "chapter",
                "content": "正文二。",
                "url": "chapter-2",
                "word_count": 4,
                "crawled_at": "2026-01-01T00:00:00+00:00",
                "volume_title_override": None,
            },
        ]
        new_titles, _changed = run_scripts(
            SCRIPTS_DIR,
            [ADD_SPACE_SCRIPT],
            [row["title"] for row in rows],
            target=TITLE_TARGET,
        )
        self.assertEqual(
            new_titles, ["第一卷 甲", "第一章 一", "第一卷 甲", "第二章 二"]
        )
        result = rewrite_rows_for_titles(rows, new_titles, book_id="book-1")
        self.assertEqual(
            [(row["idx"], row["kind"], row["title"]) for row in result],
            [
                (1, "volume", "第一卷 甲"),
                (2, "chapter", "第一章 一"),
                (3, "volume", "第一卷 甲"),
                (4, "chapter", "第二章 二"),
            ],
        )
        self.assertEqual(
            [(row["content"], row["url"]) for row in result[1::2]],
            [("正文一。", "chapter-1"), ("正文二。", "chapter-2")],
        )

    def test_title_clean_never_deletes_a_chapter_with_the_volume_title(self) -> None:
        rows = [
            {
                "idx": 1,
                "title": "第一卷 甲",
                "kind": "volume",
                "content": "",
                "url": "volume-1",
                "word_count": 0,
                "crawled_at": "2026-01-01T00:00:00+00:00",
                "volume_title_override": None,
            },
            {
                "idx": 2,
                "title": "第一卷甲",
                "kind": "chapter",
                "content": "章节正文。",
                "url": "chapter-1",
                "word_count": 5,
                "crawled_at": "2026-01-01T00:00:00+00:00",
                "volume_title_override": None,
            },
        ]
        new_titles, _changed = run_scripts(
            SCRIPTS_DIR,
            [ADD_SPACE_SCRIPT],
            [row["title"] for row in rows],
            target=TITLE_TARGET,
        )
        # 卷名和章节名补完空格后完全一样，但它们是两条记录（一卷一章），
        # 不能因为标题相同就把章节删掉。
        self.assertEqual(new_titles, ["第一卷 甲", "第一卷 甲"])
        result = rewrite_rows_for_titles(rows, new_titles, book_id="book-1")
        self.assertEqual(len(result), 2)
        self.assertEqual(
            [(row["idx"], row["kind"], row["title"]) for row in result],
            [(1, "volume", "第一卷 甲"), (2, "chapter", "第一卷 甲")],
        )
        self.assertEqual(result[1]["content"], "章节正文。")
        self.assertEqual(result[1]["url"], "chapter-1")

    def test_renumbered_titles_align_without_deleting_chapters(self) -> None:
        old_titles = [
            "第二十章 甲",
            "第二十一章 乙",
            "第二十二章 丙",
            "第二十三章 重複",
            "第二十四章 丁",
            "第二十五章 戊",
            "第二十六章 重複",
        ]
        new_titles = [
            "第十七章 甲",
            "第十八章 乙",
            "第十九章 丙",
            "第二十章 重複",
            "第二十一章 丁",
            "第二十二章 戊",
            "第二十三章 重複",
        ]
        rows = [
            {
                "idx": index,
                "title": title,
                "kind": "chapter",
                "content": f"正文{index}。",
                "url": f"chapter-{index}",
                "word_count": 4,
                "crawled_at": "2026-01-01T00:00:00+00:00",
                "volume_title_override": None,
            }
            for index, title in enumerate(old_titles, start=1)
        ]
        # 旧的原文对齐会被重复的「重複」标题带偏，把前面 3 章误判成删除。
        # 忽略「第X章」编号只按标题文字对齐，7 章都要保留并改成新编号。
        result = rewrite_rows_for_titles(rows, new_titles, book_id="book-1")
        self.assertEqual([row["title"] for row in result], new_titles)
        self.assertEqual(
            [row["content"] for row in result],
            [row["content"] for row in rows],
        )
        self.assertEqual([row["url"] for row in result], [row["url"] for row in rows])


class TitleTextRewriteTests(unittest.TestCase):
    def test_combined_volume_chapter_heading_is_split_before_parsing(self) -> None:
        text = (
            "第一卷第一章 初来\n"
            "正文一。\n"
            "第二卷 新篇\n"
            "第二章 再见\n"
            "正文二。\n"
            "第一卷 新篇\n"
            "第三章 三重\n"
            "正文三。\n"
        )
        cleaned, _changed = apply_title_scripts_to_text(text, SCRIPTS_DIR, [NORMALIZE_SCRIPT])
        chapters = parse_uploaded_txt(cleaned)
        self.assertEqual(
            [(item.kind, item.title, item.content) for item in chapters],
            [
                ("volume", "第一卷", ""),
                ("chapter", "第一章 初来", "正文一。"),
                ("volume", "第二卷 新篇", ""),
                ("chapter", "第二章 再见", "正文二。"),
                ("chapter", "第三章 三重", "正文三。"),
            ],
        )

    def test_repeated_volume_heading_is_removed_from_text(self) -> None:
        text = (
            "第一卷 风起云涌\n"
            "第一章 初来\n"
            "正文一。\n"
            "第二卷 潜龙勿用\n"
            "第二章 再见\n"
            "正文二。\n"
            "第一卷 风起云涌\n"
            "第三章 三见\n"
            "正文三。\n"
        )
        cleaned, _changed = apply_title_scripts_to_text(text, SCRIPTS_DIR, [NORMALIZE_SCRIPT])
        chapters = parse_uploaded_txt(cleaned)
        self.assertEqual(
            [(item.kind, item.title) for item in chapters],
            [
                ("volume", "第一卷 风起云涌"),
                ("chapter", "第一章 初来"),
                ("volume", "第二卷 潜龙勿用"),
                ("chapter", "第二章 再见"),
                ("chapter", "第三章 三见"),
            ],
        )
        self.assertNotIn("第一卷 风起云涌\n第三章", cleaned)

    def test_add_space_to_title_keeps_duplicate_volume_lines_in_uploaded_text(self) -> None:
        text = (
            "第一卷甲\n"
            "第一章一\n"
            "正文一。\n"
            "第一卷 甲\n"
            "第二章二\n"
            "正文二。\n"
        )
        cleaned, _changed = apply_title_scripts_to_text(
            text, SCRIPTS_DIR, [ADD_SPACE_SCRIPT]
        )
        self.assertEqual(
            cleaned,
            "第一卷 甲\n第一章 一\n正文一。\n第一卷 甲\n第二章 二\n正文二。\n",
        )

    def test_title_scripts_only_receive_titles_not_body_lines(self) -> None:
        with TemporaryDirectory() as tempdir:
            directory = Path(tempdir)
            (directory / "check_title.py").write_text(
                "from ebook_crawler.preprocess import PreprocessScript\n\n\n"
                "class CheckTitle(PreprocessScript):\n"
                "    def get_docs(self):\n"
                "        return '只接受标题行的脚本'\n"
                "    def get_target(self):\n"
                "        return 'title'\n"
                "    def get_changed_line_count(self):\n"
                "        return 0\n"
                "    def do_clean(self, lines):\n"
                "        if any('正文' in line or '段落' in line for line in lines):\n"
                "            raise ValueError('收到正文行')\n"
                "        return lines\n",
                encoding="utf-8",
            )
            text = "第一章 开始\n正文段落一。\n\n第二章 继续\n正文段落二。\n"
            cleaned, _changed = apply_title_scripts_to_text(
                text, directory, ["check_title.py"]
            )
            self.assertEqual(cleaned, text)


class ContentCleaningTests(unittest.TestCase):
    def write_content_script(self, directory: Path, body: str, *, name: str = "content.py") -> str:
        (directory / name).write_text(
            "from ebook_crawler.preprocess import PreprocessScript, count_changed_lines\n\n\n"
            "class ContentScript(PreprocessScript):\n"
            "    def get_docs(self):\n"
            "        return '正文清洗测试脚本'\n"
            "    def get_target(self):\n"
            "        return 'content'\n"
            "    def get_changed_line_count(self):\n"
            "        return getattr(self, '_changed', 0)\n"
            "    def do_clean(self, lines):\n"
            "        result = self._clean(lines)\n"
            "        self._changed = count_changed_lines(lines, result)\n"
            "        return result\n"
            "    def _clean(self, lines):\n"
            + body,
            encoding="utf-8",
        )
        return name

    def test_content_cleaning_ignores_blank_lines_and_rebuilds_text(self) -> None:
        with TemporaryDirectory() as tempdir:
            directory = Path(tempdir)
            name = self.write_content_script(
                directory,
                "        if any(not line.strip() for line in lines):\n"
                "            raise ValueError('收到空行')\n"
                "        return [line.replace('广告', '') for line in lines]\n",
            )
            content = "第一段。\n\n广告第二段。\n   \n第三段。\n"
            self.assertEqual(
                clean_chapter_content(content, directory, [name])[0],
                "第一段。\n\n第二段。\n\n第三段。",
            )

    def test_content_cleaning_skips_empty_chapter_content(self) -> None:
        with TemporaryDirectory() as tempdir:
            directory = Path(tempdir)
            name = self.write_content_script(
                directory, "        raise AssertionError('不应被调用')\n"
            )
            self.assertEqual(clean_chapter_content("  \n", directory, [name])[0], "  \n")
            self.assertEqual(clean_chapter_content("", directory, [name])[0], "")

    def test_content_script_error_mentions_script_name(self) -> None:
        with TemporaryDirectory() as tempdir:
            directory = Path(tempdir)
            name = self.write_content_script(
                directory, "        raise ValueError('测试错误')\n"
            )
            with self.assertRaises(PreprocessError) as caught:
                clean_chapter_content("正文。", directory, [name])
            self.assertIn(name, str(caught.exception))
            self.assertIn("测试错误", str(caught.exception))


class ScriptContractTests(unittest.TestCase):
    def describe(self, source: str) -> dict:
        with TemporaryDirectory() as tempdir:
            directory = Path(tempdir)
            (directory / "script.py").write_text(source, encoding="utf-8")
            return compose_scripts(directory, None)[0]

    def test_module_functions_without_subclass_are_rejected(self) -> None:
        info = self.describe(
            "def get_docs():\n    return 'x'\n"
            "def get_target():\n    return 'title'\n"
            "def do_clean(lines):\n    return lines\n"
        )
        self.assertIsNone(info["target"])
        self.assertIn("必须定义一个继承 PreprocessScript 的类", info["error"])

    def test_missing_abstract_method_is_reported(self) -> None:
        info = self.describe(
            "from ebook_crawler.preprocess import PreprocessScript\n\n"
            "class Script(PreprocessScript):\n"
            "    def get_docs(self):\n        return 'x'\n"
            "    def do_clean(self, lines):\n        return lines\n"
        )
        self.assertIsNone(info["target"])
        self.assertIn("get_target", info["error"])

    def test_invalid_target_value_is_reported(self) -> None:
        info = self.describe(
            "from ebook_crawler.preprocess import PreprocessScript\n\n"
            "class Script(PreprocessScript):\n"
            "    def get_docs(self):\n        return 'x'\n"
            "    def get_target(self):\n        return 'volume'\n"
            "    def get_changed_line_count(self):\n        return 0\n"
            "    def do_clean(self, lines):\n        return lines\n"
        )
        self.assertIsNone(info["target"])
        self.assertIn("get_target() 只能返回", info["error"])

    def test_multiple_concrete_classes_are_rejected(self) -> None:
        source = (
            "from ebook_crawler.preprocess import PreprocessScript\n\n"
            "class One(PreprocessScript):\n"
            "    def get_docs(self):\n        return 'one'\n"
            "    def get_target(self):\n        return 'title'\n"
            "    def get_changed_line_count(self):\n        return 0\n"
            "    def do_clean(self, lines):\n        return lines\n\n"
            "class Two(One):\n"
            "    pass\n"
        )
        info = self.describe(source)
        self.assertIn("只能定义一个", info["error"])

    def test_get_docs_and_get_target_must_return_strings(self) -> None:
        info = self.describe(
            "from ebook_crawler.preprocess import PreprocessScript\n\n"
            "class Script(PreprocessScript):\n"
            "    def get_docs(self):\n        return 123\n"
            "    def get_target(self):\n        return 'title'\n"
            "    def get_changed_line_count(self):\n        return 0\n"
            "    def do_clean(self, lines):\n        return lines\n"
        )
        self.assertIn("get_docs() 必须返回字符串", info["error"])

    def test_missing_changed_line_count_method_is_reported(self) -> None:
        info = self.describe(
            "from ebook_crawler.preprocess import PreprocessScript\n\n"
            "class Script(PreprocessScript):\n"
            "    def get_docs(self):\n        return 'x'\n"
            "    def get_target(self):\n        return 'title'\n"
            "    def do_clean(self, lines):\n        return lines\n"
        )
        self.assertIn("get_changed_line_count", info["error"])


class PreprocessApiTests(ApiTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.service.auto_translate_on_complete = False
        self.scripts_dir = Path(self.tempdir.name) / "deal_e_book"
        self.scripts_dir.mkdir()
        self.service.preprocess_dir = self.scripts_dir

    def write_script(self, name: str, source: str) -> None:
        (self.scripts_dir / name).write_text(source, encoding="utf-8")

    def write_append_scripts(self, target: str = "title") -> None:
        prefix = "t" if target == "title" else "c"
        self.write_script(f"a_{prefix}.py", append_script_source(target, "A"))
        self.write_script(f"b_{prefix}.py", append_script_source(target, "B"))

    def upload(self, text: str, *, filename: str = "预处理测试.txt"):
        payload = {
            "filename": filename,
            "file_base64": base64.b64encode(text.encode("utf-8")).decode("ascii"),
        }
        return self.post("/api/library/upload", payload)

    def save_enabled(self, order: list[str], enabled: set[str] | None = None):
        if enabled is None:
            enabled = set(order)
        return self.post(
            "/api/preprocess-settings",
            {
                "scripts": [
                    {"name": name, "enabled": name in enabled} for name in order
                ]
            },
        )

    def clean_books(self, book_ids: list[str]):
        return self.post("/api/preprocess/clean", {"book_ids": book_ids})

    def chapter_titles_and_kinds(self, book_id: str) -> list[tuple[str, str]]:
        response = self.get(f"/api/books/{book_id}/chapters")
        self.assertEqual(response.status_code, 200, response.text)
        return [
            (item["title"], item.get("kind") or "chapter")
            for item in response.json()["chapters"]
        ]

    def test_settings_lists_scripts_with_targets_and_docs(self) -> None:
        self.write_script("a_title.py", append_script_source("title", "A"))
        self.write_script("b_content.py", append_script_source("content", "B"))
        response = self.get("/api/preprocess-settings")
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["directory_name"], "deal_e_book")
        self.assertEqual(
            [
                (item["name"], item["target"], item["enabled"], item["error"])
                for item in data["scripts"]
            ],
            [
                ("a_title.py", "title", False, None),
                ("b_content.py", "content", False, None),
            ],
        )
        self.assertTrue(all(item["description"] for item in data["scripts"]))

    def test_settings_persist_selection_and_order(self) -> None:
        self.write_append_scripts("title")
        response = self.save_enabled(["b_t.py", "a_t.py"])
        self.assertEqual(response.status_code, 200, response.text)
        scripts = response.json()["scripts"]
        self.assertEqual(
            [item["name"] for item in scripts], ["b_t.py", "a_t.py"]
        )
        self.assertTrue(all(item["enabled"] for item in scripts))

        again = self.get("/api/preprocess-settings").json()["scripts"]
        self.assertEqual(
            [item["name"] for item in again], ["b_t.py", "a_t.py"]
        )
        self.assertTrue(all(item["enabled"] for item in again))
        stored = json.loads(
            self.service.db.get_app_setting(PREPROCESS_SETTINGS_KEY) or "{}"
        )
        self.assertEqual(stored["order"], ["b_t.py", "a_t.py"])
        self.assertEqual(stored["enabled"], ["b_t.py", "a_t.py"])

    def test_toggle_persists_and_disables_script(self) -> None:
        self.write_append_scripts("title")
        response = self.save_enabled(["a_t.py", "b_t.py"], {"b_t.py"})
        self.assertEqual(response.status_code, 200, response.text)
        scripts = response.json()["scripts"]
        self.assertEqual(
            [(item["name"], item["enabled"]) for item in scripts],
            [("a_t.py", False), ("b_t.py", True)],
        )
        again = self.get("/api/preprocess-settings").json()["scripts"]
        self.assertEqual(
            [(item["name"], item["enabled"]) for item in again],
            [("a_t.py", False), ("b_t.py", True)],
        )

    def test_upload_runs_title_scripts_in_saved_order(self) -> None:
        self.write_append_scripts("title")
        response = self.upload("第一章 原样\n正文。\n")
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["preprocess_scripts"], [])
        book_id = response.json()["book"]["id"]
        self.assertEqual(
            self.chapter_titles_and_kinds(book_id), [("第一章 原样", "chapter")]
        )

        self.assertEqual(self.save_enabled(["a_t.py", "b_t.py"]).status_code, 200)
        response = self.upload("第一章 原样\n正文。\n")
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            response.json()["preprocess_scripts"], ["a_t.py", "b_t.py"]
        )
        self.assertEqual(response.json()["preprocess_changed_lines"], 2)
        book_id = response.json()["book"]["id"]
        self.assertEqual(
            self.chapter_titles_and_kinds(book_id),
            [("第一章 原样AB", "chapter")],
        )
        detail = self.get(f"/api/books/{book_id}/chapters/1").json()
        self.assertEqual(detail["chapter"]["content"], "正文。")

    def test_changing_drag_order_changes_title_execution_order(self) -> None:
        self.write_append_scripts("title")
        self.save_enabled(["a_t.py", "b_t.py"])
        first = self.upload("第一章 一\n正文。\n").json()["book"]["id"]
        self.assertEqual(
            self.chapter_titles_and_kinds(first), [("第一章 一AB", "chapter")]
        )

        response = self.save_enabled(["b_t.py", "a_t.py"])
        self.assertEqual(response.status_code, 200, response.text)
        second = self.upload("第一章 二\n正文。\n").json()["book"]["id"]
        self.assertEqual(
            self.chapter_titles_and_kinds(second), [("第一章 二BA", "chapter")]
        )

    def test_upload_runs_content_scripts_per_chapter(self) -> None:
        self.write_append_scripts("content")
        self.save_enabled(["a_c.py", "b_c.py"])
        response = self.upload(
            "第一章 开始\n第一段。\n\n第二段。\n第二章 继续\n第三段。\n"
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            response.json()["preprocess_scripts"], ["a_c.py", "b_c.py"]
        )
        self.assertEqual(response.json()["preprocess_changed_lines"], 6)
        book_id = response.json()["book"]["id"]
        self.assertEqual(
            self.chapter_titles_and_kinds(book_id),
            [("第一章 开始", "chapter"), ("第二章 继续", "chapter")],
        )
        first = self.get(f"/api/books/{book_id}/chapters/1").json()
        self.assertEqual(
            first["chapter"]["content"], "第一段。AB\n\n第二段。AB"
        )
        second = self.get(f"/api/books/{book_id}/chapters/2").json()
        self.assertEqual(second["chapter"]["content"], "第三段。AB")

    def test_title_and_content_targets_run_independently(self) -> None:
        self.write_append_scripts("title")
        self.write_append_scripts("content")
        self.save_enabled(
            ["a_t.py", "b_t.py", "a_c.py", "b_c.py"], {"a_t.py", "a_c.py"}
        )
        response = self.upload("第一章 开始\n正文。\n")
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            response.json()["preprocess_scripts"], ["a_t.py", "a_c.py"]
        )
        book_id = response.json()["book"]["id"]
        self.assertEqual(
            self.chapter_titles_and_kinds(book_id), [("第一章 开始A", "chapter")]
        )
        detail = self.get(f"/api/books/{book_id}/chapters/1").json()
        self.assertEqual(detail["chapter"]["content"], "正文。A")

    def test_upload_does_not_pass_blank_lines_to_content_scripts(self) -> None:
        self.write_script(
            "no_blank.py",
            "from ebook_crawler.preprocess import PreprocessScript\n\n\n"
            "class NoBlank(PreprocessScript):\n"
            "    def get_docs(self):\n        return '校验正文行没有空行'\n"
            "    def get_target(self):\n        return 'content'\n"
            "    def get_changed_line_count(self):\n        return 0\n"
            "    def do_clean(self, lines):\n"
            "        if any(not line.strip() for line in lines):\n"
            "            raise ValueError('收到空行')\n"
            "        return lines\n",
        )
        self.save_enabled(["no_blank.py"])
        response = self.upload("第一章 开始\n\n正文。\n   \n第二章 继续\n\n正文二。\n")
        self.assertEqual(response.status_code, 201, response.text)
        book_id = response.json()["book"]["id"]
        self.assertEqual(
            [title for title, _kind in self.chapter_titles_and_kinds(book_id)],
            ["第一章 开始", "第二章 继续"],
        )

    def test_title_script_is_called_once_with_all_titles(self) -> None:
        log = Path(self.tempdir.name) / "title_calls.log"
        self.write_script(
            "log_title.py",
            "from pathlib import Path\n"
            "from ebook_crawler.preprocess import PreprocessScript\n\n\n"
            "class LogTitle(PreprocessScript):\n"
            "    def get_docs(self):\n        return '记录一次收到的标题数量'\n"
            "    def get_target(self):\n        return 'title'\n"
            "    def get_changed_line_count(self):\n        return 0\n"
            "    def do_clean(self, lines):\n"
            f"        with Path({str(log)!r}).open('a', encoding='utf-8') as fh:\n"
            "            fh.write(str(len(lines)) + '\\n')\n"
            "        return lines\n",
        )
        self.save_enabled(["log_title.py"])
        response = self.upload(
            "第一章 开始\n正文一。\n第二章 继续\n正文二。\n第三章 结束\n正文三。\n"
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(log.read_text(encoding="utf-8").splitlines(), ["3"])

    def test_content_script_is_called_once_per_chapter(self) -> None:
        log = Path(self.tempdir.name) / "content_calls.log"
        self.write_script(
            "log_content.py",
            "from pathlib import Path\n"
            "from ebook_crawler.preprocess import PreprocessScript\n\n\n"
            "class LogContent(PreprocessScript):\n"
            "    def get_docs(self):\n        return '记录每章收到的正文行数'\n"
            "    def get_target(self):\n        return 'content'\n"
            "    def get_changed_line_count(self):\n        return 0\n"
            "    def do_clean(self, lines):\n"
            f"        with Path({str(log)!r}).open('a', encoding='utf-8') as fh:\n"
            "            fh.write(str(len(lines)) + '\\n')\n"
            "        return lines\n",
        )
        self.save_enabled(["log_content.py"])
        response = self.upload(
            "第一卷 风起\n第一章 开始\n第一段。\n\n第二段。\n第二章 继续\n第三段。\n"
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            sorted(int(value) for value in log.read_text(encoding="utf-8").splitlines()),
            [1, 2],
        )
        self.assertEqual(len(log.read_text(encoding="utf-8").splitlines()), 2)

    def test_bundled_title_scripts_fix_uploaded_txt(self) -> None:
        shutil.copyfile(SCRIPTS_DIR / "_base.py", self.scripts_dir / "_base.py")
        shutil.copyfile(SCRIPTS_DIR / NORMALIZE_SCRIPT, self.scripts_dir / NORMALIZE_SCRIPT)
        combined = (
            "第一卷第一章 初来\n"
            "正文一。\n"
            "第二卷 新篇\n"
            "第二章 再见\n"
            "正文二。\n"
            "第一卷 新篇\n"
            "第三章 三重\n"
            "正文三。\n"
        )
        self.save_enabled([NORMALIZE_SCRIPT], {NORMALIZE_SCRIPT})
        response = self.upload(combined)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["preprocess_scripts"], [NORMALIZE_SCRIPT])
        book_id = response.json()["book"]["id"]
        self.assertEqual(
            self.chapter_titles_and_kinds(book_id),
            [
                ("第一卷", "volume"),
                ("第一章 初来", "chapter"),
                ("第二卷 新篇", "volume"),
                ("第二章 再见", "chapter"),
                ("第三章 三重", "chapter"),
            ],
        )

    def test_clean_selected_book_with_title_script_and_changed_count(self) -> None:
        self.write_append_scripts("title")
        uploaded = self.upload("第一章 开始\n正文一。\n第二章 继续\n正文二。\n")
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        book_id = uploaded.json()["book"]["id"]
        self.save_enabled(["a_t.py"])

        response = self.clean_books([book_id])
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["errors"], [])
        result = data["results"][0]
        self.assertEqual(result["book_id"], book_id)
        self.assertEqual(result["changed_lines"], 2)
        self.assertEqual(result["title_changed_lines"], 2)
        self.assertEqual(result["content_changed_lines"], 0)
        self.assertIn("a_t.py", result["scripts"])
        self.assertTrue(data["backup_dir"])
        self.assertTrue(
            (self.service.data_dir / data["backup_dir"] / "library.sqlite3").is_file()
        )
        self.assertEqual(
            self.chapter_titles_and_kinds(book_id),
            [("第一章 开始A", "chapter"), ("第二章 继续A", "chapter")],
        )
        detail = self.get(f"/api/books/{book_id}/chapters/1").json()
        self.assertEqual(detail["chapter"]["content"], "正文一。")

    def test_clean_selected_book_with_content_script_counts_per_chapter(self) -> None:
        self.write_append_scripts("content")
        uploaded = self.upload(
            "第一章 开始\n第一段。\n\n第二段。\n第二章 继续\n第三段。\n"
        )
        book_id = uploaded.json()["book"]["id"]
        self.save_enabled(["a_c.py"])

        data = self.clean_books([book_id]).json()
        self.assertEqual(data["errors"], [])
        result = data["results"][0]
        self.assertEqual(result["changed_lines"], 3)
        self.assertEqual(result["content_changed_lines"], 3)
        self.assertEqual(result["title_changed_lines"], 0)
        self.assertEqual(
            self.chapter_titles_and_kinds(book_id),
            [("第一章 开始", "chapter"), ("第二章 继续", "chapter")],
        )
        first = self.get(f"/api/books/{book_id}/chapters/1").json()
        self.assertEqual(first["chapter"]["content"], "第一段。A\n\n第二段。A")
        second = self.get(f"/api/books/{book_id}/chapters/2").json()
        self.assertEqual(second["chapter"]["content"], "第三段。A")

    def test_clean_of_converted_book_auto_restarts_simplified_conversion(self) -> None:
        shutil.copyfile(SCRIPTS_DIR / "_base.py", self.scripts_dir / "_base.py")
        shutil.copyfile(
            SCRIPTS_DIR / CLEAN_CONTENT_TITLE_SCRIPT,
            self.scripts_dir / CLEAN_CONTENT_TITLE_SCRIPT,
        )
        uploaded = self.upload(
            "第一章 初見\n第一段測試正文。\n\n第二章 再會\n第二段測試正文。\n"
        )
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        book_id = uploaded.json()["book"]["id"]
        # 正文里重复的章节标题（爬取书常见）需要清洗掉。
        replaced = self.post(
            f"/api/books/{book_id}/chapters/1/replace",
            {"content": "第一章 初見\n\n第一段測試正文。"},
        )
        self.assertEqual(replaced.status_code, 200, replaced.text)
        conversion = self.post(f"/api/books/{book_id}/simplify")
        self.assertEqual(conversion.status_code, 202, conversion.text)
        converted = self.wait_for_simplified(book_id)
        self.assertEqual(converted["simplified_status"], "done", converted)
        first = self.get(f"/api/books/{book_id}/chapters/1").json()["chapter"]
        self.assertIn("第一章 初見\n\n第一段测试正文。", first["simplified_content"])

        self.service.auto_translate_on_complete = True
        self.save_enabled([CLEAN_CONTENT_TITLE_SCRIPT])
        response = self.clean_books([book_id])
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["errors"], [])
        result = data["results"][0]
        self.assertGreater(result["changed_lines"], 0)
        self.assertTrue(result["simplified_invalidated"])
        self.assertTrue(result["simplified_requeued"])
        self.assertEqual(data["simplified_requeued"], 1)

        reconverted = self.wait_for_simplified(book_id)
        self.assertEqual(reconverted["simplified_status"], "done", reconverted)
        self.assertTrue(reconverted["has_simplified"])
        after = self.get(f"/api/books/{book_id}/chapters/1").json()["chapter"]
        self.assertNotIn("第一章 初見", after["simplified_content"])
        self.assertIn("第一段测试正文。", after["simplified_content"])
        # 清洗只改原文，自动重转后页面不应再显示「转为简体」。
        download = self.get(f"/api/books/{book_id}/download?format=simplified")
        self.assertEqual(download.status_code, 200, download.text)
        self.assertIn(
            "第一段测试正文。", download.content.decode("utf-8-sig")
        )

    def test_clean_book_with_bundled_renumber_scripts(self) -> None:
        for name in (
            "_base.py",
            "_numeral.py",
            RENUMBER_CHAPTERS_SCRIPT,
            RENUMBER_VOLUMES_SCRIPT,
        ):
            shutil.copyfile(SCRIPTS_DIR / name, self.scripts_dir / name)
        uploaded = self.upload(
            "第一卷 甲\n"
            "第620章 开始\n"
            "正文一。\n"
            "第261章 中间\n"
            "正文二。\n"
            "第三卷 乙\n"
            "第622章 结束\n"
            "正文三。\n"
        )
        book_id = uploaded.json()["book"]["id"]
        self.save_enabled(
            [RENUMBER_CHAPTERS_SCRIPT, RENUMBER_VOLUMES_SCRIPT]
        )
        data = self.clean_books([book_id]).json()
        self.assertEqual(data["errors"], [])
        self.assertEqual(data["results"][0]["changed_lines"], 2)
        self.assertEqual(
            self.chapter_titles_and_kinds(book_id),
            [
                ("第一卷 甲", "volume"),
                ("第620章 开始", "chapter"),
                ("第621章 中间", "chapter"),
                ("第二卷 乙", "volume"),
                ("第622章 结束", "chapter"),
            ],
        )

    def test_clean_book_normalize_removes_duplicate_volume_rows(self) -> None:
        for name in ("_base.py", NORMALIZE_SCRIPT):
            shutil.copyfile(SCRIPTS_DIR / name, self.scripts_dir / name)
        uploaded = self.upload(
            "第一卷 风起云涌\n"
            "第一章 初来\n"
            "正文一。\n"
            "第二卷 潜龙勿用\n"
            "第二章 再见\n"
            "正文二。\n"
            "第一卷 风起云涌\n"
            "第三章 三见\n"
            "正文三。\n"
        )
        book_id = uploaded.json()["book"]["id"]
        self.save_enabled([NORMALIZE_SCRIPT])
        data = self.clean_books([book_id]).json()
        self.assertEqual(data["errors"], [])
        self.assertEqual(data["results"][0]["changed_lines"], 1)
        self.assertEqual(
            self.chapter_titles_and_kinds(book_id),
            [
                ("第一卷 风起云涌", "volume"),
                ("第一章 初来", "chapter"),
                ("第二卷 潜龙勿用", "volume"),
                ("第二章 再见", "chapter"),
                ("第三章 三见", "chapter"),
            ],
        )
        detail = self.get(f"/api/books/{book_id}/chapters/5").json()
        self.assertEqual(detail["chapter"]["content"], "正文三。")

    def test_title_script_cannot_delete_chapter_with_content(self) -> None:
        self.write_script(
            "drop.py",
            "from ebook_crawler.preprocess import PreprocessScript, count_changed_lines\n\n\n"
            "class Drop(PreprocessScript):\n"
            "    def get_docs(self):\n        return '删除最后一个标题'\n"
            "    def get_target(self):\n        return 'title'\n"
            "    def get_changed_line_count(self):\n        return self._changed\n"
            "    def do_clean(self, lines):\n"
            "        result = lines[:-1]\n"
            "        self._changed = count_changed_lines(lines, result)\n"
            "        return result\n",
        )
        uploaded = self.upload("第一章 开始\n正文一。\n第二章 继续\n正文二。\n")
        book_id = uploaded.json()["book"]["id"]
        self.save_enabled(["drop.py"])
        response = self.clean_books([book_id])
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("有正文", response.json()["error"])
        self.assertEqual(
            self.chapter_titles_and_kinds(book_id),
            [("第一章 开始", "chapter"), ("第二章 继续", "chapter")],
        )

    def test_clean_books_validates_selection_and_enabled_scripts(self) -> None:
        uploaded = self.upload("第一章 开始\n正文。\n")
        book_id = uploaded.json()["book"]["id"]
        response = self.clean_books([])
        self.assertEqual(response.status_code, 400)
        response = self.clean_books([book_id])
        self.assertEqual(response.status_code, 400)
        self.assertIn("勾选至少一个脚本", response.json()["error"])
        self.write_append_scripts("title")
        self.save_enabled(["a_t.py"])
        response = self.clean_books(["missing-book"])
        self.assertEqual(response.status_code, 404)

    def test_script_execution_error_is_reported_and_blocks_upload(self) -> None:
        self.write_script(
            "boom.py",
            "from ebook_crawler.preprocess import PreprocessScript\n\n\n"
            "class Boom(PreprocessScript):\n"
            "    def get_docs(self):\n        return '会出错的脚本'\n"
            "    def get_target(self):\n        return 'content'\n"
            "    def get_changed_line_count(self):\n        return 0\n"
            "    def do_clean(self, lines):\n"
            "        raise RuntimeError('boom 测试错误')\n",
        )
        self.save_enabled(["boom.py"])
        response = self.upload("第一章 开始\n正文。\n")
        self.assertEqual(response.status_code, 400, response.text)
        message = response.json()["error"]
        self.assertIn("预处理脚本执行失败", message)
        self.assertIn("boom.py", message)
        self.assertIn("boom 测试错误", message)
        self.assertEqual(self.dashboard()["books"], [])

        self.save_enabled(["boom.py"], set())
        response = self.upload("第一章 开始\n正文。\n")
        self.assertEqual(response.status_code, 201, response.text)

    def test_invalid_script_return_value_is_reported(self) -> None:
        self.write_script(
            "bad_return.py",
            "from ebook_crawler.preprocess import PreprocessScript\n\n\n"
            "class BadReturn(PreprocessScript):\n"
            "    def get_docs(self):\n        return '返回错误类型'\n"
            "    def get_target(self):\n        return 'content'\n"
            "    def get_changed_line_count(self):\n        return 0\n"
            "    def do_clean(self, lines):\n"
            "        return '不是列表'\n",
        )
        self.save_enabled(["bad_return.py"])
        response = self.upload("第一章 开始\n正文。\n")
        self.assertEqual(response.status_code, 400, response.text)
        message = response.json()["error"]
        self.assertIn("bad_return.py", message)
        self.assertIn("必须返回列表", message)

    def test_script_list_reports_contract_errors(self) -> None:
        self.write_script(
            "broken.py",
            "from ebook_crawler.preprocess import PreprocessScript\n\n\n"
            "class Broken(PreprocessScript):\n"
            "    def get_docs(self):\n        return '缺少目标'\n"
            "    def get_changed_line_count(self):\n        return 0\n"
            "    def do_clean(self, lines):\n        return lines\n",
        )
        scripts = self.get("/api/preprocess-settings").json()["scripts"]
        self.assertEqual([item["name"] for item in scripts], ["broken.py"])
        self.assertEqual(scripts[0]["description"], "")
        self.assertIn("get_target", scripts[0]["error"] or "")
        self.assertIsNone(scripts[0]["target"])
        self.assertFalse(scripts[0]["enabled"])

        self.save_enabled(["broken.py"])
        response = self.upload("第一章 开始\n正文。\n")
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("broken.py", response.json()["error"])

    def test_settings_payload_validation(self) -> None:
        self.write_append_scripts("title")
        for payload in (
            {},
            {"scripts": "not-a-list"},
            {"scripts": [{"name": "missing.py", "enabled": True}]},
            {"scripts": [{"name": "a_t.py", "enabled": "yes"}]},
            {"scripts": [{"name": "a_t.py"}]},
        ):
            response = self.post("/api/preprocess-settings", payload)
            self.assertEqual(response.status_code, 400, (payload, response.text))

    def test_partial_payload_keeps_existing_state_for_omitted_scripts(self) -> None:
        self.write_append_scripts("title")
        self.save_enabled(["b_t.py", "a_t.py"], {"a_t.py"})
        # b 被提到、a 没被提到：a 的启用状态和原有顺序都保留。
        response = self.post(
            "/api/preprocess-settings",
            {"scripts": [{"name": "b_t.py", "enabled": False}]},
        )
        self.assertEqual(response.status_code, 200, response.text)
        scripts = response.json()["scripts"]
        self.assertEqual(
            [(item["name"], item["enabled"]) for item in scripts],
            [("b_t.py", False), ("a_t.py", True)],
        )

    def test_frontend_exposes_two_column_preprocess_ui(self) -> None:
        page = self.get("/").text
        self.assertIn('data-settings-tab="preprocess"', page)
        self.assertIn('id="preprocessAllList"', page)
        self.assertIn('id="preprocessOrderList"', page)
        self.assertIn('id="preprocessFilterTags"', page)
        self.assertIn('data-preprocess-filter="title_level_1"', page)
        self.assertIn('data-preprocess-filter="title_level_2"', page)
        self.assertIn('data-preprocess-filter="content"', page)
        self.assertIn('id="preprocessReloadBtn"', page)
        self.assertIn('id="preprocessBookList"', page)
        self.assertIn('id="preprocessSelectAllBooks"', page)
        self.assertIn('id="preprocessCleanBtn"', page)
        self.assertIn("get_changed_line_count()", page)
        script = self.get("/static/app.js").text
        for token in (
            "/api/preprocess-settings",
            "/api/preprocess/clean",
            "handlePreprocessDragStart",
            "handlePreprocessDragOver",
            "handlePreprocessDragEnd",
            "handlePreprocessToggle",
            "handlePreprocessFilterChange",
            "preprocessScriptMatchesFilters",
            "handlePreprocessBookChange",
            "handlePreprocessSelectAllChange",
            "submitPreprocessClean",
            "预处理清洗任务已清洗",
            "usage_count",
            "last_used_at",
        ):
            self.assertIn(token, script)
        style = self.get("/static/style.css").text
        self.assertIn(".preprocess-item.is-dragging", style)
        self.assertIn(".preprocess-filter-tag.is-active", style)
        self.assertIn(".preprocess-pool-item.is-picked", style)
        self.assertIn(".preprocess-group-title", style)


class PreprocessDirConfigTests(unittest.TestCase):
    def test_default_and_env_override_preprocess_dir(self) -> None:
        with TemporaryDirectory() as tempdir:
            target = Path(tempdir) / "scripts"
            with patch.dict(os.environ, {"EBOOK_PREPROCESS_DIR": str(target)}):
                settings = Settings.from_env()
            self.assertEqual(settings.preprocess_dir, target.resolve())

            with patch.dict(os.environ, {"EBOOK_PREPROCESS_DIR": ""}):
                defaults = Settings.from_env()
            self.assertEqual(
                defaults.preprocess_dir,
                (PROJECT_ROOT / "deal_e_book").resolve(),
            )


if __name__ == "__main__":
    unittest.main()
