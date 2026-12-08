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
