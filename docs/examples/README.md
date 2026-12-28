# Documentation examples

Every message, response and log line in sections 4 to 7 of the technical
documentation comes from these files, captured from a running stack. Re-capture
them when a message or response changes.

Last capture: 24 December 2026, release v2 stack on spark-d341 (gateway 9416,
ASR 9413, NMT 9414), 3 ITN normalizers per process, GPU shared with
bodhan-asr-service.

## Capture

Hindi audio only: the stack serves Hindi. Use the test stack, never production
traffic on edgexpert.

```bash
# on the server, in a scratch directory
R=~/services/Deployment-Services-Setup
date -u +%FT%TZ > started.txt
python3 capture.py --wav $R/sample.wav \
    --short $R/recording_51323_2026-12-09T07-04-45-115Z.wav --out raw
# prints the gateway request ids; the first is the streaming session
S=$(cat started.txt); ID=<first request id>
for c in gateway nemotron-orchestrator nmt-ct2; do
  docker logs --since "$S" $c 2>&1 | grep -F "$ID" > raw/log_$c.txt
done
docker logs nemotron-orchestrator 2>&1 | head -60 > raw/startup_asr.txt
docker logs nmt-ct2 2>&1 | head -40 > raw/startup_nmt.txt
docker exec nmt-ct2 python3 -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8092/stats').read().decode())" > raw/ct2_stats.json
```

Copy `raw/` here, then on the laptop:

```bash
python docs/examples/format_examples.py
```

## What the formatter does

- Keeps values as returned; indents JSON.
- Cuts the streaming sessions to representative messages (session start, the
  first partial, the first preview, the final, the empty second final) and
  states how many were left out.
- Keeps only the log events the document explains and replaces their
  `payload` by `...`.
- Writes `config_v1.yaml` and `config_v2.yaml` from the release refs with
  `git show`.

## Why these clips

`sample.wav` (32.7 s) is the clip the December measurements used: a staged
recording with an address, a PIN code and symptoms, so it exercises ITN,
punctuation and chunked translation in one turn. The 6.7 s recording is a
short patient sentence for the batch and close examples.
