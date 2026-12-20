from __future__ import annotations

import base64
import sqlite3
import unittest
from pathlib import Path

from ebook_crawler.database import Database
from tests.test_service import ApiTestBase


def _append_script_source(target: str, marker: str) -> str:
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


NOOP_SCRIPT = (
    "from ebook_crawler.preprocess import PreprocessScript\n\n\n"
    "class Noop(PreprocessScript):\n"
    "    def get_docs(self):\n"
    "        return '什么也不改'\n"
    "    def get_target(self):\n"
    "        return 'title'\n"
    "    def get_changed_line_count(self):\n"
    "        return 0\n"
    "    def do_clean(self, lines):\n"
    "        return lines\n"
)


class ChapterUpdateTimestampTests(unittest.TestCase):
    """数据库层：正文 / 章节名 / 卷名分别记录最后修改时间，且没改不算更新。"""

    def setUp(self) -> None:
        import tempfile

        self._tempdir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tempdir.name) / "library.sqlite3")
        self.book_id = "a" * 32
        self.db.create_book(
            book_id=self.book_id,
            source_url="https://example.test/book",
            directory_url="https://example.test/book/index",
            title="更新时间测试",
            author="",
            status="crawling",
            chapters=[
                {"index": 1, "title": "第一卷 甲", "url": "u1", "kind": "volume"},
                {
                    "index": 2,
                    "title": "第一章 开始",
                    "url": "u2",
                    "kind": "chapter",
                    "content": "正文一。",
                },
                {
                    "index": 3,
                    "title": "第二章 继续",
                    "url": "u3",
                    "kind": "chapter",
                    "content": "正文二。",
                },
            ],
        )

    def tearDown(self) -> None:
        self._tempdir.cleanup()

    def rows(self) -> list[dict]:
        return self.db.get_all_chapters(self.book_id, include_content=True)

    def test_schema_has_three_update_times_and_script_run_relations(self) -> None:
        connection = sqlite3.connect(self.db.path)
        try:
            chapter_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(chapters)")
            }
            volume_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(volumes)")
            }
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        finally:
            connection.close()
        self.assertIn("title_updated_at", chapter_columns)
        self.assertIn("content_updated_at", chapter_columns)
        self.assertIn("title_updated_at", volume_columns)
        self.assertIn("chapter_content_script_runs", tables)
        self.assertIn("book_title_script_runs", tables)
        for row in self.rows():
            self.assertTrue(row["title_updated_at"])
            if row["kind"] == "chapter":
                self.assertTrue(row["content_updated_at"])

    def test_save_chapter_with_same_text_does_not_update_time(self) -> None:
        before = self.db.get_chapter(self.book_id, 2, include_content=True)
        self.db.save_chapter(
            self.book_id, 2, title="第一章 开始", content="正文一。", word_count=4
        )
        after = self.db.get_chapter(self.book_id, 2, include_content=True)
        self.assertEqual(before["title_updated_at"], after["title_updated_at"])
        self.assertEqual(before["content_updated_at"], after["content_updated_at"])

    def test_content_and_title_are_recorded_separately(self) -> None:
        before = self.db.get_chapter(self.book_id, 2, include_content=True)
        self.db.save_chapter(
            self.book_id, 2, title="第一章 开始", content="新的正文。", word_count=5
        )
        changed_content = self.db.get_chapter(
            self.book_id, 2, include_content=True
        )
        self.assertEqual(
            before["title_updated_at"], changed_content["title_updated_at"]
        )
        self.assertGreater(
            changed_content["content_updated_at"], before["content_updated_at"]
        )

        self.db.update_chapter_title(self.book_id, 2, "第一章 改过名字")
        changed_title = self.db.get_chapter(self.book_id, 2, include_content=True)
        self.assertGreater(
            changed_title["title_updated_at"], changed_content["title_updated_at"]
        )
        self.assertEqual(
            changed_title["content_updated_at"],
            changed_content["content_updated_at"],
        )

    def test_volume_title_update_is_recorded_on_volumes(self) -> None:
        before = self.db.get_chapter(self.book_id, 1)
        self.db.update_chapter_title(self.book_id, 1, "第一卷 甲")
        unchanged = self.db.get_chapter(self.book_id, 1)
        self.assertEqual(before["title_updated_at"], unchanged["title_updated_at"])

        self.db.update_chapter_title(self.book_id, 1, "第一卷 乙")
        changed = self.db.get_chapter(self.book_id, 1)
        self.assertGreater(changed["title_updated_at"], before["title_updated_at"])

    def test_content_script_runs_are_kept_after_replace_chapters(self) -> None:
        row = self.db.get_chapter(self.book_id, 2, include_content=True)
        self.db.save_content_script_runs(
            [(int(row["id"]), "c.py", "2026-01-01T00:00:00.000001+00:00")]
        )
        rows = self.rows()
        self.db.replace_chapters(self.book_id, rows)
        after = self.db.get_all_chapters(self.book_id, include_content=True)
        self.assertEqual(
            [item["id"] for item in rows], [item["id"] for item in after]
        )
        self.assertEqual(
            self.db.get_content_script_runs(self.book_id)[int(row["id"])],
            {"c.py": "2026-01-01T00:00:00.000001+00:00"},
        )


class PreprocessIncrementalTests(ApiTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.service.auto_translate_on_complete = False
        self.scripts_dir = Path(self.tempdir.name) / "deal_e_book"
        self.scripts_dir.mkdir()
        self.service.preprocess_dir = self.scripts_dir

    def write_script(self, name: str, source: str) -> None:
        (self.scripts_dir / name).write_text(source, encoding="utf-8")

    def write_append_scripts(self) -> None:
        self.write_script("a_t.py", _append_script_source("title", "T"))
        self.write_script("a_c.py", _append_script_source("content", "C"))

    def upload(self, text: str):
        return self.post(
            "/api/library/upload",
            {
                "filename": "增量清洗测试.txt",
                "file_base64": base64.b64encode(text.encode("utf-8")).decode(
                    "ascii"
                ),
            },
        )

    def save_enabled(self, order: list[str]):
        return self.post(
            "/api/preprocess-settings",
            {
                "scripts": [
                    {"name": name, "enabled": True} for name in order
                ]
            },
        )

    def clean_books(self, book_ids: list[str]):
        return self.post("/api/preprocess/clean", {"book_ids": book_ids})

    def chapters(self, book_id: str) -> list[dict]:
        return self.service.db.get_all_chapters(book_id, include_content=True)

    def test_second_clean_skips_both_title_and_content_scripts(self) -> None:
        self.write_append_scripts()
        response = self.upload(
            "第一章 开始\n第一段。\n\n第二段。\n第二章 继续\n第三段。\n"
        )
        self.assertEqual(response.status_code, 201, response.text)
        book_id = response.json()["book"]["id"]
        self.assertEqual(self.save_enabled(["a_t.py", "a_c.py"]).status_code, 200)

        first = self.clean_books([book_id]).json()
        self.assertEqual(first["errors"], [])
        self.assertGreater(first["results"][0]["changed_lines"], 0)
        rows = self.chapters(book_id)
        self.assertEqual(rows[0]["title"], "第一章 开始T")
        self.assertEqual(rows[0]["content"], "第一段。C\n\n第二段。C")
        timestamps = [
            (row["title_updated_at"], row["content_updated_at"]) for row in rows
        ]

        second = self.clean_books([book_id]).json()
        self.assertEqual(second["errors"], [])
        result = second["results"][0]
        self.assertEqual(result["changed_lines"], 0)
        self.assertEqual(result["executed_scripts"], [])
        self.assertCountEqual(result["skipped_scripts"], ["a_t.py", "a_c.py"])
        self.assertEqual(result["skipped_title_scripts"], ["a_t.py"])
        self.assertEqual(result["skipped_content_script_runs"], 2)
        after = self.chapters(book_id)
        self.assertEqual(
            [row["title"] for row in after],
            ["第一章 开始T", "第二章 继续T"],
        )
        self.assertEqual(after[0]["content"], "第一段。C\n\n第二段。C")
        self.assertEqual(
            [(row["title_updated_at"], row["content_updated_at"]) for row in after],
            timestamps,
        )

    def test_changed_content_only_reruns_that_chapters_content_script(self) -> None:
        self.write_append_scripts()
        uploaded = self.upload("第一章 开始\n第一段。\n第二章 继续\n第二段。\n")
        book_id = uploaded.json()["book"]["id"]
        self.save_enabled(["a_t.py", "a_c.py"])
        self.clean_books([book_id])

        current = self.chapters(book_id)
        self.service.db.save_chapter(
            book_id,
            int(current[0]["idx"]),
            title=str(current[0]["title"]),
            content="手动改过的第一段。",
            word_count=8,
        )
        result = self.clean_books([book_id]).json()["results"][0]
        self.assertEqual(result["executed_scripts"], ["a_c.py"])
        self.assertEqual(result["skipped_title_scripts"], ["a_t.py"])
        self.assertEqual(result["skipped_content_script_runs"], 1)
        after = self.chapters(book_id)
        self.assertEqual(after[0]["content"], "手动改过的第一段。C")
        self.assertEqual(after[1]["content"], "第二段。C")
        self.assertEqual(after[0]["title"], "第一章 开始T")
        self.assertEqual(after[1]["title"], "第二章 继续T")

    def test_changed_chapter_title_reruns_title_scripts_only(self) -> None:
        self.write_append_scripts()
        uploaded = self.upload("第一章 开始\n第一段。\n第二章 继续\n第二段。\n")
        book_id = uploaded.json()["book"]["id"]
        self.save_enabled(["a_t.py", "a_c.py"])
        self.clean_books([book_id])
        contents_before = [row["content"] for row in self.chapters(book_id)]

        self.service.db.update_chapter_title(book_id, 1, "第一章 改名")
        result = self.clean_books([book_id]).json()["results"][0]
        self.assertEqual(result["executed_scripts"], ["a_t.py"])
        self.assertEqual(result["skipped_content_script_runs"], 2)
        after = self.chapters(book_id)
        self.assertEqual(after[0]["title"], "第一章 改名T")
        self.assertEqual([row["content"] for row in after], contents_before)

    def test_changed_volume_title_reruns_title_scripts(self) -> None:
        self.write_append_scripts()
        uploaded = self.upload(
            "第一卷 甲\n第一章 开始\n正文一。\n第二卷 乙\n第二章 继续\n正文二。\n"
        )
        book_id = uploaded.json()["book"]["id"]
        self.save_enabled(["a_t.py"])
        self.clean_books([book_id])
        rows = self.chapters(book_id)
        self.assertEqual(rows[0]["title"], "第一卷 甲T")

        self.service.db.update_chapter_title(book_id, int(rows[0]["idx"]), "第一卷 丙")
        result = self.clean_books([book_id]).json()["results"][0]
        self.assertIn("a_t.py", result["executed_scripts"])
        self.assertNotIn("a_t.py", result["skipped_title_scripts"])
        self.assertEqual(self.chapters(book_id)[0]["title"], "第一卷 丙T")

    def test_noop_script_does_not_touch_update_times(self) -> None:
        self.write_script("noop.py", NOOP_SCRIPT)
        uploaded = self.upload("第一章 开始\n正文。\n")
        book_id = uploaded.json()["book"]["id"]
        before = self.chapters(book_id)
        self.save_enabled(["noop.py"])

        result = self.clean_books([book_id]).json()["results"][0]
        self.assertEqual(result["changed_lines"], 0)
        self.assertEqual(result["executed_scripts"], ["noop.py"])
        after = self.chapters(book_id)
        self.assertEqual(
            [row["title_updated_at"] for row in after],
            [row["title_updated_at"] for row in before],
        )
        self.assertEqual(
            [row["content_updated_at"] for row in after],
            [row["content_updated_at"] for row in before],
        )
        # 执行过（虽然没改动）以后，第二次就按执行时间跳过。
        again = self.clean_books([book_id]).json()["results"][0]
        self.assertEqual(again["executed_scripts"], [])
        self.assertEqual(again["skipped_title_scripts"], ["noop.py"])

    def test_upload_with_scripts_already_applied_is_skipped_by_next_clean(self) -> None:
        self.write_append_scripts()
        self.save_enabled(["a_t.py", "a_c.py"])
        uploaded = self.upload("第一章 开始\n正文。\n")
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        book_id = uploaded.json()["book"]["id"]
        self.assertEqual(self.chapters(book_id)[0]["title"], "第一章 开始T")
        self.assertEqual(self.chapters(book_id)[0]["content"], "正文。C")

        result = self.clean_books([book_id]).json()["results"][0]
        self.assertEqual(result["changed_lines"], 0)
        self.assertEqual(result["executed_scripts"], [])
        after = self.chapters(book_id)
        self.assertEqual(after[0]["title"], "第一章 开始T")
        self.assertEqual(after[0]["content"], "正文。C")

    def test_multiple_scripts_are_not_rerun_by_each_other_after_one_pass(self) -> None:
        self.write_script("a_t.py", _append_script_source("title", "T1"))
        self.write_script("b_t.py", _append_script_source("title", "T2"))
        self.write_script("a_c.py", _append_script_source("content", "C1"))
        self.write_script("b_c.py", _append_script_source("content", "C2"))
        uploaded = self.upload("第一章 开始\n正文。\n")
        book_id = uploaded.json()["book"]["id"]
        self.save_enabled(["a_t.py", "b_t.py", "a_c.py", "b_c.py"])

        first = self.clean_books([book_id]).json()["results"][0]
        self.assertEqual(
            first["executed_scripts"],
            ["a_t.py", "b_t.py", "a_c.py", "b_c.py"],
        )
        rows = self.chapters(book_id)
        self.assertEqual(rows[0]["title"], "第一章 开始T1T2")
        self.assertEqual(rows[0]["content"], "正文。C1C2")

        second = self.clean_books([book_id]).json()["results"][0]
        self.assertEqual(second["executed_scripts"], [])
        self.assertEqual(second["changed_lines"], 0)
        after = self.chapters(book_id)
        # 同一次清洗里后面的脚本改了内容，不能让前面的脚本下一次又重跑。
        self.assertEqual(after[0]["title"], "第一章 开始T1T2")
        self.assertEqual(after[0]["content"], "正文。C1C2")


class ChapterStructureClearingTests(ApiTestBase):
    """新增 / 删除章节后，受影响章节及其后的清洗记录要清空、重新执行。"""

    def setUp(self) -> None:
        super().setUp()
        self.service.auto_translate_on_complete = False
        self.scripts_dir = Path(self.tempdir.name) / "deal_e_book"
        self.scripts_dir.mkdir()
        self.service.preprocess_dir = self.scripts_dir

    def write_script(self, name: str, source: str) -> None:
        (self.scripts_dir / name).write_text(source, encoding="utf-8")

    def upload(self, text: str):
        return self.post(
            "/api/library/upload",
            {
                "filename": "章节结构调整测试.txt",
                "file_base64": base64.b64encode(text.encode("utf-8")).decode("ascii"),
            },
        )

    def save_enabled(self, order: list[str]):
        return self.post(
            "/api/preprocess-settings",
            {"scripts": [{"name": name, "enabled": True} for name in order]},
        )

    def clean_books(self, book_ids: list[str]):
        return self.post("/api/preprocess/clean", {"book_ids": book_ids})

    def chapters(self, book_id: str) -> list[dict]:
        return self.service.db.get_all_chapters(book_id, include_content=True)

    def _clean(self, book_id: str) -> dict:
        data = self.clean_books([book_id]).json()
        self.assertEqual(data["errors"], [])
        return data["results"][0]

    def test_deleting_chapter_clears_script_runs_from_that_position(self) -> None:
        self.write_script("a_t.py", _append_script_source("title", "T"))
        self.write_script("a_c.py", _append_script_source("content", "C"))
        uploaded = self.upload(
            "第一章 甲\n正文一。\n第二章 乙\n正文二。\n第三章 丙\n正文三。\n"
        )
        book_id = uploaded.json()["book"]["id"]
        self.save_enabled(["a_t.py", "a_c.py"])
        self._clean(book_id)
        rows = self.chapters(book_id)
        first_id = int(rows[0]["id"])
        self.assertEqual(
            [row["title"] for row in rows],
            ["第一章 甲T", "第二章 乙T", "第三章 丙T"],
        )
        self.assertEqual(
            set(self.service.db.get_content_script_runs(book_id)),
            {int(row["id"]) for row in rows},
        )
        self.assertIn("a_t.py", self.service.db.get_title_script_runs(book_id))
        # 设置接口带回最近使用时间 / 使用次数，左侧列表按它排序。
        settings = self.get("/api/preprocess-settings").json()
        by_name = {item["name"]: item for item in settings["scripts"]}
        self.assertGreater(by_name["a_t.py"]["usage_count"], 0)
        self.assertTrue(by_name["a_t.py"]["last_used_at"])
        self.assertTrue(by_name["a_c.py"]["last_used_at"])
        self.assertEqual(set(settings["usage_order"]), {"a_t.py", "a_c.py"})

        deleted = self.delete(f"/api/books/{book_id}/chapters/2")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        rows = self.chapters(book_id)
        self.assertEqual(
            [row["title"] for row in rows], ["第一章 甲T", "第三章 丙T"]
        )
        # 第 1 章之前的记录保留；被删章节原位置之后的正文记录清空；标题记录全清。
        self.assertEqual(
            list(self.service.db.get_content_script_runs(book_id)), [first_id]
        )
        self.assertEqual(self.service.db.get_title_script_runs(book_id), {})

        second = self._clean(book_id)
        self.assertEqual(second["executed_scripts"], ["a_t.py", "a_c.py"])
        rows = self.chapters(book_id)
        self.assertEqual(
            [row["title"] for row in rows],
            ["第一章 甲TT", "第三章 丙TT"],
        )
        # 第 1 章正文没重跑；后面的章节重新跑了（再追加了一个 C）。
        self.assertEqual(rows[0]["content"], "正文一。C")
        self.assertEqual(rows[1]["content"], "正文三。CC")

    def test_inserting_chapter_clears_script_runs_from_inserted_position(self) -> None:
        self.write_script("a_t.py", _append_script_source("title", "T"))
        self.write_script("a_c.py", _append_script_source("content", "C"))
        uploaded = self.upload(
            "第一章 甲\n正文一。\n第二章 乙\n正文二。\n第三章 丙\n正文三。\n"
        )
        book_id = uploaded.json()["book"]["id"]
        self.save_enabled(["a_t.py", "a_c.py"])
        self._clean(book_id)
        first_id = int(self.chapters(book_id)[0]["id"])

        response = self.post(
            f"/api/books/{book_id}/chapters/1/insert",
            {"position": "after", "text": "第二章 插入\n新正文。\n"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        rows = self.chapters(book_id)
        self.assertEqual(
            [row["title"] for row in rows],
            ["第一章 甲T", "第二章 插入", "第二章 乙T", "第三章 丙T"],
        )
        # 插入位置及之后的正文记录清空，插入位置之前的保留；标题记录全清。
        self.assertEqual(
            list(self.service.db.get_content_script_runs(book_id)), [first_id]
        )
        self.assertEqual(self.service.db.get_title_script_runs(book_id), {})

        second = self._clean(book_id)
        self.assertEqual(second["executed_scripts"], ["a_t.py", "a_c.py"])
        rows = self.chapters(book_id)
        self.assertEqual(
            [row["title"] for row in rows],
            ["第一章 甲TT", "第二章 插入T", "第二章 乙TT", "第三章 丙TT"],
        )
        self.assertEqual(rows[0]["content"], "正文一。C")
        self.assertEqual(rows[1]["content"], "新正文。C")
        self.assertEqual(rows[2]["content"], "正文二。CC")
        self.assertEqual(rows[3]["content"], "正文三。CC")

    def test_failed_chapter_can_be_deleted_too(self) -> None:
        uploaded = self.upload("第一章 甲\n正文一。\n第二章 乙\n正文二。\n")
        book_id = uploaded.json()["book"]["id"]
        # 清空第 2 章正文，模拟一个「失败章节」。
        self.service.db.clear_chapter(book_id, 2)
        deleted = self.delete(f"/api/books/{book_id}/chapters/2")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        rows = self.chapters(book_id)
        self.assertEqual([row["title"] for row in rows], ["第一章 甲"])
        self.assertEqual(rows[0]["idx"], 1)


if __name__ == "__main__":
    unittest.main()
