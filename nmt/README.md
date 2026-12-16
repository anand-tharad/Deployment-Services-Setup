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
