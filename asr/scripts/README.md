# asr/scripts

## mic_compare.py

A side-by-side listening test: speak once into the microphone and the same audio is streamed, live, to several ASR orchestrators (`/v1/realtime`, ASR only: no gateway, no NMT). Each orchestrator gets its own WebSocket session, the same `session.update` the gateway sends (`endpointing: false`), and the same PCM16 16 kHz blocks.

```
pip install websockets sounddevice
python asr/scripts/mic_compare.py --ssh
```

- Enter starts an utterance, Enter stops it. While you speak, each target's partial is redrawn on its own line. After the stop, each target's final is printed with its source (`rc6_bp0` / `rc3_bp1`), whether it was retried, and how long the final took after close.
- Default targets: `prod` 9413 (the live orchestrator), `v1` 9433 (`nemotron-orchestrator-v1test`) and `v2` 9423 (`nemotron-orchestrator-v2test`). Use `--target name=ws://…` (repeatable) to change them.
- `--ssh` opens `ssh -N -J user1@spark-d341 -L port:127.0.0.1:port … user1@192.168.10.35`, because the containers listen only on the server's loopback. Without it the script expects the ports to be reachable already.
- `--pad-start-ms` / `--pad-end-ms` (default 0) add client-side zeros. The orchestrator now pads each turn itself (160 / 80 ms; see [STREAM_PADDING.md](../STREAM_PADDING.md)), so use them only against an older, unpadded orchestrator, such as production before this change, to hear what the padding does.
- Each utterance's WAV and a `results.jsonl` line (all targets' text, `text_no_itn`, source, latency) are saved under `mic_compare_runs/<timestamp>/`, so a surprising case can be replayed through the file clients later.

### Caveats

- Live sessions on the same container change each other's output (the engine is deterministic only at concurrency 1). Don't run this while a scoring run is using the test containers. Sending to `prod` adds one session's load to production.
- The mic audio goes through the browser-free sounddevice path at 16 kHz mono. Your OS can still apply its own gain or noise suppression, which the hospital devices may not.

## padding_repro/

Scripts behind [STREAM_PADDING.md](../STREAM_PADDING.md). Usage is in that file's "How to reproduce" section.

| Script | Purpose |
| --- | --- |
| `svc_client.py` | Sends WAVs through `/v1/realtime` the way the gateway does, with optional `--pad-start-ms` / `--pad-end-ms`. Resumable jsonl output. |
| `compare_pads.py` | v1 vs v2 WER per pad setting, against the production non-VAD column, with a paired bootstrap. |
| `rc6_words2.py` | Word timestamps straight from RC6, run inside the container, to see whether tail words fall after the real audio end. |
| `run_nemo_frames.sh` | NeMo frame-level reference. It masks end padding, so it shows which tail words the C++ flush invents. |
