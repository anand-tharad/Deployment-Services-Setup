# Handoff and plan for concurrent streaming translation

## Goal

Serve multiple live Hindi ASR sessions through the gateway. Every admitted session must receive usable intermediate English translations while the speaker is talking and a final English translation after commit. Downstream consumers depend on the intermediate updates, including during long utterances. The gateway should admit only the number of sessions that the full stack can sustain on the target server.

This plan uses the previously pushed GitHub revisions as its source baseline. Proposed scheduler, rate-limit, decode-slot, and admission changes still need to be designed and tested against that baseline. Spark-specific overrides belong in the experiment record.

## Published baseline

| Repository | Ref and revision | Role |
| --- | --- | --- |
| `anand-tharad/Deployment-Services-Setup` | `main` at `07648db4dba1648e2556bc8b62a4014bb94e9e06` | Docker Compose, master YAML and launcher, ASR orchestrator, translation, bridge, gateway, trace logging, and smoke tests |
| `anand-tharad/NeMo-Speech.cpp` | `feat/per-request-blank-penalty` at `4e7e4f7b09352615d9f222c1b04fb133b26d9f10` | RC3 SDK and RC6 server, native Hindi ITN, pre-ITN text, correlation IDs, and ITN timing |
| `anand-tharad/NeMo-text-processing` | `hi-itn-dgx` at `6368b4973fbf2f8555e6a8ebaa07f0130231bf38` | Hindi-only ITN grammar and Sparrowhawk FAR export |
| `anand-tharad/Hindi_Punk_Final` | `main` at `fd45c8c6cfc152e543c00fc7f9a8b8d7dc34227c` | Hindi-Punk export, production adapter tooling, and benchmark code |

- Clients open the gateway at `/v1/asr`. For Nemotron streaming, the gateway forwards audio to the ASR container and forwards ASR events to the translation WebSocket. The bridge is an optional standalone route.
- The ASR container hosts RC6 and the Python orchestrator. RC3 loads in the orchestrator. Native ITN processes final hypotheses. Hindi-Punk runs inside the orchestrator on the selected Hindi final when enabled. Partials skip both stages.
- The ASR final has `text_no_itn`, `text_itn`, and `text`. The gateway surfaces client-facing streaming results with `text`, `translation`, and `is_final`. An ASR-only partial can have an empty `translation` or repeat the previous English text. Measure new English updates rather than counting every gateway message.
- ONNX translation can load encoder, decoder, and decoder-with-past graphs in cache mode. No-cache mode uses the encoder and decoder graphs. Translation source cleanup is disabled in the master config because final ITN and punctuation belong in ASR.
- `config.yaml` and `deploy.py` build and start the stack. Module smoke tests live under `tests/`. Existing loopback integration tests exercise transports with model fixtures. Real-model capacity requires Spark testing.
- Requests can be correlated across gateway, ASR, and translation by `request_id`. Full payload logging is opt-in. Latency tests should collect timings and counts without retaining sensitive transcript payloads.

## Observations from Spark

| Experiment | Result |
| --- | --- |
| Initial build from the published Dockerfile | Native CMake stopped because normalization requires a private static SentencePiece archive. The Spark build proceeded after adding `RUN bash scripts/build_sentencepiece_static.sh` in the ASR builder before CMake configuration. A clean checkout still needs this build correction. |
| Short microphone stream | Gateway, ASR, and translation exchanged events with a shared request ID. A short final ONNX translation returned in about 157 ms. Native ITN samples were 23.192 ms and 87.248 ms. |
| Longer WAV with previews enabled | The WAV streamed for about 33 s and ASR finalized roughly 299 ms after commit. Hindi-Punk added punctuation in 2.307 ms in the cited run. Translation previews hit the 10 s deadline. Three consecutive failures stopped preview scheduling for that utterance. The final ONNX response took 157.2 s and arrived after the client disconnected. |
| Exact stalled final replayed directly against a healthy ONNX worker | HTTP 200 in 820 ms with the same 100 input tokens and 71 output tokens. Reported first-token time was about 18 ms in both the fast and slow runs. |
| Direct probe immediately after another stalled WAV replay | The previously successful direct request returned zero bytes before its 20 s timeout. The health endpoint had remained responsive during an earlier inference stall. |
| Same WAV with previews disabled | Final translation returned in 1.595 s at the backend. Gateway smoke test passed in 34.95 s including audio playback. Re-enabling previews reproduced the timeout. |
| KV cache enabled with previews enabled | The streaming stall still reproduced. Cache mode alone did not resolve it. |

The preview-enabled workload is the reproducible trigger on this fixture. The measurements leave open whether a decode step stalls, overlapping ONNX calls degrade performance, expired previews accumulate, or those effects interact. TTFT measures progress through the first token and does not locate delays in later decoder steps. The repeated successful direct calls establish a healthy baseline for the exact final payload.

Separately, the recording exposed number-grouping and translation-quality errors. Track those against the input and stage outputs after the streaming reliability work. Some ONNX final inputs may also be truncated at the published worker's 256-token source cap. Long-utterance acceptance must include an explicit source-coverage check.

## Detailed Spark experiment log

The entries below separate independent ONNX requests from gateway audio replays. Times copied from application logs are UTC. The smoke-test wall clock includes audio upload at real-time pacing. The ONNX HTTP `elapsed_ms` and NMT `duration_ms` cover their respective request spans. Neither should be compared directly with ONNX `ttft_s`, which measures time to the first generated token. Transcript bodies are omitted from the log excerpts. Use a non-sensitive recording for repeatable tests.

### 1. Fresh deployment and a working microphone control

1. Ran the master deployment on the Spark with the staged models and Hindi FARs. CMake detected CUDA 13 and architecture 121, then stopped with `normalization requires private static SentencePiece; run scripts/build_sentencepiece_static.sh`. No containers started in that attempt.
2. Added the SentencePiece build command inside the ASR image builder before native configuration. Reran deployment and verified gateway `/readyz`.
3. Opened an SSH port forward to gateway port 9416. Ran `gateway/scripts/gateway_client.py --mic --type nemotron-streaming --lang hi-IN` on Windows, spoke into the local microphone, and pressed Enter to commit. This demonstrated live ASR, streaming translation, and correlation IDs. The mic client did not save the audio.
4. For repeatable playback, captured microphone audio directly as 16 kHz mono PCM16 WAV with Python and transferred it to the Spark with `scp`. The gateway smoke test reads that WAV without FFmpeg.

The working microphone request `553e350b0d044641b59af5ba8c4fa3e7` had this sequence:

```text
15:51:41.509  translation  websocket.send  type=translation_partial  sequence=9
15:51:43.218  rc6          asr_itn_timing   input_bytes=150  rewrite_ms=23.188  itn_ms=23.192
15:51:43.242  asr          websocket.send  type=final_transcript  source=rc6_bp0  punctuation_stage_ms=21.913
15:51:43.243  translation  websocket.receive  message_type=final_transcript
15:51:43.399  onnx         http.response  status=200  elapsed_ms=155.506  ttft_s=0.016107
15:51:43.400  translation  translation.backend.response  backend_request_id=03a7cc79bb3b:1:final0  duration_ms=156.978
15:51:43.400  translation  websocket.send  type=translation_final
```

The raw ASR had spoken number words, ITN produced ASCII digits, and the punctuated field matched ITN for this utterance. A separate RC6 timing sample, request `b869501eca9849b29084117c02d2ba3f`, showed `input_bytes=362`, `rewrite_ms=87.245`, and `itn_ms=87.248`. These two samples establish observed costs, not latency percentiles.

### 2. Long WAV through the gateway with previews enabled

The first WAV smoke test used `--end close`. The command waited after playback and the expected translation did not appear. Retesting with explicit commit isolated the issue from close handling:

```bash
python tests/test_gateway.py --config site.yaml --wav sample.wav \
  --end commit --timeout 60 --verbose
```

For request `6d784938797042f88ccee6d2008dd43e`, the first diagnostic filter showed the gateway receiving commit, ASR emitting a final, and the NMT WebSocket receiving the final. It did not include the ONNX HTTP events. A second filter on the request ID recovered these events:

```text
16:07:25.933  onnx         http.request  max_new_tokens=512  first preview
16:07:35.935  onnx         http.response status=200  elapsed_ms=10002.769  completion_tokens=6
16:07:35.934  onnx         http.request  max_new_tokens=512  later preview
16:07:45.937  onnx         http.response status=200  elapsed_ms=10002.478  completion_tokens=45
16:07:45.935  onnx         http.request  max_new_tokens=512  third preview
16:07:56.251  gateway      websocket.receive  message_type=commit  elapsed_ms=32982.420
16:07:56.549  asr          websocket.send  type=final_transcript  punctuation_stage_ms=2.307
16:07:56.550  translation  websocket.receive  message_type=final_transcript
16:07:56.552  onnx         http.request  max_new_tokens=8192  final
16:07:56.554  onnx         http.response status=200  elapsed_ms=10618.871  completion_tokens=64  third preview
16:08:23.274  translation  websocket.disconnect  elapsed_ms=60001.071  close_code=1000
16:10:33.771  onnx         http.response status=200  elapsed_ms=157219.385
                           prompt_tokens=100  completion_tokens=71  truncated=false  ttft_s=0.017447
```

Filtering for `translation_partial` and `translation_final` returned no matching published events for that request. The warnings were plain text and omitted the gateway request ID. Searching without the ID showed the three failures for the translation session:

```text
16:07:35 WARNING translate.engine partial translation failed (session f2f54d2bebc2 utterance 1, 1 in a row): translation timed out after 10.0s (request f2f54d2bebc2:1:p1)
16:07:45 WARNING translate.engine partial translation failed (session f2f54d2bebc2 utterance 1, 2 in a row): translation timed out after 10.0s (request f2f54d2bebc2:1:p17)
16:07:55 WARNING translate.engine partial translation failed (session f2f54d2bebc2 utterance 1, 3 in a row): translation timed out after 10.0s (request f2f54d2bebc2:1:p32)
```

At 60 seconds the client had used about 33 seconds for playback and had roughly 27 seconds left for finalization. ASR finished in roughly 299 ms after commit. The final ONNX response arrived after disconnect. The previews were submitted and HTTP responses eventually appeared, but the preview caller deadlines had already passed. The **71-token** final finished well below the **8,192-token** budget. The recorded output length provides no evidence of a decode running to that cap.

### 3. Direct short translation while the worker was slow

Even a short text sent directly to translation stalled. To bypass the public NMT service and gateway, tested the two endpoints inside `nmt-onnx`:

```bash
docker exec nmt-onnx curl -fsS --max-time 5 http://127.0.0.1:8092/health

docker exec nmt-onnx curl -fsS --max-time 30 \
  -H 'Content-Type: application/json' \
  --data '{"text":"मुझे बुखार है।","src_lang":"hin_Deva","tgt_lang":"eng_Latn","max_new_tokens":32,"beam_size":1}' \
  http://127.0.0.1:8092/translate
```

Health responded while direct greedy inference hung. Restarted only `nmt-onnx` and the first short inference worked. A subsequent long gateway replay delivered English previews, then timed out on the final. A short direct probe stalled again afterward. This showed that a healthy first inference after restart did not establish sustained health.

### 4. Independent long-text ONNX runs after restart

Sent `final_hi.txt` directly to the worker with a 128-token output cap, first in greedy mode and then in beam search. These were sequential HTTP requests without gateway audio or streaming previews.

| Run | Beam size | Input tokens | Output tokens | TTFT | HTTP total |
| --- | ---: | ---: | ---: | ---: | ---: |
| Greedy 1 | 1 | 92 | 50 | 349.873 ms | 853.757 ms |
| Greedy 2 | 1 | 92 | 50 | 14.806 ms | 427.642 ms |
| Beam 1 | 5 | 92 | 52 | 17.766 ms | 872.754 ms |
| Beam 2 | 5 | 92 | 52 | 17.678 ms | 597.781 ms |

All four returned HTTP 200 and `truncated=false`. This established that the worker could decode a longer text repeatedly after restart. These requests had **92** input tokens, so they were followed by a replay of the exact **100-token** payload from the original stall.

### 5. Exact stalled final replayed directly

Extracted the JSON body from the ONNX `http.request` at `16:07:56.552` for request `6d784938797042f88ccee6d2008dd43e`, saved it as `/tmp/nmt-final-replay.json`, and set `beam_size=5` while preserving `max_new_tokens=8192`. The extraction and replay were then run separately. The first combined shell pipeline had created the JSON but skipped curl, consistent with the reader exiting early under `pipefail`. The escaped Hindi in JSON was valid.

For a new run, this extraction reads the entire log stream before writing the matched payload, so it also works with `pipefail` enabled. It requires payload logging and an available container log for the request.

```bash
umask 077
id=6d784938797042f88ccee6d2008dd43e
docker logs nmt-onnx 2>&1 | python -c '
import json
import sys

payload = None
for line in sys.stdin:
    try:
        event = json.loads(line)
    except ValueError:
        continue
    if event.get("event") == "http.request" and event.get("request_id") == sys.argv[1]:
        candidate = event.get("payload", {})
        if payload is None and candidate.get("max_new_tokens") == 8192:
            payload = candidate
if payload is None:
    sys.exit("Final ONNX request not found in logs")
print(json.dumps({**payload, "beam_size": 5}))
' "$id" > /tmp/nmt-final-replay.json
```

```bash
docker exec -i nmt-onnx curl -fsS --max-time 200 \
  -w '\nHTTP %{http_code} | total %{time_total}s\n' \
  -H 'Content-Type: application/json' \
  --data-binary @- http://127.0.0.1:8092/translate \
  < /tmp/nmt-final-replay.json
```

```text
prompt_tokens=100  completion_tokens=71  truncated=false  ttft_s=0.01782745006494224
HTTP 200 | total 0.820464s
```

This matches the stalled run's token counts and closely matches its TTFT. A standalone request with identical input and decode settings could complete in under one second.

### 6. Reproduce the worker slowdown with gateway replay

Without restarting or changing the cache setting after the healthy direct run, replayed the WAV with `--end commit --timeout 90 --verbose`. Gateway assessment `smoke-a24187eb708c4acc8c6ba297311b6f1e`, session `gw-3f5a77ad16354946a98aedc0f71018a3`, showed nonempty intermediate English and ended with `FAIL: TimeoutError:`. Several emitted gateway partials carried the same English text alongside newer ASR hypotheses.

With the original worker still running, replayed `/tmp/nmt-final-replay.json` directly with `--max-time 20`:

```text
curl: (28) Operation timed out after 20003 milliseconds with 0 bytes received
HTTP 000 | total 20.003051s
```

The same direct request went from **820 ms** before the streaming replay to a **20 s timeout** after it. This established that the slowdown could affect the ONNX worker beyond the gateway WebSocket that triggered it.

### 7. Controlled preview-off and preview-on gateway runs

Passed `TRANSLATE_PARTIAL_ENABLED: "false"` into the `nmt-onnx` service environment and reapplied deployment with `--no-build`. The same WAV with explicit commit produced ASR partials with empty English fields, then delivered a final English translation:

```text
Gateway nemotron-streaming, partials=191, request_id=5e6de8fa592245f4824d6ce4f82d7c23
PASS (34.95s)
02:37:08.917 translation.backend.response backend=onnx backend_request_id=e7e873a6a01b:1:final0
             status=200 elapsed_ms=34871.197 duration_ms=1595.246
```

Re-enabled previews and repeated the WAV. The timeout reproduced. Also ran with **KV cache enabled and previews enabled**. The user reported the same failure. No matching timings for that cache-on rerun were supplied, so it counts as a qualitative reproduction rather than a measured performance comparison.

The evidence supports testing preview lifecycle and backend contention first. The root cause inside the decode path remains open. Candidate rate limits, queue policies, multi-slot inference, and gateway admission discussed afterward belong to the work plan. They are not Spark results from the published baseline.

## Work plan

### 1. Reproduce from the published baseline

- Build from the pinned revisions and track the SentencePiece build fix separately. Capture the effective Spark config, ONNX graph and tokenizer versions, provider, GPU, driver, cache mode, and preview settings for each run.
- Use a short, non-sensitive WAV and at least two longer Hindi WAVs. Retain the exact final replay payload as a controlled diagnostic fixture when its content is suitable for retention.
- Establish three controls on a fresh worker. Run the exact final directly, replay the long WAV with previews off, then replay with previews on. Keep the model, beam size, token budgets, and cache mode fixed. If streaming stalls, probe the direct worker before restarting.

### 2. Locate and contain stalled decode work

- Instrument `nmt/indic_translate_stream/backend/onnx.py` and `nmt/indic_translate_stream/onnx_server/app.py`. Correlate preview or final type, enqueue and start time, active work count, tokenization and encoder time, TTFT, total decode time, cancellation, and output token counts. Sample slow decoder steps so a hung call can be distinguished from a queued decode.
- Propagate cancellation after timeout, supersession, or client disconnect. Remove expired queued work and stop active decode work at safe cancellation points. Keep a slot accounted for until the worker actually exits. A synchronous ONNX call may require a separate recovery strategy if it never returns.
- Test cancellation before starting inference, during inference, and under repeated timeouts. Verify that a later independent request can complete without a container restart after recoverable cancellation.

### 3. Schedule concurrent previews and finals

- Maintain at most one pending preview per session or active utterance. Update that pending preview with the newest eligible hypothesis while preserving the session's place in the queue. Two long sessions must both receive English updates.
- Give finals bounded preference so short sessions can finalize promptly and a waiting long session cannot be overtaken indefinitely. Cover the case where a stream of short finals arrives while two long sessions continue speaking.
- Compare one active decode slot with bounded parallel inference on the target Spark. Record per-session update gaps, final latency, queue time, GPU memory, and impact on ASR and punctuation. Choose slot capacity from this test. Apply preview window, cadence, output budget, or beam changes separately when the timings show which cost dominates.
- Preserve the published gateway event schema and trace IDs. A queued preview that expires should have an observable reason. Track unchanged English sent with a newer ASR partial separately from a fresh translation.

### 4. Apply admission control at the gateway

- Enforce a configurable active WebSocket session limit before starting upstream ASR and translation work. Hold the slot through final translation and release it on close, disconnect, startup failure, or processing error.
- Define a retryable overload response and verify it with downstream consumers. Include request ID and capacity metadata in logs. Keep direct backend ports internal so clients use the gateway capacity limit.
- Choose the limit from full-stack measurements, including concurrent long speech, short finals, ASR, and punctuation. If the gateway is replicated, define how the total admission budget is shared across replicas.

### 5. Verify before release

| Scenario | What to verify |
| --- | --- |
| Repeated single-session long replay | Fresh intermediate English and a final on every run without restarting |
| Two long sessions start together | Both get fresh English throughout speech and both get finals |
| Long sessions plus a burst of short commits | Long previews keep progressing and short finals complete |
| Disconnect or timeout under load | Queued work clears, active work releases capacity when it exits, and later sessions remain healthy |
| Capacity plus one | Excess client gets the documented overload response. New sessions are admitted once a slot is released. |
| Long input and output coverage | Preview windows progress, final source truncation is visible, and the final covers the required source text |
| Clean deployment | Fresh build succeeds, readiness passes, and smoke tests cover gateway streaming and batch, ASR, translation, and optional bridge |

Set the downstream latency requirements before selecting production values. Record time to first nonempty English, longest interval between fresh English updates per session, commit-to-final latency, error rate, and GPU headroom. Report per-session results as well as aggregate percentiles so a starved session is visible. Advance from one session to two, then four or more only while the measured session-level requirements continue to hold.

## Next checkpoint

Start from the published revisions, make the clean ASR build reproducible, and collect an instrumented comparison of the exact direct decode against the preview-enabled WAV run. Use that trace to decide how to isolate or cancel a stalled decode before choosing production concurrency and gateway admission values.
