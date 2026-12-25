# Corpus database inventory and explicit scoped cleanup

Status (2026-12-26): implemented and tested on TEMP fixtures, not deployed or applied to real books by the implementation agent. No automatic cleanup.

```mermaid
flowchart TD
 A[Corpus data / Batch historical row] --> B[Local authority paged inventory]
 B --> C[Current SQL books + worker registrations + SQL source/reader references]
 C --> D{Exact current ID / active alias / reader source?}
 D -- Yes --> P[Protected; never selectable]
 D -- No --> E{Exact current chapter prose duplicate?}
 E -- Yes --> F[Manual only, no default check]
 E -- No --> G{Owned scope, no ambiguous references?}
 G -- No --> U[Unknown; not selectable]
 G -- Yes --> H[Orphan; checked by default in UI only]
 F --> I[Explicit selected IDs: preview]
 H --> I
 I --> J[Recheck source hashes, owners, geometry, refs, pending, quality, leases]
 J -- Changed / busy --> U
 J -- Proven --> K[Per-book preview + exact tokens]
 K --> L[User confirms exact selected books]
 L --> M[Repeat authority checks and exact preview in sorted order]
 M --> N[Journal + remove exact old scope indices/files]
 N --> O[SQL transaction: release scope refs; retain other refs/staged/QC; delete exclusive keys/assets/packs]
 O --> R[Durable receipt + individual result]
 M -- Preview changed --> S[Per-item refusal; re-preview manually]
```

## Contract and storage

- `GET /api/local-books/corpus-data?page=1&page_size=50[&book_id=bk_...]`: fast register/current SQL union, deterministic ID ordering, page size 1–100. `verification_pending` and `counts_pending` are explicit; historical rows start in `verifying` with no selection, current IDs protected; true zero is reported only for a provably empty exact scope. `GET ...?book_id=<exact id>&verify=1` checks one row, counts actual assets and evaluates eligibility. It never starts generation. The UI verifies visible historical rows serially before current counts; closing stops launching requests. The main authority never holds its locks while waiting for worker count scans; fresh current IDs/revisions/reader references are checked on return. No first-page worker scan or eager exact preview, no SQL identity cache writes from GET. Exact filter supports the Batch historical link without selecting any other book. The authority exposes boolean or null `reader_reference`, `cleaning_reference`, `reference_status`, `eligible`, `default_selected`, reason. `associated_parts` counts actual stored published pool references, pending occurrences and physical legacy audio manifest segments, not distinct text. `associated_assets` counts distinct shared SQLite assets linked to the book. `protected_assets` is independently verified on eligible scopes; absent/unverifiable values are null. A current unregistered SQL book has no exact registered corpus and is protected, not a duplicate file. No pool BLOB is read for inventory. Direct current references, SQL aliases, active reader paths, incomplete/ambiguous historical relationship and unsupported sources cannot be deleted.
- Current exact SQL content ID is never deleted by this UI. Same digest alone is not sufficient to prove a different historical ID redundant. The main authority compares each chapter's exact title and ordered body characters with whitespace normalization only (no punctuation/content replacement) against a live complete SQL snapshot. The successful proof permits **manual-only** old registration cleanup, provided actual path and reference checks pass. Current SQL body stays unchanged. Uncertain/fingerprint-only relations are protected. Normal default selections are only genuinely eligible, nonreferenced old registrations; a selection is not permission to run anything.
- `POST /api/local-books/corpus-data/preview` `{book_ids:[...]}` accepts 1–100 unique exact IDs. Returns per-item eligibility, actual preview fields `work_id` (empty for standalone), `book_md5`, `token`, `reader_token`, `old_body_bytes`, `old_files`, `source_bytes`, `published_refs`, `pending_refs`, `legacy_parts`, `unique_assets`, `unreferenced_assets`, `protected_assets`, `removable_keys`, `removable_bytes`, `preserved_quality_records` and readable count aliases. No aggregate independent asset sum is advertised across books, since shared refs would double count.
- `POST /api/local-books/corpus-data/delete` requires `confirm:true` and exact `{book_id,book_md5,work_id,token,reader_token}` per selected item. Sequential deterministic execution revalidates current SQL/reader state at each item. If an earlier item changes a later preview (e.g. both share the same asset), the later item refuses with `completed:false,reason` and needs a fresh preview; no permission silently expands. Results include actual `removed_keys`, `removed_assets`, `removed_packs`, `removed_bytes`, `retained_assets`, `completed`. Network timeout is not proof of failure; query again before taking action. Existing scoped journals/SQL receipts allow safe replay of the exact confirmation. No global GC or VACUUM.
- Worker internal inventory `/api/v1/reader/internal/canonical-purge/inventory` and scoped preview/apply routes are loopback/token-only and denied through the public proxy. Main authority lock and reader synchronization lock protect concurrent edits; maintenance acquires exclusive generation slot and read lease barrier. Active work prevents cleanup. Legacy sibling TXT is eligible only if directly under the actual application `novels/` directory, matches `.readaloud` sibling, `novel_id`, raw MD5, decoded text MD5, full old geometry and exclusive source path, no hardlink, alias, external source or other owner. Unknown physical files fail closed. Standalone original external files are never deleted. Only known files in the exact scope are removed; marker retains identity without prose. Shared assets are retained if other refs, pending, staged, approval or regeneration still refer to them. QC diagnostics retain their original audio files and are marked `retired_source`, not synthesis success.

## Code locations (2026-12-26 snapshot)

| Layer | File and stable entry point |
|---|---|
| Authority / paged union / decisions | `ebook_crawler/corpus_data.py:inventory`, `_authority`, `_evaluate`, `_one`, `preview`, `delete` |
| Local HTTP routes | `ebook_crawler/server.py:AdminHandler.do_GET`, `do_POST` |
| Reader index protection / exact worker forwarding | `ebook_crawler/retirement.py:_reader_plan`, `purge` |
| Token-protected worker inventory | `synthesis/src/novel_tts/api/reader.py:corpus_data_inventory`; `services/corpus_data.py:inventory`, `_counts` |
| Exact verified source/geometry/journal/asset transaction | `synthesis/src/novel_tts/services/retirement_purge.py:_standalone_source`, `_make_plan`, `_commit_assets`, `apply`, `preview` |
| Reverse FK index | `synthesis/src/novel_tts/services/asset_pool.py:AssetPool.__init__` (new pool); `retirement_purge.py:_commit_assets` (existing pool, when explicitly running maintenance only) |

## Verification, measurements and limits

- `tests/test_corpus_data.py`: actual temporary worker import, standalone owned TXT, rejected wrong token, idempotent completion; real temporary main/worker HTTP, protected current SQL, verified manually selected legacy ID, exact historical filter, multi-selection, actual scoped removal. Existing `test_retirement_purge` and `test_canonical_retirement` exercise shared Opus, approval protection and SQL rollback/journal resume. No production file used for writes or tests.
- Real earlier explicitly authorized old 《遮天》 cleanup took 213 s for 1,208 assets because `keys(asset)` was missing a reverse FK index; even after matching keys are deleted, SQLite checks every child on each asset deletion. Read-only measured 543,012 keys. Isolated equal 500,000-key / 250,000-asset in-memory fixture deleting 120 assets: no index 3.239 s; indexed 0.0007 s for asset delete, index creation 0.1205 s; identical 499,760 remaining keys and zero FK errors. Disk/whole-job speedup is not claimed from this microbenchmark. Existing pools add the index only under explicit maintenance lease, not model hot-path startup.
- Read-only candidate audit for old 灵飞经 `bk_1e3689b249459c59eaac9bd38f92a862`: verified app-owned raw TXT 1,579,042 B, old book.json 1,675,918 B, 1 known voice metadata file, no SQL corpus refs/pending/assets/QC. No deletion performed. Listing eligibility still requires live authority checks immediately before preview/apply.
- Unbound pool assets with no classifiable registration, live/global reuse, or unknown outside references are not assigned to a book by guessing. This feature is not a general orphan vacuum. Physical SQLite file size does not necessarily shrink when assets are deleted. Future work: async durable multi-book job status and global orphan audit with independently reviewed scope. Present explicit cleanup replies per item; an interrupted or invalidated preview is never automatically re-submitted.

### Fast inventory follow-up (2026-12-26)

The deployed original aggregate GET took 30.499 s for 28 books. Read-only component audit: old Lingfeijing metadata 4.95 ms and counts 0.002 s; current Zhetian metadata 53.64 ms and counts 8.703 s (207,402 stored refs, 192,029 distinct assets), Tingxuelou counts 1.220 s. A single synchronous loop was not appropriate for the directory. New first-page path reads current SQL identity headers, local registry metadata headers cached by file stat, and at most a lightweight pending-scope/manifest-existence check. On the same production read-only snapshot (no service calls, no writes, immutable SQL only with empty WAL), 28 rows returned in **0.141 s cold / 0.036 s warm**, 22 immediate real counts, 13 historical pending. Actual canonical chapter prose hashes for all 15 current SQL works now take 1.55 s cold by using the canonical renderer/revision validation and parser without recomputing sentence splits. Exact cleanup preview and execution still perform live proof, not list eligibility. Worker exact preview counts are reused rather than duplicated; active generation defers heavy current counts. No zero is fabricated for unknown assets. Actual post-deployment HTTP latency must be measured separately, after deployment is authorized.

### Direct reference versus related content (2026-12-26)

`cleaning_reference` / `reader_reference` mean **direct** current content ID, SQL alias, or actual reader source/path reference only (unknown may be null). `cleaning_relation` / `reader_relation` independently describe `direct`, `same_content` (exact ordered chapter prose), `same_source` (verified actual source bytes match current SQL render, old geometry differs), `historical`, `unknown`, or `none`. These labels are not deletion authorization. A related legacy version is not presented as a second current book in the cleaning/reader library. Exact same-content legacy remains manual-only when independent ownership passes; uncertain same-source geometry remains protected, not selected.

Real read-only audit: old 遮天 `bk_13ff9f3e5b7c69b9f4eee6eeac754097` has no current SQL ID/alias and no audio; old source TXT and current SQL canonical render `bk_d41546c0c4c903f1d6c7ceab4b7b8d54` have exactly equal 19,937,251 bytes and SHA-256. Both have 1,821 chapter titles equal; previous geometry 167,094 sentences / 6,310,738 chars, current 199,854 / 6,311,416 chars. 266 older chapter concatenations are strict subsequences; 678 missing characters are 676 ellipsis punctuation and two quotation marks, no additional prose difference found by this comparison. New label `same_source` (not direct reference), `eligible=false`, default false; no production cleanup was done.

### Verified same-source historical cleanup (2026-12-26, later user clarification)

A separate legacy source can now be **manually** selected when the actual application-owned TXT bytes equal the current authoritative SQL render (SHA-256, independently matched against the worker exact source/body scope proof), even if the historical segmentation dropped punctuation or otherwise differs. Direct current IDs/aliases/reader paths, ambiguous/external or multiply-linked sources, hashes without actual byte proof and unknown reader/asset references remain protected. `reference_status=same_source` is manual-only, `eligible=true` only after both main and worker proofs, `default_selected=false`. `source-v1:` confirmation binds the reader proof, source SHA, current SQL work and revision, and the worker token; changes to authority/source/reader proof require a fresh confirmation, never silently reclassify the old authorization as an orphan deletion. Exact scoped worker journal retains original ownership proof for interrupted operations; a completed matching receipt can be reread without any new mutation.

The real old 遮天 `bk_13ff9f3e5b7c69b9f4eee6eeac754097` now passes the **read-only** combined proof: two direct references false, both same_source relations, manually selectable and not default-selected. Old source 19,937,251 B, derived metadata/prose 20,797,610 B, zero other files, assets and references. No production cleanup performed. High-port HTTP tests exercise actual same-source removal (TEMP only), shared current asset protected, exclusive old asset removed, exact current SQL text preserved, changed raw source, external path, SQL alias and stale authority revision refusal, and replay receipt. UI exact historical entry still requires manual selection before explicit preview/confirmation.
