# Stream padding and invented tail words

Investigation of 2026-12-10/11 on the fine-tuned Hindi models (v1 `new-1-averaged`, v2 `new-2`), run through the deployed orchestrator image (NeMo-Speech.cpp `f5f1002`, branch `feat/per-request-blank-penalty`).

## Decision

Deploy v2 and send each streamed turn with **160 ms of digital silence (PCM zeros) before the audio and 80 ms after it**, with the RC3 retry at **blank penalty 1.0** (`rc3_bp1`; see [the README](README.md#retry-blank-penalty-10)).

**Shipping setup, measured 2026-12-15:** v2 + server-side 160 / 80 padding + retry 1.0 gives **26.80% WER** against production non-VAD (26.42% against `reference_hi_vad`). Production today (v1, no padding, retry 1.5) gives 29.63%.

**Status: implemented in `asr/orchestrator/live_session.py` (2026-12-11), not yet deployed.** The defaults are `LiveConfig.pad_start_ms = 160` and `pad_end_ms = 80`. A client can override them per session in `session.update`, for example `{"pad_start_ms": 0, "pad_end_ms": 0}` to turn them off; values are clamped to 0–1000.

It was verified by patching the same change into a copy of the deployed orchestrator and running the full set with no client padding:

- 6,372 of 6,374 clips matched the client-padded run, with the same WER (26.82) and the same blank counts. The 2 mismatches differ only in their tail words, because the start pad arrives in the same packet as the first audio rather than as a separate packet.
- With the override set to 0/0, all 300 clips tested matched the old unpadded run.

## Results

All 6,374 clips of `combined_transcripts.csv`, through isolated copies of the production container (RC6 → RC3 retry at **penalty 1.5** for every row of this table except the last, `endpointing: false`, one request at a time, which makes the output deterministic). WER is measured against the production non-VAD transcript, a pseudo ground truth, on the 5,396 clips where it is non-empty.

| Model | Start / end pad | WER | `recording_*` | Other | Blank where production has text | Text where production is blank |
| --- | --- | --- | --- | --- | --- | --- |
| v1 | 0 / 0 (production today) | 29.63 | 27.40 | 31.89 | 242 | 373 |
| v1 | 160 / 0 | 28.18 | 24.39 | 32.04 | 202 | 370 |
| v1 | 160 / 80 | 27.62 | 24.22 | 31.09 | 216 | 354 |
| v2 | 0 / 0 | 28.70 | 26.04 | 31.41 | 203 | 401 |
| v2 | 80 / 0 | 27.91 | 24.50 | 31.38 | 169 | 424 |
| v2 | 160 / 0 | 27.36 | 23.56 | 31.24 | 153 | 442 |
| v2 | 160 / 80 | 26.82 | 23.47 | 30.22 | 166 | 419 |
| **v2, retry 1.0** (padding by the server, shipping setup) | **160 / 80** | **26.80** | 23.49 | 30.16 | 224 | 376 |

Paired bootstrap, 95% CI, in WER points:

| Change | Delta |
| --- | --- |
| v1 → v2 at 160 / 80 | −0.81 [−1.29, −0.32] |
| Adding the 80 ms end pad (v1 and v2) | −0.56 / −0.55 [≈ −0.67, −0.43] |
| v1 0 / 0 → v2 160 / 80 | **−2.81 [−3.34, −2.26]** |

**Retry 1.0 vs 1.5**, both at 160 / 80: −0.02 [−0.11, +0.07], no significant difference. Only RC3 retries change: all 5,251 RC6 finals are identical, and 183 of the 1,123 retried clips differ. 1.0 invents text on fewer clips where production is blank (376 vs 419), but leaves more clips blank where production has text (224 vs 166). 101 retried clips go from text to blank; production is empty on 43 of them.

The v1 column in `combined_transcripts.csv` (33.67%) came from a different pipeline, so don't compare against it.

## What causes it

### Start pad (160 ms)

The gain is real but its mechanism is **not understood**. It comes almost entirely from `recording_*` files; other sources don't move. Ruled out by tests or source reading:

- Packet size has no effect.
- The engine applies no dither.
- Speech onset isn't in the first encoder frame: the median first word starts about 1.4 s into the clip.

The start pad also adds some tail words. For v2, going from 0 to 160 ms makes 132 clips gain a tail word and 88 lose one; for v1 it's 191 vs 95. Most of its 2,400 changes are mid-sentence.

### End of stream: the engine decodes its own padding

`CacheStreamRunner::finalize()` (`src/asr/runner.cpp`, about lines 1206-1222) appends `chunk_size_mel + shift_size_mel` frames of **mel = 0.0** and runs them through the encoder and RNNT decoder as if they were audio. The code comment explains why: the last real frame needs a full right-context window, and the predictor needs an "all-zero enc frame to commit pending tail tokens".

- **Mel 0.0 is not silence.** The front end computes `log(mel + 2^-24)` with no normalization, so digital silence is about −16.6 per bin. A 0.0 frame looks like flat, loud input.
- **The decoder fills it with a sentence-completing word**, the RNNT predictor's language prior: है, में, नहीं, और, से, तो. This is where the "extra words at the end" come from.
- **NeMo doesn't have the problem.** It also right-pads the last chunk with 0.0 (`CacheAwareStreamingAudioBuffer`, `streaming_utils.py`), but returns `chunk_lengths` that exclude the padding, so the model never attends to or decodes it.

**Why the 80 ms end pad helps:** with real silence before the flush, the last real frames see silence as lookahead, and most invented words disappear. It is a blunt tool, though: it also removes some real final words.

**Evidence: 30 listening clips, v2, 160 ms start pad.** These are clips where the 80 ms end pad drops the last word(s). The C++ engine is compared with NeMo frame-level on the same `.nemo` weights, which masks the padding.

| Group | Clips | NeMo also produces the dropped word |
| --- | --- | --- |
| Dropping helped vs production | 12 | 1 (11 of 12 were invented) |
| Dropping hurt vs production (production has the word) | 9 | 8 (real words lost) |
| No WER change / production blank | 9 | 4 (27 and 30 come from the RC3 retry, so they aren't comparable) |

Engine word timestamps fit this. Invented words start a median of about 0.34 s after the real audio end, while real dropped words start about 0.1 s after it. Timestamps lag in general, though (the last *kept* word ends up to +0.6 s after the end), so timing alone is not proof.

In the full set, the v2 end pad drops tail words on 318 clips. Against production, 210 improve, 39 get worse, 41 don't change and 28 have a blank reference.

### Is it general or specific to our fine-tunes? (open)

- **Engine side, general:** the flush is upstream code. It was in the NeMo-Speech.cpp initial OSS release and is unchanged on NVIDIA `main` as of 2026-12-11. Upstream PR #41 (closed, not merged) notes that "a synthetic zero-padded tail … biases the RNNT head to emit a terminal `.`/`?`" on the stock punctuating models. No issue or PR reports invented tail words at end of stream.
- **Model side, specific:** no NeMo-trained model ever sees these frames, so the behaviour is undefined and varies by model. Our fine-tunes don't punctuate and are trained on short clinical turns that often end in है / रहा है, which may make them more prone to completing the sentence. v1 and v2 behave alike but share training data.
- **Not yet run:** the test that would decide it is the stock `nemotron-3.5-asr-streaming-0.6b` (`~/ASR_new/anand/streaming_exp/nemotron_base/`, `.nemo` and `q8_0.gguf`) on about 50 clean clips (FLEURS or LibriSpeech), C++ vs NeMo. Compare the model with itself, not with ground truth, so the stock model's weak accuracy on our logs doesn't matter. If the C++ output has tail words NeMo lacks, it's an engine issue: file it upstream with that repro.

## How to fix

| Option | Where | Effect | Cost |
| --- | --- | --- | --- |
| **A. Pad in the orchestrator** (decided) | `asr/orchestrator/live_session.py` | The measured −2.8 WER points. Keeps about 13% of tail drops that are real words lost. | Small, no rebuild |
| B. Mask the flush in the engine | NeMo-Speech.cpp `CacheStreamRunner::finalize()` / `process_one_chunk()` | Same as NeMo: decode only real encoder frames; padding is lookahead only and masked in attention. Should keep the real tail words *and* drop the invented ones. Then option A's end pad can probably go. | Engine change, image rebuild, full re-score |
| C. Training | Fine-tuning recipe | Augment with trailing silence or padding so the model learns to emit blank there. Doesn't fix the engine's 0.0 frames. | A training run |

### How the setting is implemented

- **Start pad:** `LiveSession.push` prepends `pad_start_ms` of PCM zeros, at the session sample rate, to the first audio of each turn.
- **End pad:** `_close_turn` pushes `pad_end_ms` of zeros to the engine before `finish()` on `commit` / `close`.
- **RC3 retry:** both pads also go into `_utterance_pcm`, so the retry decodes exactly what the primary saw.
- **Turns:** a turn with no audio is not padded. The pad restarts on every turn, including server-endpointed ones.
- **Partials:** any partial from the end-pad push is dropped, since the final supersedes it.
- **Word timestamps include the 160 ms start pad.** Subtract it if a caller needs times relative to its own audio.
- **`POST /transcribe` (batch) is not padded and was not measured.**
- **Don't confuse this with `legacy_first_chunk_zero_pad`** (`rc3.legacy_first_chunk`). That flag restores the old startup behaviour, zero-*mel* history on the first chunk, from before upstream PR #46. It is not a PCM pad and stays off.
- **Clients must not pad as well.** `scripts/mic_compare.py` and `scripts/padding_repro/svc_client.py` default to no padding for this reason. Use them with explicit pads only against an older, unpadded orchestrator.

## How to reproduce

Server `192.168.10.35`, reached through `-J user1@spark-d341`. Working directory: `~/ASR_new/frame_debug_v2_blanks/`. The scripts are in [scripts/padding_repro/](scripts/padding_repro/).

1. **Isolated test containers.** Same image and environment as `nemotron-orchestrator`, but loopback only and with no other traffic. Concurrent sessions change transcripts.
   ```bash
   docker run -d --name nemotron-orchestrator-v2test --gpus all -p 127.0.0.1:9423:8090 \
     -v /home/user1/ASR/anand/exp/models:/models:ro \
     -e NEMOTRON_SERVER_LANGUAGE=hi-IN -e NEMOTRON_SERVER_PORT=8090 -e NEMOTRON_RC6_PORT=8082 \
     -e NEMOTRON_RC3_MODEL_PATH=/models/from-spark-finetune_hi/FastConformer-Transducer-BPE-Prompt-Streaming-new-2.gguf \
     <production image id>
   ```
   For v1, use port `9433` and `…-new-1-averaged.gguf`.
   Images built before 2026-12-15 default to retry penalty 1.5: add `-e NEMOTRON_RC3_RETRY_BLANK_PENALTY=1.0` to measure the shipping setup, and check that `/ready` reports `retry_bp: 1.0`.
2. **Full-set runs.** About 12 minutes per pad per model when run alone.
   ```bash
   python svc_client.py --paths all_paths.txt --url ws://127.0.0.1:9423/v1/realtime \
     --out det_s160e80.jsonl --concurrency 1 --pad-start-ms 160 --pad-end-ms 80
   ```
3. **Score:**
   ```bash
   python compare_pads.py combined_transcripts.csv <dir with det_s*.jsonl / v1det_s*.jsonl>
   ```
4. **Word timestamps from RC6, inside the container.** The container user can't write to the mounted log directory, so output goes to stdout.
   ```bash
   docker cp clips/ nemotron-orchestrator-v2test:/tmp/clips
   docker cp rc6_words2.py nemotron-orchestrator-v2test:/tmp/
   docker exec nemotron-orchestrator-v2test python3 /tmp/rc6_words2.py /tmp/clips x 160 8082 0 > e0.jsonl
   ```
   Then repeat with `80` as the last argument.
5. **NeMo reference:** run `run_nemo_frames.sh`. It uses `speech_to_text_cache_aware_streaming_frame_infer.py` with `att_context_size=[56,6]`. Use `CUDA_VISIBLE_DEVICES=` (CPU) while the containers hold the GPU.

### Data (in `Documents/`, next to the source CSV)

| File | Contents |
| --- | --- |
| `v1_vs_v2_deployment_pads.csv` | Every clip × all 8 setups |
| `v2_endpad80_changes.csv` | The 557 clips the end pad changes, by type |
| `endpad_listen_30.csv` + `endpad_listen_30/` | Listening sheet and WAVs |
| `endpad_listen_30_nemo.csv` | Same clips with the NeMo reference |

Raw jsonl: `~/ASR_new/frame_debug_v2_blanks/{det,v1det}_s{0,80,160,160e80}.jsonl`, plus `tail30/`.

## Noise instead of zeros in the pad (tested 2026-12-24, rejected)

**Trigger.** A mic clip, "हाँ सुनपन रहता है", came out as हाथ on the live stack. The model says हाँ when there is no pad or only an end pad. Any zero start pad (80, 160 or 320 ms) flips it to हाथ. A white-noise start pad (−80 to −40 dBFS) or a pink one (−70 to −40) keeps हाँ.

**Full set.** 6,374 clips, production image, concurrency 1, padding done by the client (`svc_client.py --pad-kind/--pad-db/--dither-lsb`) with the server pad set to 0. WER is against the production non-VAD column, on raw ASR (`text_no_itn`).

| Setup | WER | Change vs zero pad, 95% CI | Clips better / worse | Blank where there is a reference |
| --- | --- | --- | --- | --- |
| Zero pad 160/80 (current) | 26.80 | | | 224 |
| White noise −70 dBFS, 160/80 | 27.79 | +0.99 [+0.66, +1.33] | 490 / 727 | 250 |
| White noise −60 dBFS, 160/80 | 27.94 | +1.15 [+0.80, +1.49] | 503 / 767 | 251 |
| Pink noise −60 dBFS, 160/80 | 28.35 | +1.55 [+1.20, +1.92] | 547 / 887 | 263 |
| No pad, ±1 LSB dither on the clip | 28.81 | +2.01 [+1.61, +2.41] | 767 / 1220 | 244 |

The client-side zero pad reproduces the earlier server-side 160/80 run: 26.82, difference +0.02 [−0.07, +0.11].

The 309 recordings in Downloads show the same mix. Noise fixes a few words (हाथ→हाँ, वयन→वजन) and breaks others (डायबिटिक पेसेंट→डेबिट पेशेंट, सामने→शाह में). See `Documents/noise_pad_downloads_2026-12-24.xlsx`.

**Decision.** Keep the zero pad. The हाँ/हाथ case is a model weakness at the start of an utterance and goes to training data. Tools: `scripts/padding_repro/compare_noise_pads.py`. Raw jsonl: `~/ASR_new/padtest/` on edgexpert.

## Related, not fixed

- **Malformed Devanagari, such as "निर्ोलोजी".** The BPE vocabulary has standalone halant and vowel-sign pieces; greedy RNNT doesn't constrain them, and the detokenizer joins them blindly. Rare: none in about 22k v1/v2 outputs apart from the reported clip. Fix later with a post-decode normalizer (drop a halant directly followed by a vowel sign).
- **ITN:** "वन ज़ीरो फाइव के जी" became "वन 0 5 के जी" instead of "105 के जी". See [ITN](ITN.md).
