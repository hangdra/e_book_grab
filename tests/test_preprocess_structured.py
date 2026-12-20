from __future__ import annotations

import base64
import json
import unittest
from pathlib import Path

from ebook_crawler.preprocess import (
    CONTENT_TARGET,
    TITLE_LEVEL_1_TARGET,
    TITLE_LEVEL_2_TARGET,
    PreprocessError,
    apply_script_records,
    build_script_records,
    normalize_target,
)
from tests.test_service import ApiTestBase


def sample_rows():
    """两卷 + 三章 + 一章无卷，形状和 get_all_chapters(include_content=True) 一样。"""
    stamp = "2026-01-01T00:00:00.000000+00:00"
    return [
        {
            "id": 1, "idx": 1, "kind": "volume", "title": "第一卷 甲",
            "title_updated_at": stamp,
        },
        {
            "id": 2, "idx": 2, "kind": "chapter", "title": "第一章 开始",
            "volume_id": 1, "volume_title": "第一卷 甲",
            "content": "第一段。\n\n第二段。", "word_count": 8,
            "title_updated_at": stamp, "content_updated_at": stamp,
        },
        {
            "id": 3, "idx": 3, "kind": "chapter", "title": "第二章 继续",
            "volume_id": 1, "volume_title": "第一卷 甲",
            "content": "第三段。", "word_count": 4,
            "title_updated_at": stamp, "content_updated_at": stamp,
        },
        {
            "id": 4, "idx": 4, "kind": "volume", "title": "第二卷 乙",
            "title_updated_at": stamp,
        },
        {
            "id": 5, "idx": 5, "kind": "chapter", "title": "第三章 结束",
            "volume_id": 4, "volume_title": "第二卷 乙",
            "content": "第四段。", "word_count": 4,
            "title_updated_at": stamp, "content_updated_at": stamp,
        },
        {
            "id": 6, "idx": 6, "kind": "chapter", "title": "番外",
            "volume_id": None, "volume_title": "",
            "content": "", "word_count": 0,
            "title_updated_at": stamp, "content_updated_at": stamp,
        },
    ]


class StructuredTargetTests(unittest.TestCase):
    def test_normalize_target_returns_field_list(self) -> None:
        self.assertEqual(
            normalize_target("title"),
            [TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET],
        )
        self.assertEqual(
            normalize_target([TITLE_LEVEL_2_TARGET, CONTENT_TARGET]),
            [TITLE_LEVEL_2_TARGET, CONTENT_TARGET],
        )
        self.assertEqual(
            normalize_target([CONTENT_TARGET, CONTENT_TARGET]), [CONTENT_TARGET]
        )
        self.assertEqual(
            normalize_target([TITLE_LEVEL_1_TARGET]), [TITLE_LEVEL_1_TARGET]
        )
        with self.assertRaises(PreprocessError):
            normalize_target(["bogus"])
        with self.assertRaises(PreprocessError):
            normalize_target([])
        with self.assertRaises(PreprocessError):
            normalize_target(123)

    def test_volume_only_gets_one_record_per_volume(self) -> None:
        records = build_script_records(sample_rows(), [TITLE_LEVEL_1_TARGET])
        self.assertEqual(
            records,
            [
                {TITLE_LEVEL_1_TARGET: "第一卷 甲"},
                {TITLE_LEVEL_1_TARGET: "第二卷 乙"},
            ],
        )

    def test_combination_gets_one_record_per_chapter(self) -> None:
        records = build_script_records(
            sample_rows(), [TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET]
        )
        # 章标题 4 条（含一卷一章、无卷的番外）；卷标题为每一章重复一次。
        self.assertEqual(
            records,
            [
                {TITLE_LEVEL_1_TARGET: "第一卷 甲", TITLE_LEVEL_2_TARGET: "第一章 开始"},
                {TITLE_LEVEL_1_TARGET: "第一卷 甲", TITLE_LEVEL_2_TARGET: "第二章 继续"},
                {TITLE_LEVEL_1_TARGET: "第二卷 乙", TITLE_LEVEL_2_TARGET: "第三章 结束"},
                {TITLE_LEVEL_1_TARGET: "", TITLE_LEVEL_2_TARGET: "番外"},
            ],
        )
        # 没有点名字段不应出现在数据里。
        for record in records:
            self.assertNotIn(CONTENT_TARGET, record)

    def test_content_only_gets_lines_array_per_chapter(self) -> None:
        records = build_script_records(sample_rows(), [CONTENT_TARGET])
        self.assertEqual(len(records), 4)
        self.assertEqual(
            records[0], {CONTENT_TARGET: ["第一段。", "第二段。"]}
        )
        self.assertEqual(records[3], {CONTENT_TARGET: []})

    def test_all_fields_record_keeps_volume_and_chapter_one_to_one(self) -> None:
        records = build_script_records(
            sample_rows(),
            [TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET, CONTENT_TARGET],
        )
        self.assertEqual(len(records), 4)
        self.assertEqual(records[0]["title_level_1"], "第一卷 甲")
        self.assertEqual(records[0]["title_level_2"], "第一章 开始")
        self.assertEqual(records[0]["content"], ["第一段。", "第二段。"])

    def test_apply_changes_volume_and_chapter_titles(self) -> None:
        rows = sample_rows()
        records = build_script_records(
            rows, [TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET]
        )
        for record in records:
            if record[TITLE_LEVEL_1_TARGET]:
                record[TITLE_LEVEL_1_TARGET] += "!"
            record[TITLE_LEVEL_2_TARGET] += "?"
        result = apply_script_records(
            rows, [TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET], records,
            changed_at="2026-02-02T00:00:00.000000+00:00",
        )
        self.assertEqual(result[0]["title"], "第一卷 甲!")
        self.assertEqual(result[1]["title"], "第一章 开始?")
        self.assertEqual(result[1]["volume_title"], "第一卷 甲!")
        self.assertEqual(result[3]["title"], "第二卷 乙!")
        self.assertEqual(result[1]["title_updated_at"], "2026-02-02T00:00:00.000000+00:00")
        # 卷名只在卷记录里改一次。
        self.assertEqual(
            [row["title"] for row in result if row["kind"] == "volume"],
            ["第一卷 甲!", "第二卷 乙!"],
        )

    def test_apply_content_joins_lines_with_blank_line(self) -> None:
        rows = sample_rows()
        records = build_script_records(rows, [CONTENT_TARGET])
        records[0][CONTENT_TARGET].append("新增段。")
        records[1][CONTENT_TARGET] = ["改过的第三段。"]
        result = apply_script_records(rows, [CONTENT_TARGET], records)
        self.assertEqual(result[1]["content"], "第一段。\n\n第二段。\n\n新增段。")
        self.assertEqual(result[2]["content"], "改过的第三段。")
        self.assertNotEqual(result[1]["content_updated_at"], "2026-01-01T00:00:00.000000+00:00")

    def test_wrong_record_count_is_rejected(self) -> None:
        rows = sample_rows()
        records = build_script_records(rows, [TITLE_LEVEL_2_TARGET])
        with self.assertRaises(PreprocessError):
            apply_script_records(rows, [TITLE_LEVEL_2_TARGET], records[:-1])
        volume_records = build_script_records(rows, [TITLE_LEVEL_1_TARGET])
        with self.assertRaises(PreprocessError):
            apply_script_records(rows, [TITLE_LEVEL_1_TARGET], volume_records + volume_records[:1])

    def test_conflicting_volume_titles_for_one_volume_are_rejected(self) -> None:
        rows = sample_rows()
        records = build_script_records(
            rows, [TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET]
        )
        records[0][TITLE_LEVEL_1_TARGET] = "第一卷 改一"
        records[1][TITLE_LEVEL_1_TARGET] = "第一卷 改二"
        with self.assertRaises(PreprocessError):
            apply_script_records(
                rows, [TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET], records
            )

    def test_filling_volume_title_groups_volume_less_chapters(self) -> None:
        rows = [
            {
                "idx": 1, "kind": "chapter", "title": "第一章 开始",
                "volume_id": None, "volume_title": "", "content": "正文。",
                "word_count": 3, "title_updated_at": "t", "content_updated_at": "t",
            }
        ]
        records = build_script_records(
            rows, [TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET]
        )
        records[0][TITLE_LEVEL_1_TARGET] = "新生成的卷"
        result = apply_script_records(
            rows, [TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET], records
        )
        self.assertEqual(
            [(row["kind"], row["title"]) for row in result],
            [("volume", "新生成的卷"), ("chapter", "第一章 开始")],
        )
        self.assertEqual(result[1]["volume_title"], "新生成的卷")
        self.assertEqual([row["idx"] for row in result], [1, 2])


def structured_script_source(targets, body: str) -> str:
    return (
        "from ebook_crawler.preprocess import PreprocessScript, count_changed_lines\n\n\n"
        "class StructuredScript(PreprocessScript):\n"
        "    def get_docs(self):\n"
        "        return '结构化清洗测试脚本'\n"
        "    def get_target(self):\n"
        f"        return {targets!r}\n"
        "    def get_changed_line_count(self):\n"
        "        return getattr(self, '_changed', 0)\n"
        "    def do_clean(self, lines):\n"
        "        result = self._clean(lines)\n"
        "        self._changed = count_changed_lines(lines, result)\n"
        "        return result\n"
        "    def _clean(self, lines):\n"
        + body
    )


APPEND_TITLES_BODY = (
    "        for item in lines:\n"
    "            for field in ('title_level_1', 'title_level_2'):\n"
    "                if field in item:\n"
    "                    item[field] = item[field] + 'X'\n"
    "        return lines\n"
)


class StructuredServiceTests(ApiTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.service.auto_translate_on_complete = False
        self.scripts_dir = Path(self.tempdir.name) / "deal_e_book"
        self.scripts_dir.mkdir()
        self.service.preprocess_dir = self.scripts_dir

    def write_script(self, name: str, source: str) -> None:
        (self.scripts_dir / name).write_text(source, encoding="utf-8")

    def save_enabled(self, order: list[str]):
        return self.post(
            "/api/preprocess-settings",
            {"scripts": [{"name": name, "enabled": True} for name in order]},
        )

    def upload(self, text: str):
        return self.post(
            "/api/library/upload",
            {
                "filename": "结构化预处理测试.txt",
                "file_base64": base64.b64encode(text.encode("utf-8")).decode("ascii"),
            },
        )

    def clean_books(self, book_ids: list[str]):
        return self.post("/api/preprocess/clean", {"book_ids": book_ids})

    def chapters(self, book_id: str):
        return self.service.db.get_all_chapters(book_id, include_content=True)

    def test_upload_runs_structured_title_and_content_scripts(self) -> None:
        log = Path(self.tempdir.name) / "structured_calls.jsonl"
        body = (
            "        import json\n"
            f"        with open({str(log)!r}, 'a', encoding='utf-8') as fh:\n"
            "            fh.write(json.dumps(lines, ensure_ascii=False) + '\\n')\n"
            "        for item in lines:\n"
            "            item['title_level_1'] = item['title_level_1'] + 'V'\n"
            "            item['title_level_2'] = item['title_level_2'] + 'C'\n"
            "            item['content'] = [line + 'B' for line in item['content']]\n"
            "        return lines\n"
        )
        self.write_script(
            "structured.py",
            structured_script_source(
                [TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET, CONTENT_TARGET], body
            ),
        )
        self.save_enabled(["structured.py"])
        response = self.upload(
            "第一卷 甲\n第一章 开始\n第一段。\n第二段。\n第二章 继续\n第三段。\n"
        )
        self.assertEqual(response.status_code, 201, response.text)
        book_id = response.json()["book"]["id"]
        rows = self.chapters(book_id)
        volumes = [row for row in rows if row["kind"] == "volume"]
        chapters = [row for row in rows if row["kind"] != "volume"]
        self.assertEqual([row["title"] for row in volumes], ["第一卷 甲V"])
        self.assertEqual(
            [row["title"] for row in chapters],
            ["第一章 开始C", "第二章 继续C"],
        )
        self.assertEqual(chapters[0]["volume_title"], "第一卷 甲V")
        self.assertEqual(chapters[0]["content"], "第一段。B\n\n第二段。B")
        # 一次调用，章与正文 1:1：2 章 → 2 条数据，卷标题在两条里重复。
        calls = [
            json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(calls[0]), 2)
        self.assertEqual(
            [item["title_level_1"] for item in calls[0]],
            ["第一卷 甲", "第一卷 甲"],
        )
        self.assertEqual(
            [set(item) for item in calls[0]],
            [{"title_level_1", "title_level_2", "content"}] * 2,
        )

    def test_volume_only_script_receives_one_record_per_volume(self) -> None:
        log = Path(self.tempdir.name) / "volume_calls.jsonl"
        body = (
            "        import json\n"
            f"        with open({str(log)!r}, 'a', encoding='utf-8') as fh:\n"
            "            fh.write(json.dumps(lines, ensure_ascii=False) + '\\n')\n"
            "        for item in lines:\n"
            "            item['title_level_1'] = item['title_level_1'] + 'V'\n"
            "        return lines\n"
        )
        self.write_script(
            "volume_only.py",
            structured_script_source([TITLE_LEVEL_1_TARGET], body),
        )
        uploaded = self.upload(
            "第一卷 甲\n第一章 开始\n正文一。\n第二卷 乙\n第二章 继续\n正文二。\n"
        )
        book_id = uploaded.json()["book"]["id"]
        self.save_enabled(["volume_only.py"])
        data = self.clean_books([book_id]).json()
        self.assertEqual(data["errors"], [])
        calls = [
            json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            calls[0], [{"title_level_1": "第一卷 甲"}, {"title_level_1": "第二卷 乙"}]
        )
        self.assertEqual(
            [row["title"] for row in self.chapters(book_id) if row["kind"] == "volume"],
            ["第一卷 甲V", "第二卷 乙V"],
        )
        # 第二轮没有新的标题修改，卷标题脚本应被跳过。
        second = self.clean_books([book_id]).json()["results"][0]
        self.assertEqual(second["executed_scripts"], [])
        self.assertEqual(second["changed_lines"], 0)

    def test_combination_script_receives_chapter_count_and_repeated_volumes(self) -> None:
        log = Path(self.tempdir.name) / "combo_calls.jsonl"
        body = (
            "        import json\n"
            f"        with open({str(log)!r}, 'a', encoding='utf-8') as fh:\n"
            "            fh.write(json.dumps(lines, ensure_ascii=False) + '\\n')\n"
            "        for item in lines:\n"
            "            item['title_level_1'] = item['title_level_1'] + 'V'\n"
            "            item['title_level_2'] = item['title_level_2'] + 'C'\n"
            "        return lines\n"
        )
        self.write_script(
            "combo.py",
            structured_script_source(
                [TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET], body
            ),
        )
        uploaded = self.upload(
            "第一卷 甲\n第一章 开始\n正文一。\n第二章 继续\n正文二。\n"
            "第二卷 乙\n第三章 结束\n正文三。\n"
        )
        book_id = uploaded.json()["book"]["id"]
        self.save_enabled(["combo.py"])
        data = self.clean_books([book_id]).json()
        self.assertEqual(data["errors"], [])
        calls = [
            json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            calls[0],
            [
                {"title_level_1": "第一卷 甲", "title_level_2": "第一章 开始"},
                {"title_level_1": "第一卷 甲", "title_level_2": "第二章 继续"},
                {"title_level_1": "第二卷 乙", "title_level_2": "第三章 结束"},
            ],
        )
        # 第二轮没有标题修改，组合脚本也被跳过。
        second = self.clean_books([book_id]).json()["results"][0]
        self.assertEqual(second["executed_scripts"], [])

    def test_structured_script_receiving_wrong_number_of_records_is_reported(self) -> None:
        body = "        return lines[:-1]\n"
        self.write_script(
            "drop.py",
            structured_script_source([TITLE_LEVEL_2_TARGET], body),
        )
        uploaded = self.upload("第一章 开始\n正文一。\n第二章 继续\n正文二。\n")
        book_id = uploaded.json()["book"]["id"]
        self.save_enabled(["drop.py"])
        response = self.clean_books([book_id])
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("数量", response.json()["error"])
        self.assertEqual(
            [row["title"] for row in self.chapters(book_id)],
            ["第一章 开始", "第二章 继续"],
        )

    def test_structured_content_script_is_skipped_on_second_clean(self) -> None:
        body = (
            "        for item in lines:\n"
            "            item['content'] = [line + 'C' for line in item['content']]\n"
            "        return lines\n"
        )
        self.write_script(
            "content.py", structured_script_source([CONTENT_TARGET], body)
        )
        uploaded = self.upload("第一章 开始\n正文一。\n第二章 继续\n正文二。\n")
        book_id = uploaded.json()["book"]["id"]
        self.save_enabled(["content.py"])
        first = self.clean_books([book_id]).json()["results"][0]
        self.assertEqual(first["executed_scripts"], ["content.py"])
        self.assertEqual(self.chapters(book_id)[0]["content"], "正文一。C")
        second = self.clean_books([book_id]).json()["results"][0]
        self.assertEqual(second["executed_scripts"], [])
        self.assertEqual(second["changed_lines"], 0)
        self.assertEqual(self.chapters(book_id)[0]["content"], "正文一。C")

    def test_upload_applied_structured_script_is_skipped_by_next_clean(self) -> None:
        self.write_script(
            "titles.py",
            structured_script_source(
                [TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET],
                APPEND_TITLES_BODY,
            ),
        )
        self.save_enabled(["titles.py"])
        response = self.upload(
            "第一卷 甲\n第一章 开始\n正文一。\n第二章 继续\n正文二。\n"
        )
        self.assertEqual(response.status_code, 201, response.text)
        book_id = response.json()["book"]["id"]
        result = self.clean_books([book_id]).json()["results"][0]
        self.assertEqual(result["executed_scripts"], [])
        self.assertEqual(result["changed_lines"], 0)
        titles = [(row["kind"], row["title"]) for row in self.chapters(book_id)]
        self.assertEqual(
            titles,
            [
                ("volume", "第一卷 甲X"),
                ("chapter", "第一章 开始X"),
                ("chapter", "第二章 继续X"),
            ],
        )

    def test_settings_expose_targets_list(self) -> None:
        self.write_script(
            "combo.py",
            structured_script_source(
                [TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET], "        return lines\n"
            ),
        )
        response = self.get("/api/preprocess-settings")
        self.assertEqual(response.status_code, 200, response.text)
        scripts = response.json()["scripts"]
        self.assertEqual(scripts[0]["name"], "combo.py")
        self.assertEqual(
            scripts[0]["targets"],
            [TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET],
        )
        self.assertFalse(scripts[0]["legacy"])


if __name__ == "__main__":
    unittest.main()
