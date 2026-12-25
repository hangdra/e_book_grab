"""Read-only audit for registered read-aloud chunks and the reuse-history archive.

No text or audio payload is printed, decoded, or modified. Savings are theoretical:
compressed bytes are allocated proportional to duration within each chunk; Opus
packet boundaries, container overhead, encoding and which copy is retained affect
actual physical savings. Legacy and reuse-key reports may overlap; do not add them.
Run explicitly using --data-dir (application data root or synthesis data root) or
--root (one or more .readaloud directories). No index/manifest repair is performed.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import re

CHUNK = re.compile(r"^\d+-\d+\.json$")
KEY = re.compile(r"^[a-f0-9]{64}$")
AUDIO_EXTS = (".ogg", ".opus", ".wav", ".m4a", ".mp3", ".flac")


def collect_roots(data_dir):
    data = Path(data_dir).resolve()
    synthesis = data / "synthesis" if (data / "synthesis").is_dir() else data
    base = synthesis / "readaloud"
    idx = base / "books.json"
    registered = set()
    if idx.is_file():
        rows = json.loads(idx.read_text("utf8")).get("books", {})
        for row in rows.values():
            if not row.get("dir"):
                continue
            path = Path(row["dir"])
            registered.add((path if path.is_absolute() else base / path).resolve())
    found = {p.resolve() for parent in (synthesis / "novels", synthesis.parent / "books")
             for p in parent.glob("*.readaloud") if p.is_dir()}
    return registered, found, base / "reuse-history"


def manifests(roots):
    return {p.resolve() for root in roots for pattern in ("voices/*/chapters/*-*.json", "chapters/*-*.json")
            for p in root.glob(pattern) if CHUNK.fullmatch(p.name) and p.is_file()}


def groups_report(groups):
    result = Counter(unique_keys=len(groups))
    for items in groups.values():
        if len(items) > 1:
            result["repeat_keys"] += 1
            result["duplicate_refs"] += len(items) - 1
            result["duplicate_seconds"] += sum(r[0] for r in items[1:])
            result["duplicate_bytes_est"] += sum(r[1] for r in items[1:])
            result["duplicate_opus_or_ogg_bytes_est"] += sum(r[1] for r in items[1:] if r[2] in (".opus", ".ogg"))
    return {key: result[key] for key in ("unique_keys", "repeat_keys", "duplicate_refs", "duplicate_seconds",
                                         "duplicate_bytes_est", "duplicate_opus_or_ogg_bytes_est")}


def audit(paths):
    totals = Counter()
    formats = Counter()
    legacy, reuse = defaultdict(list), defaultdict(list)
    for path in sorted(set(paths)):
        totals["manifests"] += 1
        try:
            meta = json.loads(path.read_text("utf8"))
            rate = int(meta.get("sample_rate") or 0)
            size = int(meta.get("bytes") or 0)
            seconds = float(meta.get("duration_ms") or 0) / 1000
            totals["source_sentence_refs"] += int(meta.get("count") or 0)
            totals["segment_refs"] += len(meta.get("segments") or [])
            ext = "." + str(meta.get("ext") or "").lstrip(".")
            audio = next((path.with_suffix(e) for e in dict.fromkeys((ext, *AUDIO_EXTS))
                          if e in AUDIO_EXTS and path.with_suffix(e).is_file()
                          and path.with_suffix(e).stat().st_size == size), None)
            if audio is None or size <= 0 or rate <= 0:
                totals["invalid_audio"] += 1
                continue
            totals["audio_bytes"] += size
            totals["duration_seconds"] += seconds
            totals["audio_chunks"] += 1
            formats[audio.suffix] += size
            valid = 0
            for part in meta.get("reusable_parts") or []:
                try:
                    key, reuse_key = str(part.get("key", "")), str(part.get("reuse_key", ""))
                    count, start = int(part["count"]), int(part["start"])
                    if not KEY.fullmatch(key) or count <= 0 or start < 0:
                        raise ValueError("invalid piece")
                except (TypeError, ValueError, KeyError, AttributeError):
                    totals["invalid_parts"] += 1
                    continue
                valid += 1
                duration = count / rate
                record = duration, size * duration / seconds if seconds > 0 else 0, audio.suffix
                totals["indexed_refs"] += 1
                totals["indexed_duration_seconds"] += duration
                legacy[(rate, key)].append(record)
                if KEY.fullmatch(reuse_key):
                    totals["reuse_key_refs"] += 1
                    reuse[(rate, reuse_key)].append(record)
            if valid:
                totals["indexable_chunks"] += 1
                totals["indexable_audio_bytes"] += size
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            totals["errors"] += 1
    keys = ("manifests", "audio_chunks", "invalid_audio", "audio_bytes", "duration_seconds",
            "source_sentence_refs", "segment_refs", "indexable_chunks", "indexable_audio_bytes",
            "indexed_refs", "indexed_duration_seconds", "reuse_key_refs", "invalid_parts", "errors")
    return {"stats": {k: totals[k] for k in keys}, "formats_bytes": dict(formats),
            "legacy": groups_report(legacy), "reuse": groups_report(reuse)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, help="application data or synthesis data root")
    parser.add_argument("--root", type=Path, action="append", default=[], help="explicit .readaloud directory")
    parser.add_argument("--json", action="store_true", help="machine-readable counts only")
    args = parser.parse_args(argv)
    if args.data_dir is None and not args.root:
        parser.error("explicit --data-dir or --root is required for a read-only audit")
    registered, found, archive = collect_roots(args.data_dir) if args.data_dir else (set(), set(), None)
    roots = registered | found | {p.resolve() for p in args.root}
    archived = {p.resolve() for p in archive.rglob("*.json") if CHUNK.fullmatch(p.name)} if archive and archive.is_dir() else set()
    active = manifests(roots)
    result = {"roots": {"registered": len(registered), "discovered": len(found),
                        "total": len(roots), "missing": sum(not p.is_dir() for p in roots)},
              "active": audit(active), "archive": audit(archived)}
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("Read-only audit:", result["roots"])
        for name in ("active", "archive"):
            s = result[name]["stats"]
            print(f"{name}: {s['audio_chunks']}/{s['manifests']} valid chunks, "
                  f"{s['audio_bytes']/2**20:.2f} MiB, {s['duration_seconds']/3600:.2f} hours, "
                  f"{s['indexable_chunks']} indexable chunks, {s['indexed_refs']} indexed part refs")
            for key in ("legacy", "reuse"):
                g = result[name][key]
                print(f"  {key}: {g['unique_keys']} unique keys, {g['duplicate_refs']} duplicate refs, "
                      f"{g['duplicate_seconds']:.2f} sec, {g['duplicate_bytes_est']/2**20:.2f} MiB estimated savings")
        print("Theoretical estimate only; legacy/reuse estimates overlap and must not be summed.")


if __name__ == "__main__":
    main()
