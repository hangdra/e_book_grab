# Formal Qwen TTS automatic tail rescue

Snapshot: 2026-12-26. This document describes the additional terminal hard-QC attempt, not changes to model weights, normal Batch32, reader playback or manual re-generation.

```mermaid
flowchart TD
    A[Normal full-book batch] --> B[Existing hard-QC deferred tail]
    B --> C{Ordinary seed budget exhausted?}
    C -- No --> B
    C -- Yes --> D{Verified isolated Qwen audio QC or genuine no-EOS?}
    D -- No --> F[Existing terminal handling]
    D -- Yes --> E[One new seed, isolated official B1, full generation budget]
    E --> G{Hard QC passed?}
    G -- Yes --> H[Persist exact sentence checkpoint, rescue receipt, publish complete chunk]
    G -- No --> F
    E -. Stop or system failure .-> J[Keep pending, no invented terminal result]
```

## Boundaries
- Existing first pass and ordinary tail keep the configured batch size and current thresholds. Only exhausted, attributable Qwen failures can enter the additional rescue; a genuine full-budget same-seed recovery does not consume a new seed. Unknown engine errors and memory faults are not converted to synthetic success.
- Rescue uses a true one-row `synthesize_batch` call under `refill_windows.force_full_budget()`, which bypasses rolling/short Graph generation and preserves the official safety and EOS checks. A fresh integer seed is above all tried integer seeds when representable (uint32 wrap skips used seeds). No prior seed means a deterministic fresh integer seed derived from the semantic part key. An actual failed rescue is terminal; a hard-pass candidate is committed without any new soft retry. No hard-QC limits are weakened.
- Equivalent aliases in the same tail window and identical retry schedules share one physical rescue; successes can be reused from the exact semantic pool in later windows. Failed aliases outside that window retain their own existing independent retry ledger. No guarantee of content/word accuracy: these are duration/audio/EOS checks, not ASR.
- A stop before the rescue leaves the real previous attempts pending. An engine/system failure propagates and does not mark success or invent a final QC result. If a successful candidate's checkpoint write fails, the recorded seed is retained for crash recovery; the interrupted attempt may be replayed from that same seed, and no accepted clip is claimed until the checkpoint lands.

## Evidence and code
- `synthesis/src/novel_tts/services/synth.py`: `_ordinary_retry_exhausted`, `_tail_rescue_pending`, `_tail_rescue_seed`; `synthesize_groups_streaming` queue key, planned B1 slice, `deliver_window`, `_defer_hard_locked`, `_assemble_group`. The original continuation stores pending groups for the next tail pass; it naturally completes only after rescue/terminal transfer.
- `synthesis/src/novel_tts/engines/qwen3tts.py`: `synthesize_batch` and `_run_chunked_batches` honor forced full budget and official EOS validation. A one-row rescue never reserves a full rolling batch.
- `services/failure_store.py`: `RetryFailures.record_rescue_success` stores exact identity and successful receipt in `retry_rescue_success` only after the sentence checkpoint is committed. Recipe part `seed` and `qc_rescue` expose provenance when the complete block is assembled in that task. Terminal transfer copies the actual last `rescue` evidence, not a guessed seed. Shutdown checks read the terminal proof rather than assuming last retry success.
- `tests/test_isolated_tail_rescue.py`: eight isolated CPU/mock tests: ten occurrences/seven leaders, real B1 dispatch versus existing B32, terminal HTTP, persisted success evidence, stopped retry/resume, OOM preservation, structured no-EOS, same-seed accounting, manual retry unchanged, and successful-checkpoint/audit fault recovery. 30 existing tail/QC/cross-window tests also passed.

Historical read-only finding motivating this change: ten originally failed occurrences (seven unique inputs) later manually regenerated successfully; nine new durations were within their original hard QC limits, and the no-EOS occurrence published 19.2 seconds of audio. Model/voice/part keys were unchanged. Batch randomness is shared rather than independent per sentence, so different batch geometry can change the stochastic result at an identical seed. The improvement is a bounded chance of recovery; these CPU tests do not establish a real-model A/B gain or guarantee every rejected utterance can be recovered.
