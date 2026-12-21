"""Read legacy e_book chunk manifests. Preview by default, never change sources."""
import argparse
import io
import json
import re
import shutil
import subprocess
import wave
from collections import Counter
from pathlib import Path

from .database import Database
from .errors import ApiError
from .narration import Narration, check_wav, sentences


def extract(source, start, length):
    if source.suffix == ".wav":
        with wave.open(str(source), "rb") as audio:
            rate = audio.getframerate()
            begin = round(start * rate / 1000)
            end = round((start + length) * rate / 1000)
            if end > audio.getnframes() + rate / 1000:
                raise ValueError("时间超出音频")
            audio.setpos(begin)
            output = io.BytesIO()
            with wave.open(output, "wb") as clip:
                clip.setparams(audio.getparams())
                clip.writeframes(audio.readframes(end - begin))
            return output.getvalue()
    if not shutil.which("ffmpeg"):
        raise ValueError("压缩音频需要 ffmpeg")
    # ffmpeg's stdout WAV stream has an unknown size. Write a fresh PCM header.
    pcm = subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
        "-ss", str(start / 1000), "-i", str(source), "-t", str(length / 1000),
        "-ac", "1", "-ar", "24000", "-f", "s16le", "-",
    ], capture_output=True, check=True, timeout=45).stdout
    if abs(len(pcm) - length * 48) > 96:
        raise ValueError("音频时长不匹配")
    output = io.BytesIO()
    with wave.open(output, "wb") as clip:
        clip.setparams((1, 2, 24000, 0, "NONE", ""))
        clip.writeframes(pcm)
    return output.getvalue()


def import_corpus(directory, voice, speech=None):
    counts = Counter()
    seen = set()
    index = directory / "index.json"
    fallback = json.loads(index.read_text("utf-8-sig")).get("voice_id") if index.is_file() else None
    for manifest in sorted(directory.glob("c*-*.json")):
        if not re.fullmatch(r"c\d+-\d+\.json", manifest.name) or manifest.is_symlink():
            continue
        try:
            meta = json.loads(manifest.read_text("utf-8-sig"))
            if (meta.get("voice_id") or fallback) != voice:
                counts["音色不匹配或未知的块"] += 1
                continue
            sources = [manifest.with_suffix(ext) for ext in
                       (".wav", ".opus", ".ogg", ".mp3", ".m4a", ".flac")]
            source = next(p for p in sources if p.is_file() and not p.is_symlink())
            segments = meta["segments"]
            if not isinstance(segments, list):
                raise ValueError
        except (OSError, ValueError, KeyError, AttributeError, StopIteration):
            counts["索引或音频缺失的块"] += 1
            continue
        for seg in segments:
            try:
                text = seg["text"].strip()
                start, length = int(seg["start_ms"]), int(seg["duration_ms"])
                if start < 0 or not 0 < length <= 180000 or list(sentences(text)) != [(0, text)]:
                    raise ValueError
                if text in seen:
                    counts["重复句"] += 1
                    continue
                if speech:
                    key = speech.key(text)
                    if speech.path(key).exists():
                        counts["已有文件"] += 1
                        continue
                data = extract(source, start, length)
                check_wav(data)
                if speech:
                    speech.publish(key, data, "legacy")
                counts["已导入" if speech else "可提取"] += 1
                seen.add(text)
            except (OSError, EOFError, wave.Error, ValueError, TypeError, AttributeError,
                    KeyError, ApiError, subprocess.SubprocessError) as exc:
                counts["跳过句子 " + (str(exc) or type(exc).__name__)[:80]] += 1
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("corpus", type=Path, help="单个音色的语料目录")
    parser.add_argument("--voice", required=True)
    parser.add_argument("--write-to", type=Path, help="已备份的目标书库目录，省略则只预览")
    args = parser.parse_args()
    if not args.corpus.is_dir() or not args.voice.strip():
        parser.error("请指定有效的目录与音色")
    speech = None
    if args.write_to:
        db = args.write_to.resolve() / "library.sqlite3"
        if not db.is_file() or args.corpus.resolve() in db.parents:
            parser.error("请选择独立且已初始化的目标书库")
        speech = Narration(Database(db))
        speech.voice = args.voice
    print(json.dumps(import_corpus(args.corpus, args.voice, speech), ensure_ascii=False))


if __name__ == "__main__":
    main()
