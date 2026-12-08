# Standalone ASR and translation bridge

The bridge is an optional WebSocket service for development and standalone
clients. It forwards PCM16 audio to ASR, relays transcript events, and
forwards transcript events to translation. Clients can request relayed events,
combined utterance events, or both. Production gateway requests use their
own direct ASR and translation connections.

## Defaults

| Setting | Default |
| --- | --- |
| Enabled in master YAML | `false` |
| Endpoint | Host `9415` → container `8200`, WebSocket `/v1/realtime` |
| Upstreams in Compose | ASR `ws://host.docker.internal:9413/v1/realtime`; translation `ws://host.docker.internal:9414/v1/translation` |
| Session | `hi-IN` and `16000` Hz PCM16; server endpointing off |
| Target language | `eng_Latn` unless the client sets `session.target_language` |
| Output mode | `events`; `session.output` supports `events`, `combined`, and `both` |
| Degraded mode | Continue ASR if translation is unavailable |
| Translation connection / drain | `5 s` connect timeout; `1080 s` drain timeout |
| Request payload logs | Off |

## Run and test

Set `bridge.enabled: true` in `config.yaml`. Run from the repository root:

```bash
python3 deploy.py
curl -fsS http://127.0.0.1:9415/health
python3 tests/test_bridge.py --config config.yaml --wav sample.wav --verbose
```

The smoke test requests `both` and checks the relayed ASR final, relayed
translation final, and combined final. `/health` checks the bridge process.
The smoke test also checks the upstreams.

For manual deployment with existing upstreams, run `python3 generate_env.py`
from the checkout root to derive the URLs in `bridge/docker/.env`, then run
`docker compose --env-file bridge/docker/.env -f bridge/docker/docker-compose.yml up -d --build`.

## Changes that affect other settings

| Change | Also update or verify |
| --- | --- |
| `bridge.port` | Update bridge clients and health probes that use the published port. The gateway's entry point and upstream routes are independent. |
| ASR or translation published port | The master launcher derives both URLs. For manual Compose set `ASR_URL` or `TRANSLATION_URL` in the bridge dotenv file. |
| Moving upstreams to another host | Use explicit upstream URLs for manual Compose, or set the shared `host_gateway_address` if both services are reachable at that address. Verify from the bridge container. |
| Source or target language | Pass `session.language` and `session.target_language` from the bridge client. Set the test's `--language`/`--target-language` to match. The master `gateway.target_language` does not change the bridge server's default. |
| Output mode or timing | Update clients to consume the selected event shape. After changing translation latency limits, check `TRANSLATE_ORCHESTRATOR_DRAIN_TIMEOUT_S` and `TRANSLATE_ORCHESTRATOR_COMBINED_FINAL_TIMEOUT_S` on the bridge. |
| Trace payload logging | Set `observability.log_payloads` in the master YAML or `TRACE_LOG_PAYLOADS=1` in the bridge container. See [observability](../common/README.md). |
