# Translation service

NMT receives ASR text over `/v1/translation` or one-shot JSON over
`POST /v1/translate`. The service produces provisional translations from
partial ASR hypotheses and an authoritative translation for each final.
It passes the ASR final through as its source. ASR owns source ITN and
punctuation. Optional cleanup applies only to the translated output.

The `onnx` profile bundles the IndicTrans2 ONNX model server. The `vllm`
profile bundles the vLLM model server. Run one profile at a time.

## Defaults

| Setting | Default |
| --- | --- |
| Published service port | Host `9414` → container `8100` |
| Selected profile in master YAML | `onnx` |
| ONNX KV cache | Enabled. Set `translation.onnx_use_kv_cache: false` for full-prefix decoding. |
| Model server ports | ONNX `8092`, vLLM `8091` inside the container |
| Languages | Backend source `hin_Deva`; default target `eng_Latn` |
| Partial requests | Enabled; `5` minimum tokens, `300 ms` minimum request interval, `1` concurrent partial per utterance |
| Backend limits | Preview `512` tokens and `10 s`; final `8192` tokens and `960 s` |
| Native model settings | ONNX beam size `5`; vLLM served name `indic-translate` and Compose GPU utilization `0.22` |
| Translation-output cleanup | Off; configured URL `http://host.docker.internal:5013/postprocess`, timeout `5 s` |
| Payload logging | Off; use `observability.log_payloads` or `TRACE_LOG_PAYLOADS=1` |

## Run and test

From the deployment checkout root, set `translation.backend` and its model
paths in `config.yaml`, then run:

```bash
python3 deploy.py --check
python3 deploy.py
curl -fsS http://127.0.0.1:9414/health
python3 tests/test_translation.py --config config.yaml --mode both
```

To test the model server directly from a network that can reach its port:

```bash
python3 tests/test_translation.py --mode onnx --base-url http://127.0.0.1:8092
python3 tests/test_translation.py --mode vllm --base-url http://127.0.0.1:8091 --served-model indic-translate
```

The Compose deployment leaves both model ports internal. Use the public
service test on the host, or run the backend test in a suitable environment
that shares the model server's network. The service test checks both
translation and whether the supplied ASR text stayed intact.

## ONNX with or without KV cache

Set `translation.onnx_use_kv_cache: false` in `config.yaml` and run
`python3 deploy.py` to install the updated code and recreate NMT. After
the image includes this feature, a change to the cache flag only needs
`python3 deploy.py --no-build`. With manual Compose, use
`TRANSLATE_ONNX_USE_KV_CACHE=0` in `nmt/docker/.env`. The vLLM profile
is independent of this setting.

- With caching enabled, the ONNX server loads `encoder_model.onnx`,
  `decoder_model.onnx`, and `decoder_with_past_model.onnx`.
- The ONNX worker defaults to one decode slot across sessions. Set
  `translation.onnx_decode_slots` in the master YAML to test parallel decoding.
  It admits up
  to two finals ahead of a waiting preview, then gives the oldest preview a
  turn. Requests within each class are served in arrival order.
  Disconnected requests leave the queue or stop between
  decode steps. The `onnx.decode.start` and `onnx.decode.end` events report
  queue and decode times with the request ID.
- With caching disabled, it loads only `encoder_model.onnx` and
  `decoder_model.onnx`. Each step re-runs the full generated prefix and
  fetches logits. Keep any external ONNX data files that those graphs use.
  This avoids loading a second decoder session and retaining cache tensors
  between steps. Peak inference memory can still vary with prefix length,
  beam size, and the ONNX Runtime allocator.

Both modes use the same API, default beam size of `5`, and response
fields. To match the greedy decoding strategy from
`test_IndicLLM_onnx_no_cache.py`, set `beam_size=1` on the direct ONNX
request. Use the same beam size and token limit for cache comparisons.

```bash
python3 tests/test_onnx_kv_cache.py
python3 tests/test_translation.py --mode onnx --base-url http://127.0.0.1:8092 --beam-size 1
```

For manual NMT-only deployment, run `python3 generate_env.py` from the
checkout root and then run
`docker compose --env-file nmt/docker/.env -f nmt/docker/docker-compose.yml up -d --build`.
The generated file sets `COMPOSE_PROFILES` from `translation.backend`
and includes the mount settings for both profiles.

## CTranslate2 chunking

The model drops the end of long inputs. Spark clip `recording_51978_…05-33-01` (443 characters, one ASR sentence with commas only) lost everything after "diabetes", including the 2004 bypass. A 184-character final lost "no blood in the urine". So the ct2 server splits every final, and every preview (`CT2_CHUNK_PREVIEWS`, default on), before translating. The rules follow `test_IndicLLM_onnx_no_cache.py` (`split_into_chunks`):

1. Split after every `।` `॥` `|`, and after `?` `!` `.` followed by a space. A `.` inside a number does not split.
2. A sentence longer than `CHUNK_LONG_CHARS` (150) is split after है हैं था थी थे हूँ हूं, unless the next word continues the clause (कि की ना न क्या जो).
3. A piece still longer than that is split before और लेकिन पर मगर परंतु किंतु.
4. Pieces under `CHUNK_MIN_WORDS` (3) join the previous piece.
5. Runs over `CHUNK_MAX_WORDS` (100) are cut at word boundaries.

The chunks are translated as one batch. Each translated part is ended with a full stop, and an unmatched opening quote, which the model adds to short inputs, is removed.

Measured on spark (ct2 int8, beam 5), with the chunks of one final sent together:

| Final | Before | After |
|---|---|---|
| 443 chars | 1 chunk, 318 ms, output stopped at "diabetes" | 10 chunks, 182 ms, complete |
| 184 chars | 1 chunk, 316 ms, "no blood" lost | 7 chunks, 100 ms, complete |
| 195 chars | 1 chunk, 220 ms | 4 chunks, 182 ms |

The wait is set by the longest chunk, so latency drops. Output tokens go up (118 vs 44 for the long clip) because nothing is cut off. With 8 sessions running at once, final translation took 84 to 229 ms. Settings: `CT2_CHUNK_LONG_CHARS`, `CT2_CHUNK_MIN_WORDS`, `CT2_CHUNK_MAX_WORDS` in `docker/docker-compose.yml`. Set `CT2_CHUNK_LONG_CHARS=0` to turn off the clause split.

**Previews and the chunk cache.** Unchunked long previews lost their end the same way finals did, and took about 1.3 s. Previews are now chunked too. Each translated chunk is kept in an LRU cache (`CT2_CACHE_SIZE`, 4096 entries; key: source, target, beam, max tokens, text). A preview only translates the chunks that changed since the last one, and the final reuses them, since previews and finals decode identically (beam 5). Two sessions asking for the same chunk at once share one decode. Measured on spark: long-preview p50 went from 1275 ms to 189 ms, long finals from about 300 ms to about 2 ms (all chunks cached), with 3 to 5 times fewer model requests on long utterances and a 75% hit rate in a real session. `CT2_CACHE_SIZE=0` turns the cache off; `/stats` reports `cache_hit`, `cache_shared` and `cache_miss`.

## English ITN (numbers in final translations)

The translator writes numbers as words ("a fever of one hundred and two degrees"). Final translations go through a numbers-only English ITN (`english_itn.py`), so the client gets "a fever of 102 degrees". Previews are sent as the model wrote them, which keeps the ITN cost off the preview path. ASR runs with `asr.itn.keep_decimal_words: true`, so spoken decimals reach the translator as words ("टू पॉइंट वन"), and this step writes 2.1.

What it converts, all from NeMo's English ITN (`nemo_text_processing` 1.1.0, cased input):

| Class | Example |
|---|---|
| cardinal | twenty five thousand → 25000, seventy-two → 72 |
| decimal | two point one → 2.1 |
| money | one hundred rupees → ₹100 |
| measure | seventy two kilograms → 72 kg (hour/minute/second units are left out, so durations stay written) |
| date | nineteen ninety eight → 1998 (years 19xx/20xx only) |

What it leaves alone, on purpose:
- Time ("eight thirty"), BP readings ("one forty over ninety"): a tagging that would mix digits and number words in one number is rejected.
- Ordinals ("first"), whitelist abbreviations ("doctor" → "dr."), emails/URLs ("at" → "@"), telephone numbers.
- One to twelve standing alone ("two tablets"), and fractions ("two and a half"): NeMo's own behaviour.

If no tagging passes, the original text is returned unchanged. On 500 real spark translations only numbers changed. Cost: p50 0.7 ms, max 14 ms per final.

The grammar is compiled at image build time: the `itnbuild` stage of `docker/Dockerfile.ct2-gpu` (and `Dockerfile.ct2`) builds OpenFst 1.8.3 and pynini 2.1.6.post1 (no aarch64 wheel exists), then runs `english_itn/build_far.py`. Only the stripped FST libraries (15 MB), the pynini wheel and the FAR (2 MB) reach the runtime image; nemo_text_processing and its dependencies stay in the build stage. This stage takes about 10 minutes on a cold build and is cached after that. `TRANSLATE_ENGLISH_ITN=false` turns it off.

## Changes that affect other settings

| Change | Also update or verify |
| --- | --- |
| `translation.port` | The launcher updates gateway HTTP/WS and bridge translation URLs. For manual Compose, set `SERVICE_PORT` and update gateway `TRANSLATE_HTTP_URL`/`TRANSLATE_WS_URL` and bridge `TRANSLATION_URL`. |
| `translation.backend` or model paths | Supply ONNX model **and** tokenizer directories, or the vLLM checkpoint directory. Stop the previously running backend before switching profiles on the same host port. |
| `translation.onnx_use_kv_cache` | Recreate the ONNX container and check the startup log for `kv_cache=True` or `kv_cache=False`. Gateway, bridge, and translation clients keep the same settings and response fields. |
| Internal `MODEL_PORT` or vLLM served name | Keep the model process, its readiness URL, and the backend client URL/model name aligned. The container entrypoint derives the backend URL from `MODEL_PORT`. The served name comes from `TRANSLATE_BACKEND_MODEL`. |
| Source or target language | Match the deployed model's source language. Gateway requests use `gateway.target_language`; bridge sessions can send `target_language`; direct callers can set it per request. Update test expectations when the target changes. |
| Partial scheduling or final timeouts | Runtime defaults live in `indic_translate_stream/config.py`. Changing a final timeout can also affect bridge drain time and client test `--timeout`. Keep those long enough for final results. |
| Cleanup URL or timeout | Update `translation.cleanup_url` or `cleanup_timeout_s` and ensure the optional backend is reachable. Changes to source normalization go through [ASR ITN](../asr/ITN.md) or [Hindi-Punk](../asr/PUNCTUATION.md). |
