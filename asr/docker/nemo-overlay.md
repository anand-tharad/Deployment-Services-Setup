# nemo-speech overlay

Files here are copied over the cloned nemo-speech tree (same relative paths) before
it is configured and built (`COPY docker/nemo-overlay/ /build/nemo-speech/` in the
Dockerfile). They are full replacements for the upstream files at
`NEMO_SPEECH_REF`. When that ref changes, diff each file against the new upstream
before building.

Move these changes into the nemo-speech fork, then delete the overlay.

## src/common/text_normalization/fst_normalizer.cpp

Upstream keeps one Sparrowhawk normalizer behind a mutex, so every ITN call in a
process runs one after another. A 30 s utterance costs 0.3–0.7 s of ITN. When 20
sessions finish together, their finals queued behind each other: 3.2 s worst case
measured on spark-d341 (GB10, 2 RC6 instances, 2026-12-10).

The overlay keeps a pool of normalizers (`NEMO_SPEECH_ITN_INSTANCES`, default 4 in C++),
loaded at startup, and each call borrows one. The Hindi grammar is about 17 MB,
so each extra normalizer is cheap. Postproc work runs on `--asr.postproc.cpu_workers`
threads (upstream default 2). `docker/entrypoint.sh` sets both from
`NEMOTRON_ITN_WORKERS` (default 10, one per stream an instance serves).

## Incremental ITN (src/asr/postproc/pipeline.{h,cpp}, src/asr/recognizer.{h,cpp}, server/http/http_server.cpp)

Running ITN on the whole final made it most of the ASR final latency: about 1.0 s of
the 1.16 s from commit to final on a 900-byte utterance at 10 sessions. Most of that text had
already been seen, unchanged, in earlier partials.

`IncrementalItn` (one per stream) converts text once, while partials arrive:

- Each partial asks the grammar for alignments (`ShowLinks`) on the unconverted tail.
- Text is frozen (converted and kept) only at a boundary between two plain words. The words must
  match the previous partial and not be among the newest 2, so ASR rewrites rarely reach frozen text.
- A grammar span (a number, say) stays spoken until a stable plain word follows
  it, because it could still grow: `सेवन` → `सेवन सेवेंटी` → `सेवन सेवेंटी फाइव` = 775.
- The final converts only the unfrozen rest, then runs punctuation and formatting.
- It falls back to the full path in four cases: word timings are requested, the profanity filter is on, the request is
  verbatim, or ASR changed frozen text (the stream resets).

The ShowLinks Token line is `Token: <id> <written> <first,last> ...`. Field 2 is the output text,
not the input. The offsets are inclusive and count an ASCII char as 1 and any other code point as 2
(neither bytes nor code points). Two earlier parsers failed for this reason. One matched on field 2,
so nothing froze after the first number. The other used byte or code-point offsets, so nothing froze at all.

The HTTP delta is now computed on the spoken text. Each event also carries
`transcript` (written) and `transcript_no_itn` (spoken). The orchestrator shows the written text
on partials.

Switch: `NEMO_SPEECH_ITN_PARTIALS=1` (from `NEMOTRON_ITN_PARTIALS`, default 1). Set it to 0 for full-text ITN.

Measured on spark-d341, 2026-12-10, sample.wav (32.7 s, 902 bytes):

| | full-text ITN | incremental |
|---|---|---|
| ITN at final | 524 ms | 8–11 ms (74 of 76 words frozen) |
| ITN per partial | – | 25–35 ms |
| live ASR final p95, 10 / 20 sessions | – / 1.05–1.67 s | 0.23 / 0.47 s |
| live E2E p95, 10 / 20 sessions | – / 2.5–2.7 s | 1.13 / 1.98–2.19 s |

The 10-session E2E now equals the run with ITN off (1.10–1.25 s).

Side effect: converting short segments avoids a long-context grammar error.
Full-text ITN gives `20 5 सेवन 70 5` and `वन 40`; incremental gives `25 775` and `140`.
The grammar itself still needs fixing for English number words.
