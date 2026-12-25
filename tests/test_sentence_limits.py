import json
from pathlib import Path
import runpy
import random
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
MODULE = "synthesis/src/novel_tts/frontend/segment.py"
split = runpy.run_path(str(ROOT / MODULE))["split_text_to_segments"]
SAMPLES = [
    "他说：“" + "别走。回来！" * 50,
    '“再见！"她回头。"好。”他答道。',
    "（漏了括号。" + "风吹过山岗，" * 70 + "天亮了。",
    "“" + "你听，风又来了。我们继续走吧！" * 60 + "”",
    "山河𠀀" * 300,
    "风停了。她问：“到了吗？！”他点头，推开门。",
    "  Dr. Li 在 12:30 打开 README.md，读到 1,234.56。\r\n下一行！ ",
]


class SentenceLimits(unittest.TestCase):
    def test_boundaries(self):
        def texts(s, limit=160):
            return [p["text"] for p in split(s, max_segment_chars=limit)]

        self.assertEqual(texts(SAMPLES[1]), ['“再见！"', '她回头。', '"好。”', '他答道。'])
        self.assertEqual(texts(SAMPLES[5]), ["风停了。", "她问：“到了吗？！”", "他点头，推开门。"])
        self.assertEqual(len(texts(SAMPLES[6])), 2)
        self.assertTrue(split(SAMPLES[0])[0]["unbalanced"])
        self.assertEqual(texts("“走。回来！别走。”"), ["“走。回来！别走。”"])
        for mark in "，,、：:":
            self.assertEqual(texts("甲乙" + mark + "丙丁戊己", 5)[0], "甲乙" + mark)

    def test_soft_pause_keeps_cluster_together(self):
        def pieces(text, cap=160):
            return [p["text"] for p in split(text, max_segment_chars=cap)]
        # Under the outer parentheses the inner quoted pause is a soft break.
        prefix = "（“" + "甲" * 155 + "？！”"
        suffix = "乙" * 40 + "）"
        self.assertEqual(len(prefix), 160)
        self.assertEqual(pieces(prefix + suffix), [prefix, suffix])
        self.assertEqual("".join(pieces(prefix + suffix)), prefix + suffix)
        # A cluster crossing the cap is avoided when an earlier comma fits.
        lead = "（" + "甲" * 119 + "，"
        tail = "乙" * 36 + "“好？！”" + "丙" * 20 + "）"
        self.assertEqual(pieces(lead + tail), [lead, tail])
        # No reason to split below the cap; equally strong pauses prefer the latest.
        self.assertEqual(pieces("天亮了，风也停了。"), ["天亮了，风也停了。"])
        s = "甲" * 60 + "，" + "乙" * 88 + "，" + "丙" * 20
        self.assertEqual(list(map(len, pieces(s))), [150, 20])

    def test_limits(self):
        for limit in (1, 8, 32, 160):
            for s in SAMPLES:
                parts = split(s, max_segment_chars=limit)
                self.assertEqual("".join(p["text"] for p in parts), s)
                for i, p in enumerate(parts):
                    self.assertEqual(p["index"], i)
                    self.assertTrue(0 < len(p["text"]) <= limit)

    @unittest.skipUnless(shutil.which("node"), "Node required")
    def test_javascript(self):
        cases = [(s, n) for n in (1, 8, 32, 160) for s in SAMPLES]
        cases += [("（“" + "甲" * 155 + "？！”" + "乙" * 40 + "）", 160)]
        from synthesis.src.novel_tts.services.book_import import chapter_sentence_lines
        from synthesis.src.novel_tts.services.tts_cache import sentence_md5
        rng = random.Random(20261224)
        alphabet = list("甲乙丙丁的了着。！？；;.,:、：“”‘’「」『』（）[]{}《》＂＇\n\r \tREADME12.3") + ["𠀀", "\u0085", "\u001f", "\ufeff"]
        cases += [("".join(rng.choices(alphabet, k=rng.randint(0, 400))), rng.choice((1, 2, 8, 32, 160))) for _ in range(100)]
        expected = [split(s, max_segment_chars=n) for s, n in cases]
        expected_lines = [chapter_sentence_lines({"text": s}) for s, _ in cases]
        script = """
        const api = require(process.argv[1]);
        const cases = JSON.parse(require('fs').readFileSync(0, 'utf8'));
        console.log(JSON.stringify({segments: cases.map(([s, maxSegmentChars]) =>
          api.splitTextToSegments(s, {maxSegmentChars})),
          lines: cases.map(([s]) => api.chapterSentenceLines(s)),
          cache: cases.map(([s]) => api.sentenceCacheMd5(s)), version: api.SPLITTER_VERSION}));
        """
        for app in ("reader_app", "synthesis"):
            path = ROOT / app / "web/sentence-splitter.js"
            output = subprocess.check_output(
                ["node", "-e", script, str(path)], input=json.dumps(cases).encode()
            )
            data = json.loads(output)
            self.assertEqual(data["segments"], expected)
            self.assertEqual(data["lines"], expected_lines)
            self.assertEqual(data["version"], 5)
            self.assertEqual(data["cache"], [sentence_md5(s) for s, _ in cases])
        for (text, limit), parts in zip(cases, expected):
            self.assertEqual("".join(p["text"] for p in parts), text)
            self.assertTrue(all(0 < len(p["text"]) <= limit for p in parts))

    def test_shared_reader_backend(self):
        from reader_app import bookid
        from synthesis.src.novel_tts.frontend import segment
        from synthesis.src.novel_tts.services import book_import
        import hashlib
        self.assertEqual(bookid.SPLITTER_VERSION, segment.SPLITTER_VERSION)
        for sample in SAMPLES:
            self.assertEqual(bookid.split_sentences(sample), segment.split_sentences(sample))
            self.assertEqual(bookid.chapter_sentences({"text": sample}),
                             book_import.chapter_sentences({"text": sample}))
        text = "第一章 对话\n　　" + SAMPLES[1] + "\n第二章 结束\n　　" + SAMPLES[3]
        reader = bookid.parse_book_identity(text)["summary"]
        tts = book_import.chapters_for_register(book_import.parse_book(text))
        expected = hashlib.md5("\n\n".join("\n".join(s.strip() for s in c["sentences"])
                                             for c in tts).encode()).hexdigest()
        self.assertEqual(reader["book_md5"], expected)
        self.assertEqual(reader["sentences"], sum(len(c["sentences"]) for c in tts))

    def test_markup_depth_metadata(self):
        from synthesis.src.novel_tts.frontend import markup, segment
        info = segment._scan_structure(list("“甲。”"))
        self.assertEqual(info["depthAfter"], info["depthBefore"][1:])
        result = markup.parse_inline_markup("“[sad]别走。”他说。")
        self.assertEqual(result.plain_text, "“别走。”他说。")

    def test_reader_cache_version(self):
        from reader_app import bookid
        from reader_app.server import Library
        old = {"book_md5": "a"*32, "md5_version": bookid.MD5_VERSION}
        self.assertEqual(Library._cached_identity({"content": old}), {})
        fresh = dict(old, splitter_version=bookid.SPLITTER_VERSION)
        self.assertEqual(Library._cached_identity({"content": fresh})["book_md5"], "a"*32)
