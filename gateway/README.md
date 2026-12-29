# ASR gateway

The gateway is the public entry point. It receives PCM16 on `/v1/asr`,
assigns a request ID, and streams or batches audio according to `asr_type`.
It calls ASR and translation directly. It sends result snapshots with
`text`, `translation`, and `is_final`. Final snapshots can also carry
`raw_text` and `raw_translation`.

## Defaults

| Setting | Default |
| --- | --- |
| Published endpoint | Host `9416` → container `5020`, WebSocket `/v1/asr` |
| Health endpoints | `/healthz` checks the process; `/readyz` probes ASR and translation |
| Supported `asr_type` | `nemotron-streaming`, `nemotron-batch`, `bodhan-batch`, `hi-batch` |
| Alternative ASR services | Bodhan and Hindi batch are disabled by default |
| ASR upstream | `ws://host.docker.internal:9413/v1/realtime` in Compose |
| Translation upstreams | `ws://host.docker.internal:9414/v1/translation` and `http://host.docker.internal:9414/v1/translate` |
| Client audio | Mono PCM16 at `16000` Hz |
| Session limits | `200` MiB batch spool cap; endpoint detection opt-in for Nemotron streaming, with `800 ms` silence threshold |
| Target language | `eng_Latn` |
| Payload logs | Off; request ID returned in the handshake and `session.started` |

## Run and test

From the deployment checkout root:

```bash
python3 deploy.py
curl -fsS http://127.0.0.1:9416/readyz
python3 tests/test_gateway.py --config config.yaml --wav sample.wav --end close
python3 tests/test_gateway.py --config config.yaml --wav sample.wav --asr-type nemotron-batch
```

For a manual client with an ffmpeg-readable recording:

```bash
python3 gateway/scripts/gateway_client.py --file sample.wav \
  --type nemotron-streaming --url ws://127.0.0.1:9416/v1/asr
```

### Comparing two gateways

`compare_gateways.py` streams every audio file in a folder to two gateways at real time, shortest first, and writes one text file. It shows each clip's finals side by side (`text`, `raw_text`, `translation`, `raw_translation`, same-ASR flag), followed by the raw `is_final` JSON for each gateway. The assessment ID is the file name. If a session ends without a final, its last partial is shown and marked. Clips that already have a final are skipped, so rerunning the command resumes. `--force` re-runs them, and `--report-only` rebuilds only the text file.

```bash
# The production gateway is reached through spark (only needed for 192.168.10.35).
ssh -f -N -L 15020:192.168.10.35:5020 user1@spark-d341
python gateway/scripts/compare_gateways.py /path/to/folder \
  --a ws://spark-d341:9416/v1/asr --a-name spark --a-parallel 4 \
  --b ws://127.0.0.1:15020/v1/asr --b-name prod --b-parallel 1
# -> /path/to/folder/compare_spark_vs_prod/finals_spark_vs_prod.txt

# One gateway only: leave out --b.
python gateway/scripts/compare_gateways.py /path/to/folder --a ws://127.0.0.1:15020/v1/asr --a-name prod --a-parallel 1
# -> /path/to/folder/finals_prod/finals_prod.txt
```

The two names must differ: each one names its output files (`<clip>_<name>.jsonl`).

Keep production at `--b-parallel 1`: its onnx translator can stall on long utterances, and then its gateway sends no final (asr/TODO.md).

For manual gateway deployment with its upstreams already running, run
`python3 generate_env.py` from the checkout root to derive the URLs
in `gateway/docker/.env`, then run
`docker compose --env-file gateway/docker/.env -f gateway/docker/docker-compose.yml up -d --build`.

## Changes that affect other settings

| Change | Also update or verify |
| --- | --- |
| `gateway.port` | Update application clients, reverse-proxy routes, firewall rules, and external health probes. The test script reads the port from `--config`. |
| ASR or NMT published port | The master launcher derives all three upstream URLs. With manual Compose, update `NEMOTRON_WS_URL`, `TRANSLATE_WS_URL`, and `TRANSLATE_HTTP_URL` as applicable. Verify with `/readyz`. |
| `gateway.target_language` | The gateway forwards the target to translation in both modes. Update fixtures and expected outputs. Standalone bridge clients set their own target. |
| Session input language | Clients supply `lang` in `session.start`. Use a language supported by ASR and by the deployed translation backend. |
| Alternate batch backend | Configure the gateway process's `BODHAN_ENABLED`/`BODHAN_URL` or `HI_ENABLED`/`HI_ASR_URL` before selecting it from a client. Pass additional runtime variables to the gateway container explicitly when using Compose. |
| Payload logging | Enable `observability.log_payloads` in master YAML to see events across services. A gateway-only toggle shows only gateway-side traffic. See [observability](../common/README.md). |
## Session cap and queue

`gateway.max_active_sessions` caps active `/v1/asr` sessions per gateway
process: `60` in the shipped YAML (GB10 with MPS and 3 RC6 processes; re-measure
on other GPUs), `0` for uncapped. A session over the cap waits in a queue, first
come first served, for up to `gateway.queue_timeout_s` (30 s) and gets
`session.started` when a slot frees. Whatever it sends meanwhile (audio,
`commit`, `close`) is kept, up to 16 MiB, and replayed in order once admitted.
No new message type is sent while it waits.

At most `gateway.max_queued_sessions` (60) wait. One more than that, a session
still waiting at the timeout, or one past the 16 MiB hold gets an error with
code `server_busy` and close code `1013`. `0` turns the queue off. `/readyz`
reports `sessions` (active, queued and the limits), and the logs record
`gateway.session_queued`, `session_admitted` (with `waited_ms`),
`session_rejected` (with the reason) and `session_left_queue`. Direct backend
connections bypass the cap.

Measured on spark-d341, 2026-12-29 (3 RC6, MPS; 720 clips at real-time pace,
translation included): 60 sessions, end-to-end p95 1.00 s; 70 sessions against
the cap of 60, queue wait p95 1.4 s (max 1.9 s), end-to-end p95 0.88 s, no
session rejected. `tests/test_gateway_queue.py` passed against a gateway with a
cap of 2, a queue of 3 and a 20 s timeout.

```bash
# Behaviour check against a gateway started with a small cap (see the script's docstring):
python3 tests/test_gateway_queue.py --url http://127.0.0.1:9416 --wav sample.wav
# Load: 60 sessions at real-time pace, end-to-end latency and queue waits.
python3 gateway/scripts/load_test.py --url ws://127.0.0.1:9416/v1/asr --clips clips/ --sessions 60 --out run.jsonl
```
