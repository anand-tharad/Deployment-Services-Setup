# Request observability

This directory contains the shared ASGI tracing middleware. The gateway
generates a request ID before reading the first WebSocket message. It
returns the ID in `X-Request-ID` and `session.started` and forwards it with
the request arrival timestamp. ASR carries it to RC3 and RC6. Gateway and
bridge propagate it to translation, which forwards it to the chosen backend.
The bridge uses the same mechanism when it is the standalone entry point.

| Master YAML setting | Default | What it enables |
| --- | --- | --- |
| `observability.log_payloads` | `false` | Full JSON messages at gateway, ASR, bridge, and translation via `TRACE_LOG_PAYLOADS` |
| `observability.time_itn` | `false` | Native ITN lookup, rewrite, word-remap, and total timings via `NEMO_SPEECH_TIME_ITN` |
| `observability.log_itn_text` | `false` | Native before/after ITN transcripts via `NEMO_SPEECH_LOG_ITN` |

Default transport logs include request and service IDs, timestamps, elapsed
time, event metadata and audio byte/frame counts. Payload logging includes
transcript and translation text. Audio contents are never recorded by this
instrumentation. The ASR final-send record includes `punctuation_stage_ms`
when the adapter runs.

## Log files (dss_logging.py)

Gateway, ASR and translation write the same JSON line format through
`dss_logging.py`. The bridge does not; it keeps the plain transport lines.

- **Fields.** Every line starts with `ts` (IST, `+05:30`), `level`,
  `service`, `event`, `assessment_id`, `assessment_utterance`, `session_id`,
  `utterance_id`, `language`, `request_id` and `t` (audio seconds). A field is
  `null` when unknown.
- **Shared session fields.** The gateway binds `assessment_id`, its own
  `session_id`, `language` and `assessment_utterance`, and sends them to ASR
  and translation as `X-Assessment-ID`, `X-Gateway-Session`, `X-Language`
  and `X-Assessment-Utterance`. A service's own session id is logged as
  `service_session_id`.
- **`assessment_utterance`.** The app opens one session per utterance, so
  `utterance_id` is 1 in almost every session. The gateway counts sessions per
  assessment since it started; entries idle for a day are dropped, and the
  count restarts at 1 after a gateway restart.
- **Two files per process in `LOG_DIR`** (`/app/logs`, mounted from each
  service's `logs/` folder):
  - `<service>-YYYY-MM-DD.jsonl`, the **main** log: session start and end,
    each error message once plus `error_repeated` counts, queue events,
    warnings, and the lines below. Health-check lines (httpx `GET`) and start-up lines stay here;
    per-request lines (httpx `POST`, translation session open and
    disconnect, ASR close on a normal disconnect) go to the trace log only.
  - `<service>-trace-YYYY-MM-DD.jsonl`, the **trace** log: every line,
    including each message sent and received in full. Always on, for looking
    into a single session.
- **Gateway event names say which stream a line is about**, so each can be
  grepped on its own (`grep '"event": "kiosk.'`):

  | Event | Written when | Text fields |
  | --- | --- | --- |
  | `asr.partial` | the Hindi from ASR changes | `text` |
  | `asr.no_change` | after a stretch with no new Hindi (`from_t`, `to_t`, `partials`) | `text` |
  | `nmt.partial` | the English from translation changes | `translation` |
  | `kiosk.partial` | the kiosk gets a new Hindi or English | `text`, `translation` |
  | `kiosk.final` | the final goes to the kiosk, one per utterance | `text`, `raw_text`, `translation`, `translation_status`, ASR source, `translation_ms` |

  `t` on `nmt.partial` and `kiosk.partial` is the audio time of the latest
  ASR partial. `session.end` counts each kind. ASR logs `session.start`,
  `final`, `error`, `session.end`; translation logs `nmt.session_started`,
  `nmt.final`, `nmt.error`.
- **Rotation.** When the IST day changes, the previous day's file is gzipped
  (`.jsonl.gz`); files left from before a restart are gzipped at start-up.
  Nothing is ever deleted. If a `.gz` for that day already exists, the new
  lines are appended as a second gzip member (`zcat` reads both).
- **Console.** `docker logs` shows the main lines, plus the engine's own
  stderr lines (RC6, native ITN), which are unchanged.
- **Failure.** If `LOG_DIR` is not writable, the service logs to the console
  only. If a write fails later, that file stops and the service keeps running.
- **Messages to the app are not changed** by any of this, including repeated
  errors, which are only deduplicated in the log.

```bash
zcat logs/gateway-2026-12-29.jsonl.gz | grep '"assessment_id": "53185"'
grep '"event": "kiosk.' logs/gateway-$(date +%F).jsonl   # what the kiosk received
```

## Test and follow a request

```bash
python3 -m unittest discover -s common -p test_asr_observability.py
python3 tests/test_gateway.py --config config.yaml --wav sample.wav --verbose

docker logs gateway 2>&1 | grep -F "$REQUEST_ID"
docker logs nemotron-orchestrator 2>&1 | grep -F "$REQUEST_ID"
docker logs nmt-onnx 2>&1 | grep -F "$REQUEST_ID"
```

Copy the request ID from the gateway's `session.started` response. Use
`nmt-vllm` for the vLLM profile or `bridge` for a standalone bridge session.

## When settings change

- Change logging flags in `config.yaml` and rerun `python3 deploy.py --no-build`
  to apply runtime environment changes to existing images. With manual
  Compose, set the matching flag in each service's dotenv file and recreate
  those containers.
- Changes to request ID headers must be coordinated across gateway, bridge,
  ASR, and translation. Preserve `X-Request-ID` and `X-Request-Received-At`
  on internal hops when changing routing or adding a proxy.
- The gateway, bridge, and translation Dockerfiles get this module through
  the shared Compose build context. Rebuild their images when changing it.
  For direct Python launches, include `common/` in `PYTHONPATH`.
