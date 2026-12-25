# Remote readaloud split-contract upgrade

Status: implementation/test snapshot 2026-12-26. This is a consumer-side per-book geometry update, not a remote code installation and not a source-text overwrite.

```mermaid
flowchart TD
  A[User selects remote book/audio download] --> B[Compare pinned book ID / geometry MD5]
  B -- Same --> C[Use existing geometry; no edit or redownload]
  B -- New contract --> D[Fetch exact remote split-contract and pinned source SHA]
  D --> E{Current local canonical SQL raw bytes same?}
  E -- No --> F[Reject; preserve independent local edit]
  E -- Yes --> G{All chapter titles, source slices, MD5, ID, rule version valid?}
  G -- No --> F
  G -- Yes --> H[Store source offsets and contract in canonical SQL, same stable work]
  H --> I[Reader ID / sentence_lines / bookmarks updated; old media separate]
  I --> J[Recompute actual remote preview and chapter tasks]
  C --> J
  J --> K{Chapter MD5 verified before transfer?}
  K -- No --> F
  K -- Yes --> L[Download verified pinned corpus into current edition]
```

## Rules

- `GET /api/v1/reader/books/{book_id}/split-contract` is read-only; only pinned v2 canonical registrations with source SHA are exportable. The response carries exact chapter sentences and MD5, original UTF-8 source SHA-256, geometry book MD5/ID, the versioned rule contract and remote revision. It does not synthesize or inspect audio. Legacy/unproven contracts fail closed on mismatch, and lower splitter versions cannot overwrite a newer pinned geometry. Same version+same signature producing different geometry is an explicit error. Unknown MD5 algorithms are rejected.
- Consumer compares the actual authoritative local SQL-rendered UTF-8 bytes to the remote SHA, exact ordered chapter titles and all sentence slices. Only the original inter-sentence whitespace may be skipped; omitted/replaced non-whitespace characters, invalid/hard-overlimit sentences, changed book/chapters, mismatched MD5 or version-specific ID are rejected. Same-title or matching source MD5 alone does not permit media attachment. Partial chapter-only matching still requires exact chapter geometry, never source fingerprint plus ordinal fallback.
- `canonical_split_overrides` stores source offsets (not a duplicate prose body) with the agreed contract, source SHA, summary and remote revision. Stable local work ID remains. `canonical_identity` changes transactionally to remote geometry ID and MD5; all current authority listing/reader identity and edition use the same pinned sentence lines. SQL body/title edit invalidates the override in the same transaction through the identity FK, so stale time axes cannot be used as current. Repeated download of the same exact contract is a no-op. A local source edit cannot be reverted by a remote audio download.
- Reader keeps old physical corpus directory untouched, chooses a distinct new edition root keyed by stable local work and new content ID, and refuses playback of incompatible indexes. Existing chapter-level progress remains (same chapter order); existing exact bookmark source anchors map to the new sentence covering their original start. Unresolved bookmarks remain stored with a warning, and no guessed repeated-text match is used. Old media cleanup is separate, explicit and reference-verified. A current text edit afterward starts a fresh local rule identity; no old geometry silently applies.
- In both readaloud download entry points, migration precedes task generation. Tasks pin current whole book identity and actual chapter MD5; a source change or a mismatched media manifest stops rather than overwrites. Unsupported old transfer is fatal rather than repeated for every chapter. See corpus compressed transfer documentation for encoded BLOB handling.
- LAN text-sync export identifies the *effective* splitter signature, not the software default. Peers without that rule reject unsupported text sync rather than labeling it as the wrong current book. Exporting a remote-incompatible book to a local synthesis worker that cannot implement the pinned contract must not silently reinterpret its time axes.

## Implementation locations

| Layer | Stable file/function |
|---|---|
| Producer | `synthesis/src/novel_tts/api/reader.py:book_split_contract` |
| Exact source/geometry checking | `reader_app/split_contract.py:validate,offsets_for,restore` |
| SQL storage | `ebook_crawler/database.py:canonical_split_overrides`, `ebook_crawler/canonical.py:install_split_contract,_snapshot,summary,import_book` |
| Reader | `reader_app/shelf.py:adopt_remote_split,resolve_audio,_load_content,edition,_canonical_edit`; `reader_app/ds2V2.html:jumpToBookmark` |
| Download gate | `reader_app/server.py:_ensure_remote_split,download_all_from_service,start_readaloud_sync,start_voices_sync,_run_readaloud_sync,_run_voices_sync,_download_voice`; `_read_corpus_index` protects playback |

## Verification

`tests/test_remote_split_upgrade.py` exercises actual UTC/temp/high-port HTTP download entry against a pinned future rule version, chapter digest pressure, same-content no-op, stable work identity, source byte preservation, bookmark source mapping and progress, old audio preservation/isolation, rejected geometry and source edits. Media transfer itself is separately tested by the pool transfer fixture; this geometry test intercepts actual transfer to inspect the exact chapter MD5 parameter without generating/playing audio. Existing canonical/reader/BookSync regression tests are also used. No actual user book or current download is changed during tests.

Read-only 2026-12-26 audit: Mac existing 遮天 canonical identity already `ec1e7cec37acd57db7c20c753eb72134`, source file digest `d8fd76db9cbe4d7ea83985fbbbe4ed3d`, contract md5_version=4/splitter_version=5/max_segment_chars=160; this matches the current Windows authority. Same-contract operation should not resegment this book. User's canceled downloads remain canceled until explicitly restarted.
