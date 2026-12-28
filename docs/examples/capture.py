"""Capture real requests and responses for the documentation from a running stack.

    python3 docs/examples/capture.py --wav sample.wav --short short.wav --out docs/examples/raw
    then: bash docs/examples/capture_logs.sh <request ids printed at the end>
    then: python docs/examples/format_examples.py

Hindi only. Streams at real-time pace (100 ms frames), like a client.
Writes one file per exchange into --out; every message is kept as received,
with "t" = seconds since the first audio frame (streaming) added by this script.
"""
import argparse
import asyncio
import json
import time
import urllib.request
import uuid
import wave
from pathlib import Path

import websockets

FRAME_S = 0.1


def pcm(path):
    with wave.open(str(path)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2), path
        return w.readframes(w.getnframes())


def frames(data):
    step = int(16000 * 2 * FRAME_S)
    return [data[i:i + step] for i in range(0, len(data), step)]


def http(url, body=None, files=None):
    headers = {}
    if files:
        boundary = uuid.uuid4().hex
        name, fname, blob = files
        data = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{fname}\"\r\n"
                "Content-Type: audio/wav\r\n\r\n").encode() + blob + f"\r\n--{boundary}--\r\n".encode()
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    elif body is not None:
        data = json.dumps(body, ensure_ascii=False).encode()
        headers["Content-Type"] = "application/json"
    else:
        data = None
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


async def stream(url, opening, chunks, end_msgs, done, pace=True, linger=15.0, after=()):
    """Send opening JSON (if any), audio chunks, then end_msgs; collect every message."""
    log = []
    async with websockets.connect(url, max_size=None, ping_interval=None) as ws:
        t0 = None

        async def reader():
            try:
                async for raw in ws:
                    now = time.monotonic()
                    msg = json.loads(raw)
                    log.append({"t": None if t0 is None else round(now - t0, 3), "msg": msg})
                    if done(msg):
                        return
            except websockets.ConnectionClosed:
                return

        if opening is not None:
            await ws.send(json.dumps(opening, ensure_ascii=False))
            first = json.loads(await ws.recv())
            log.append({"t": None, "msg": first})
            if first.get("type") == "error":
                return log, None
        task = asyncio.create_task(reader())
        t0 = time.monotonic()
        for i, c in enumerate(chunks):
            await ws.send(c)
            if pace:
                await asyncio.sleep(max(0.0, t0 + (i + 1) * FRAME_S - time.monotonic()))
        audio_end = round(time.monotonic() - t0, 3)
        for m in end_msgs:
            await ws.send(json.dumps(m))
        try:
            await asyncio.wait_for(task, linger + 60)
        except asyncio.TimeoutError:
            task.cancel()
        for m in after:
            await ws.send(json.dumps(m))
        # Drain whatever follows (session end, close).
        try:
            while True:
                raw = await asyncio.wait_for(ws.recv(), linger)
                log.append({"t": round(time.monotonic() - t0, 3), "msg": json.loads(raw)})
        except (asyncio.TimeoutError, websockets.ConnectionClosed):
            pass
        return log, audio_end


def save(out, name, obj):
    (out / name).write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--gateway", type=int, default=9416)
    ap.add_argument("--asr", type=int, default=9413)
    ap.add_argument("--nmt", type=int, default=9414)
    ap.add_argument("--wav", required=True)
    ap.add_argument("--short", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    H = a.host
    long_pcm, short_pcm = pcm(a.wav), pcm(a.short)

    for name, url in [("gw_healthz", f"http://{H}:{a.gateway}/healthz"),
                      ("gw_readyz", f"http://{H}:{a.gateway}/readyz"),
                      ("asr_health", f"http://{H}:{a.asr}/health"),
                      ("asr_ready", f"http://{H}:{a.asr}/ready"),
                      ("nmt_health", f"http://{H}:{a.nmt}/health")]:
        code, body = http(url)
        save(out, name + ".json", {"status": code, "body": body})

    short_blob = Path(a.short).read_bytes()
    code, body = http(f"http://{H}:{a.asr}/transcribe", files=("audio", Path(a.short).name, short_blob))
    save(out, "asr_transcribe.json", {"status": code, "body": body})
    code, body = http(f"http://{H}:{a.asr}/transcribe?diagnostics=1", files=("audio", Path(a.short).name, short_blob))
    save(out, "asr_transcribe_diag.json", {"status": code, "body": body})

    # Gateway, streaming: one turn, commit, then close.
    start = {"type": "session.start", "assessment_id": "doc-example-1", "lang": "hi-IN",
             "asr_type": "nemotron-streaming"}
    log, end = await stream(f"ws://{H}:{a.gateway}/v1/asr", start, frames(long_pcm),
                            [{"type": "commit"}], lambda m: m.get("is_final") is True,
                            linger=5.0, after=[{"type": "close"}])
    save(out, "gw_stream.json", {"wav": Path(a.wav).name, "audio_end_t": end, "messages": log})

    final = next((x["msg"] for x in log if x["msg"].get("is_final")), {})
    hindi = final.get("text", "")

    # Gateway, streaming, ended with close instead of commit.
    start2 = dict(start, assessment_id="doc-example-2")
    logc, endc = await stream(f"ws://{H}:{a.gateway}/v1/asr", start2, frames(short_pcm),
                              [{"type": "close"}], lambda m: False, linger=8.0)
    save(out, "gw_stream_close.json", {"wav": Path(a.short).name, "audio_end_t": endc, "messages": logc})

    # Gateway, batch.
    start3 = {"type": "session.start", "assessment_id": "doc-example-3", "lang": "hi-IN", "asr_type": "nemotron-batch"}
    logb, endb = await stream(f"ws://{H}:{a.gateway}/v1/asr", start3, frames(short_pcm),
                              [{"type": "commit"}], lambda m: m.get("is_final") is True, pace=False)
    save(out, "gw_batch.json", {"wav": Path(a.short).name, "audio_end_t": endb, "messages": logb})

    # Gateway, protocol error: commit before session.start.
    async with websockets.connect(f"ws://{H}:{a.gateway}/v1/asr", ping_interval=None) as ws:
        await ws.send(json.dumps({"type": "commit"}))
        save(out, "gw_error_protocol.json", json.loads(await ws.recv()))

    # ASR realtime directly (what the gateway sees).
    logr, endr = await stream(f"ws://{H}:{a.asr}/v1/realtime", None, frames(long_pcm),
                              [{"type": "commit"}, {"type": "close"}],
                              lambda m: m.get("type") == "session_ended", linger=5.0)
    save(out, "asr_stream.json", {"wav": Path(a.wav).name, "audio_end_t": endr, "messages": logr})

    # NMT one-shot, on the Hindi final from the gateway run.
    code, body = http(f"http://{H}:{a.nmt}/v1/translate", body={"text": hindi})
    save(out, "nmt_translate.json", {"status": code, "request": {"text": hindi}, "body": body})
    code, body = http(f"http://{H}:{a.nmt}/v1/translate", body={"text": ""})
    save(out, "nmt_translate_400.json", {"status": code, "body": body})

    ids = [x["msg"].get("request_id") for lg in (log, logc, logb) for x in lg if x["msg"].get("type") == "session.started"]
    print("request ids:", " ".join(i for i in ids if i))


if __name__ == "__main__":
    asyncio.run(main())
