# Nemotron ASR

ASR accepts PCM16 over `/v1/realtime` and audio uploads over `POST /transcribe`.
RC3 runs in the Python orchestrator through the NeMo-Speech.cpp C ABI. RC6
runs as a separate native process inside the same container. The orchestrator
tries the configured primary and may retry an empty result. Both engines use
the same fine-tuned GGUF.

Hindi ITN and Hindi-Punk apply to finals. The WebSocket final has
`text_no_itn` (before ITN, after any profanity masking), `text_itn` (native
final before Hindi-Punk), and `text` (the client-facing final). Partial events
remain decoder hypotheses. See [ITN](ITN.md) and [Hindi-Punk](PUNCTUATION.md)
for standalone checks. See [stream padding](STREAM_PADDING.md) for the decided
160 ms / 80 ms turn padding and the engine's
end-of-stream flush that invents tail words.

## Defaults

| Setting | Default |
| --- | --- |
| Published port and native ports | Host `9413` → orchestrator `8090`; RC6 is container-local on `8082` |
| Language and audio | `hi-IN`; WebSocket PCM16, with `16000` Hz mono as the session default |
| Primary and retries | `rc6` primary; streaming for both engines; fallback preference `rc3_bp1` |
| RC6 processes | `3` (`asr.rc6_instances`), batching off, each stream to the least-loaded process; RC3 retries unbatched |
| Streams per RC6 process | `64` (`NEMOTRON_RC6_STATE_SLOTS`, image default); the engine default of 16 failed the 17th stream |
| CUDA MPS | On (`cuda.mps`): one daemon, `nemotron-mps`, for the RC6 processes, the orchestrator and nmt-ct2 |
| RNNT right context and penalty | RC3 `3`, RC6 `6`; first-pass blank penalty `0.0`, RC3 retry `1.0` |
| Turn padding | `160` ms PCM zeros before and `80` ms after each turn; per-session `pad_start_ms` / `pad_end_ms` |
| Client-controlled boundaries | `commit` finishes a turn; `close` flushes the tail; server endpointing defaults off |
| Model | Required GGUF. The master YAML uses placeholder `/srv/nemotron/models/nemotron-hi.gguf` |
| Native build | CUDA `13.0.0`; GPU architecture detected by the launcher; NeMo-Speech.cpp ref `feat/per-request-blank-penalty` |
| ITN, Hindi-Punk and transcript payload logs | Off in the master YAML |
| Upload limit | `200` MiB |

## Run and test

From the deployment checkout root:

```bash
python3 deploy.py --check
python3 deploy.py
curl -fsS http://127.0.0.1:9413/ready
python3 tests/test_asr.py --config config.yaml --wav sample.wav --mode all --primary both --require-primary
```

Use `--verbose` to inspect the partial, endpoint, final, and end events. To
isolate one engine, use `--primary rc3` or `--primary rc6` and choose
`--mode stream` or `--mode batch`. With a known recording, assert the
three stages using `--expect-no-itn`, `--expect-itn`, and `--expect-text`.

For manual ASR-only deployment, generate `asr/docker/.env` from the
master YAML and start ASR from the checkout root:

```bash
python3 generate_env.py
docker compose --env-file asr/docker/.env -f asr/docker/docker-compose.yml up -d --build --wait
```

If generation leaves `CUDA_ARCH` empty, run `bash asr/docker/build.sh`
on the GPU host before starting ASR.

## RC6 processes and MPS

One RC6 process decodes its streams one after another, so the number of
streams per process sets the latency. Several processes on one GPU only take
turns without CUDA MPS; with MPS their kernels run together. Measured on
spark-d341 (GB10), ASR final after audio end:

| Setup | Sessions | p95 |
| --- | --- | --- |
| 2 RC6, no MPS (2026-12-17) | 45 | 8.30 s |
| 2 RC6, MPS (2026-12-17) | 45 | 0.58 s |
| 2 RC6, MPS (2026-12-18, 721 clips plus background load) | 60 | 1.28 s |
| 3 RC6, MPS (2026-12-18, same harness) | 60 | 0.80 s |

Batching stays off: with it, concurrent streams change each other's words.
3 processes give the same transcripts as 2.

`deploy.py` adds `docker/docker-compose.mps.yml` when `cuda.mps.enabled` is
true. It starts the daemon as user 1000 (after a short root step that repairs
the directory) with `ipc: host` and a pipe directory
private to the stack (`cuda.mps.dir`, default `/dev/shm/dss-mps`), so other GPU
users are not attached to it. ASR starts first, and nmt-ct2 is recreated
whenever the daemon is new. Check after a deploy:

```bash
docker logs nemotron-orchestrator 2>&1 | grep -E "MPS|all ready"   # MPS on, 3 RC6 instance(s)
curl -fsS http://127.0.0.1:9413/ready                               # "mps": true
docker exec nemotron-mps sh -c 'echo get_server_list | nvidia-cuda-mps-control'
```

`deploy.py` prints how many GPU processes joined the daemon: the RC6
processes plus the orchestrator plus nmt-ct2, so 5 with the defaults.

If the daemon restarts or its server dies, every process attached to it loses
the GPU while the containers still answer their health checks. The ASR and NMT
entrypoints therefore watch the MPS daemon and server they joined and stop their
container on evidence that either changed: a new control pipe (new daemon), the
same daemon listing another server, or a daemon silent for a minute. One slow or
failed query does not stop anything. The restart policy brings them back on the
new server. A container that started without MPS (no daemon within 60 s) runs
without it and restarts to join once the daemon answers.

Measured on spark-d341, 2026-12-29 (3 RC6, MPS):

| Event | What happened | Serving again |
| --- | --- | --- |
| `docker restart nemotron-mps` | both clients saw a new control pipe after 17-20 s and restarted once | NMT 21 s, ASR 35 s |
| daemon frozen 25 s (`docker pause`) | queries timed out; no restart | at once |
| reboot: `/dev/shm/dss-mps` gone, clients started 10 s before the daemon | daemon repaired the directory; clients joined it | about 15 s, MPS on |
| daemon stopped | clients restarted once and ran without MPS | about 2 min (60 s wait for the daemon) |
| daemon started again | clients restarted to join it | 30 s, MPS on |

Transcripts of the creatinine check clips were unchanged after each event.

Each RC6 process holds at most `NEMOTRON_RC6_STATE_SLOTS` streams (64): the
engine keeps every stream's encoder cache in a GPU arena of that many rows,
reserved at startup (about 0.5 GB per process for 64 rows). With the engine
default of 16, the 17th stream on a process failed with "state arena is full",
which the orchestrator reported as `primary stream failed: ConnectionClosedError`.

Measured on spark-d341, 2026-12-29, with bodhan-asr-service sharing the GPU:
720 clips (mean 5.1 s) at real-time pace, ASR final after audio end.

| Setup | Sessions | p95 | max | Failed streams |
| --- | --- | --- | --- | --- |
| 2 RC6, no MPS, 16 slots (release v2) | 40 | 0.30 s | 1.19 s | 14 |
| 2 RC6, no MPS, 16 slots (release v2) | 60 | 1.33 s | 30.2 s | 16 |
| 3 RC6, MPS, 16 slots | 60 | 0.26 s | 1.44 s | 10 |
| 3 RC6, MPS, 64 slots | 60 | 0.22 s | 0.72 s | 0 |
| 3 RC6, MPS, 64 slots | 70 | 0.26 s | 0.62 s | 0 |

Transcripts were identical for all 720 clips between release v2 at 5 sessions
and this setup at 5, 50, 60 and 70 sessions.

## Changes that affect other settings

| Change one setting | Also update or verify |
| --- | --- |
| `asr.port` in the master YAML | The launcher regenerates gateway and bridge ASR URLs. Update external clients, firewall rules, and monitoring. For manual Compose, change `NEMOTRON_SERVER_PORT` and the gateway `NEMOTRON_WS_URL` and bridge `ASR_URL` overrides. |
| Internal orchestrator or RC6 port | Keep Dockerfile environment, container port mapping or RC6 loopback URL, entrypoint readiness probes, and Compose health check aligned. Changing the published host port alone leaves these internal ports intact. |
| `asr.model_dir` or `asr.model` | The launcher resolves the host file under the mount and passes the same GGUF to RC3 and RC6. For manual Compose, update `MODEL_DIR` and `NEMOTRON_RC3_MODEL_PATH` together. |
| `asr.language` | Direct ASR uses it by default. Gateway clients send `lang` and bridge clients can send `session.language`. Check those values, the grammar directory's language, and the translation model's source-language capability. |
| `asr.nemo_speech_repo` / `asr.nemo_speech_ref`, CUDA, or punctuation build flag | Rebuild the ASR image. Publish the native source ref before building. The C++ build and Python ctypes binding must expose compatible APIs. |
| Hindi ITN rules or exported FARs | Export the matching set of FARs and restart ASR so the native runtime reloads them. See [ITN](ITN.md). |
| Hindi-Punk FP16 model or tokenizer | Deploy matching artifacts, update the paths in config, and recreate ASR to load them. See [Hindi-Punk](PUNCTUATION.md). |
| Observability settings | The master YAML applies the payload flag across services. See [trace settings](../common/README.md). |
| `asr.rc6_instances` | Each process holds about 1.7 GB of GPU memory with 64 stream slots, and its own ITN normalizers (`asr.itn.workers`). Re-measure latency at the gateway cap (`gateway.max_active_sessions`); keep processes × `NEMOTRON_RC6_STATE_SLOTS` above it. |
| `cuda.mps.enabled` / `cuda.mps.dir` | Redeploy with `deploy.py`, which also recreates nmt-ct2. The daemon container starts as root, makes the directory sticky and world-writable and gives `pipe/` and `log/` to uid 1000, then runs as uid 1000; so a reboot, which empties `/dev/shm`, needs no manual step. Turning MPS off removes the daemon. |

## Retry blank penalty: 1.0

When the main ASR (RC6, blank penalty 0) returns nothing, RC3 re-decodes the clip
with the retry penalty. The penalty is fixed at **1.0**. It was 1.5 by mistake until 2026-12-15.

Measured on spark-d341 against `reference_hi_vad` for all 6,374 nov14_30 clips (2026-12-15):

| | 1.5 | 1.0 |
|---|---|---|
| Overall WER | 31.80% | 31.58% |
| WER on the 1,366 retried clips | 100.8% | 95.1% |
| Text invented on clips with an empty reference | 129 | 96 |
| Exact matches on retried clips with speech | 86 | 76 |

1.5 recovers a little more speech but invents more text on silence; 1.0 has fewer
errors overall. Main-ASR output is unaffected (200/200 control clips identical).
