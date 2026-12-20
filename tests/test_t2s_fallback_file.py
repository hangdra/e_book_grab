#!/usr/bin/env python3
"""用系统内置的本地简繁兜底逻辑，把单个文件转成简体。

用法::

    python tests/test_t2s_fallback_file.py <输入文件路径>

例如 ``tmp/fan_chapter.txt`` 会生成同目录下的 ``tmp/fan_chapter_s.txt``。

转换直接调用 ``ebook_crawler.translator.LocalTranslator``（也就是联网翻译接口
都失败时使用的本地 OpenCC tw2sp 兜底），不访问网络，不改动现有转换逻辑。
输入文件的编码识别沿用系统读取上传 TXT 的规则；输出为带 BOM 的 UTF-8，
与系统生成的简体版 TXT 一致。
"""

from __future__ import annotations

import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from ebook_crawler.service import _decode_chapter_upload
from ebook_crawler.translator import LocalTranslator


USAGE = "用法: python tests/test_t2s_fallback_file.py <输入文件路径>"


def simplified_output_path(source: str | Path) -> Path:
    """输入文件对应的输出路径：文件名加 ``_s``，扩展名保持不变。"""
    path = Path(source)
    return path.with_name(f"{path.stem}_s{path.suffix}")


def convert_file_to_simplified(source: str | Path) -> Path:
    """把 source 文件用本地兜底逻辑转成简体，写到同目录的 ``<原名>_s<扩展名>``。"""
    path = Path(source).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"找不到输入文件：{path}")

    text = _decode_chapter_upload(path.read_bytes())
    converted = LocalTranslator().convert(text)

    target = simplified_output_path(path)
    if target.resolve() == path.resolve():
        raise ValueError(f"输出文件和输入文件相同，拒绝覆盖：{target}")
    with target.open("w", encoding="utf-8-sig", newline="") as handle:
        handle.write(converted)
    return target


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print(USAGE, file=sys.stderr)
        return 2
    source = Path(args[0]).expanduser()
    try:
        target = convert_file_to_simplified(source)
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"转换失败：{exc}", file=sys.stderr)
        return 1
    print(f"输入: {source.resolve()}")
    print(f"输出: {target.resolve()}")
    return 0


class T2SFallbackFileTests(unittest.TestCase):
    """通过命令行和函数两种方式验证文件级的本地兜底转换。"""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.directory = Path(self._temp.name)

    def test_cli_converts_file_to_simplified_with_s_suffix(self) -> None:
        source = self.directory / "book.txt"
        original = "第一章 初見\r\n\r\n乾隆年間，瞭解。滑鼠\r\n"
        source.write_bytes(original.encode("utf-8"))

        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), str(source)],
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        target = self.directory / "book_s.txt"
        self.assertTrue(target.is_file())
        self.assertEqual(
            target.read_bytes().decode("utf-8-sig"),
            "第一章 初见\r\n\r\n乾隆年间，了解。鼠标\r\n",
        )
        self.assertEqual(source.read_bytes(), original.encode("utf-8"))

    def test_output_name_keeps_extension(self) -> None:
        self.assertEqual(
            simplified_output_path(self.directory / "book.txt"),
            self.directory / "book_s.txt",
        )
        self.assertEqual(
            simplified_output_path(self.directory / "book.tar.gz"),
            self.directory / "book.tar_s.gz",
        )
        self.assertEqual(
            simplified_output_path(self.directory / "BOOK.TXT"),
            self.directory / "BOOK_s.TXT",
        )
        self.assertEqual(
            simplified_output_path(self.directory / "README"),
            self.directory / "README_s",
        )

    def test_uses_local_fallback_phrase_aware_conversion(self) -> None:
        source = self.directory / "phrases.txt"
        source.write_text(
            "乾隆 乾坤 乾杯 瞭解 著名 看著 滑鼠 網際網路\n", encoding="utf-8"
        )

        target = convert_file_to_simplified(source)

        self.assertEqual(target.name, "phrases_s.txt")
        self.assertEqual(
            target.read_text(encoding="utf-8-sig"),
            "乾隆 乾坤 干杯 了解 著名 看着 鼠标 互联网\n",
        )

    def test_reads_big5_input_like_upload_and_writes_utf8_sig(self) -> None:
        source = self.directory / "big5.txt"
        text = (
            "繁體中文測試。這是已經完全繁體的正文，窗外下著雨，"
            "他翻開書頁，故事從這裡開始。\n"
        ) * 3
        source.write_bytes(text.encode("big5"))

        target = convert_file_to_simplified(source)

        raw = target.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        self.assertIn("繁体中文测试。这是已经完全繁体的正文", raw.decode("utf-8-sig"))

    def test_missing_input_or_wrong_argument_count_returns_error(self) -> None:
        missing = self.directory / "missing.txt"
        with redirect_stderr(io.StringIO()) as error:
            self.assertEqual(main([str(missing)]), 1)
        self.assertIn("找不到输入文件", error.getvalue())
        self.assertFalse((self.directory / "missing_s.txt").exists())
        with redirect_stderr(io.StringIO()) as error:
            self.assertEqual(main([]), 2)
        self.assertIn("用法", error.getvalue())


if __name__ == "__main__":
    raise SystemExit(main())
