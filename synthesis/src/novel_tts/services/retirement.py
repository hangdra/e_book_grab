"""Retire only SQL-derived snapshots; retain historical audio and compact geometry."""
import json,re
from pathlib import Path
from uuid import UUID


def retire(lib,work_id,protected_ids,book_id=None,book_md5=None):
    UUID(str(work_id)); protected=set(protected_ids or [])
    if not isinstance(book_id,str) or not re.fullmatch(r"bk_[a-f0-9]{32}",book_id) or not lib.identity.is_md5(book_md5):
        raise ValueError("invalid explicit retirement identity")
    changes=[];blocked=[]
    # Lock order matches pool migration. No destructive audio operations.
    with lib._BOOK_REGISTRATION_LOCK:
        if not lib.try_acquire_generation_slot():raise RuntimeError("generation or maintenance active; retry retirement later")
        try:
            idx=dict(lib._load_index().get("books") or {})
            for key,entry in idx.items():
                if key in protected or key!=book_id:continue
                directory=lib.locate(key);meta=lib._read_book(key)
                if not directory or not meta:continue
                source=meta.get("source") or {}
                if (source.get("kind")!="canonical_sql" or source.get("storage")!="derived" or source.get("path") or meta.get("legacy_source") or
                    str(meta.get("canonical_ref"))!=str(work_id) or str(source.get("work_id"))!=str(work_id)):
                    blocked.append(dict(book_id=key,reason="not a proven SQL-derived snapshot"));continue
                if book_md5 and meta.get("md5")!=book_md5:
                    blocked.append(dict(book_id=key,reason="MD5 changed"));continue
                if meta.get("retired"):
                    changes.append(dict(book_id=key,already_retired=True,released_bytes=0));continue
                if directory.resolve()!= (lib._root()/key).resolve() or directory.is_symlink():
                    blocked.append(dict(book_id=key,reason="not an owned canonical worker directory"));continue
                if any(other!=key and lib.locate(other) is not None and lib.locate(other).resolve()==directory.resolve() for other in idx):
                    blocked.append(dict(book_id=key,reason="directory has another book alias"));continue
                lib._validate_canonical_snapshot_header(meta)
                if lib.identity.book_md5(meta.get("chapters") or {})!=meta.get("md5"):
                    blocked.append(dict(book_id=key,reason="snapshot geometry proof failed"));continue
                if (lib._active_job(key) or {}).get("status")=="running":
                    blocked.append(dict(book_id=key,reason="book has active task"));continue
                # No original text. Preserve only lengths and partition hashes for
                # existing voice geometries (legacy audio manifests still validate).
                voices=(lib._load_voices(key).get("voices") or {})
                sizes={lib._entry_chunk_sentences(e,meta) for e in voices.values()}
                sizes.add(lib._entry_chunk_sentences({},meta))
                pending_headers=[]
                for variant in voices:
                    pending_headers.extend(lib.pool_corpus.checkpoint_scope(lib._variant_dir(key,variant)/"partial"))
                chapters={}
                for ch,old in meta["chapters"].items():
                    lines=old.get("sentences") or [];ranges={}
                    for size in sizes:
                        if not 1<=size<=100:raise ValueError("invalid historic chunk size")
                        for first in range(0,len(lines),size):
                            part=lines[first:first+size];ranges[f"{first}:{len(part)}"]=lib._hash_sentences(part)
                    for variant in voices:
                        summary=lib._read_summary(key,variant,int(ch))
                        for _,candidate,first,count in lib._chunk_candidates(old,summary):
                            ranges[f"{first}:{count}"]=candidate["hash"]
                    chapters[ch]={k:old[k] for k in ("index","title","chars","hash","md5") if k in old}
                    chapters[ch].update(retired_lengths=[len(line) for line in lines],retired_ranges=ranges)
                # Whitelist all metadata; no original, source text or backup copy.
                compact={k:meta[k] for k in ("id","content_id","id_version","book_id_contract","name","work_id","canonical_ref",
                    "canonical_revision","canonical_content_sha256","source","file_md5","text_md5","file_size","md5","md5_version",
                    "md5_algo","total","chunk_sentences","created_at","origins","voice_id","voice_name","speed") if k in meta}
                compact.update(chapters=chapters,retired=True,retired_at=lib.now_iso(),updated_at=lib.now_iso(),
                    retained_pending_parts_at_retirement=sum(int(h.get("refs") or 0) for h in pending_headers),
                    retained_pending_chunks_at_retirement=len(pending_headers))
                old_size=(directory/"book.json").stat().st_size
                lib._atomic_write_json(directory/"book.json",compact)
                with lib._BOOK_LOCK:lib._BOOK_CACHE.pop(key,None)
                with lib._STATS_LOCK:
                    for ck in [ck for ck in lib._STATS_CACHE if ck[0]==key]:lib._STATS_CACHE.pop(ck,None)
                with lib._SENTENCE_INDEX_LOCK:
                    for ck in [ck for ck in lib._SENTENCE_INDEX_CACHE if ck[0]==key]:lib._SENTENCE_INDEX_CACHE.pop(ck,None)
                changes.append(dict(book_id=key,old_bytes=old_size,new_bytes=(directory/"book.json").stat().st_size,
                    released_bytes=old_size-(directory/"book.json").stat().st_size))
        finally:lib.release_generation_slot()
    return dict(retired=changes,blocked=blocked)
