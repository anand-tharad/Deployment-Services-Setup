"""Test the gateway's session cap and queue against a running gateway.

Reads the cap, queue length and queue timeout from /readyz, fills every slot
with idle sessions, then checks that:
  - sessions over the cap wait instead of being rejected, and keep their audio;
  - one more than the queue holds gets server_busy at once;
  - a freed slot goes to the first queued session, whose final matches a
    session that never waited;
  - a session still queued after the timeout gets server_busy.

Use a gateway started with a small cap, e.g. GATEWAY_MAX_ACTIVE_SESSIONS=2,
GATEWAY_MAX_QUEUED_SESSIONS=2, GATEWAY_QUEUE_TIMEOUT_S=8. Hindi audio only.

    python3 tests/test_gateway_queue.py --url http://127.0.0.1:9426 --wav sample.wav
"""

import argparse
import asyncio
import json
import time
import urllib.request
import uuid
import wave

import websockets

FRAME = 3200  # 100 ms of 16 kHz PCM16


def pcm(path):
    with wave.open(path) as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (16000, 1, 2):
            raise SystemExit("need a 16 kHz mono PCM16 WAV")
        return w.readframes(w.getnframes())


async def open_session(ws_url):
    socket = await websockets.connect(ws_url, max_size=None)
    await socket.send(json.dumps({"type": "session.start", "assessment_id": f"queue-{uuid.uuid4().hex[:12]}",
                                  "lang": "hi-IN", "asr_type": "nemotron-streaming", "endpointing": False}))
    return socket


async def next_event(socket, timeout):
    return json.loads(await asyncio.wait_for(socket.recv(), timeout))


async def stream_and_final(socket, audio, timeout=60):
    """Send audio paced in real time, commit, and return the final text."""
    for i in range(0, len(audio), FRAME):
        await socket.send(audio[i:i + FRAME])
        await asyncio.sleep(0.1)
    await socket.send(json.dumps({"type": "commit"}))
    while True:
        event = await next_event(socket, timeout)
        if event.get("type") == "error":
            raise RuntimeError(event)
        if event.get("is_final"):
            return event.get("text", "")


async def main(args):
    base = args.url.rstrip("/")
    ws_url = base.replace("http", "ws", 1) + "/v1/asr"
    sessions = json.load(urllib.request.urlopen(base + "/readyz", timeout=10))["sessions"]
    cap, queue, timeout = sessions["max_active"], sessions["max_queued"], sessions["queue_timeout_s"]
    if not cap or not queue:
        raise SystemExit(f"gateway needs a cap and a queue: {sessions}")
    if sessions["active"] or sessions["queued"]:
        raise SystemExit(f"gateway is not idle: {sessions}")
    audio = pcm(args.wav)
    results = []

    def check(name, ok, detail=""):
        results.append(ok)
        print(f"{'PASS' if ok else 'FAIL'}  {name}{'  ' + detail if detail else ''}", flush=True)

    reference_socket = await open_session(ws_url)
    assert (await next_event(reference_socket, 10))["type"] == "session.started"
    reference = await stream_and_final(reference_socket, audio)
    await reference_socket.close()
    check("reference session", bool(reference), reference[:80])

    holders = []
    for _ in range(cap):
        socket = await open_session(ws_url)
        assert (await next_event(socket, 10))["type"] == "session.started"
        holders.append(socket)

    queued = [await open_session(ws_url) for _ in range(queue)]
    first = queued[0]
    # The first queued session sends all its audio and commits while waiting, as a
    # client that does not wait for session.started would; the gateway must keep it.
    for i in range(0, len(audio), FRAME):
        await first.send(audio[i:i + FRAME])
    await first.send(json.dumps({"type": "commit"}))
    try:
        early = await next_event(queued[-1], 1.0)
        check("over the cap: session waits", False, f"got {early}")
    except asyncio.TimeoutError:
        check("over the cap: session waits", True)

    state = json.load(urllib.request.urlopen(base + "/readyz", timeout=10))["sessions"]
    check("readyz counts", state["active"] == cap and state["queued"] == queue, json.dumps(state))

    extra = await open_session(ws_url)
    began = time.monotonic()
    event = await next_event(extra, 5)
    check("queue full: server_busy at once", event.get("code") == "server_busy" and time.monotonic() - began < 2,
          json.dumps(event))
    await extra.close()

    await holders.pop(0).close()
    began = time.monotonic()
    event = await next_event(first, 10)
    check("freed slot goes to the first queued session", event.get("type") == "session.started",
          f"{json.dumps(event)} after {time.monotonic() - began:.2f} s")
    while True:
        event = await next_event(first, 60)
        if event.get("is_final"):
            break
    check("queued audio kept: same final as the reference", event.get("text") == reference, event.get("text", "")[:80])
    await first.close()

    if len(queued) > 1:
        last = queued[-1]
        began = time.monotonic()
        # The slot freed by `first` went to queued[1]; the last one keeps waiting when queue > 2.
        event = None
        try:
            while True:
                event = await next_event(last, timeout + 5)
                if event.get("type") in ("error", "session.started"):
                    break
        except asyncio.TimeoutError:
            pass
        waited = time.monotonic() - began
        if len(queued) > 2:
            check("still queued after the timeout: server_busy",
                  bool(event) and event.get("code") == "server_busy", f"after {waited:.1f} s")
        else:
            check("second queued session admitted", bool(event) and event.get("type") == "session.started")
    for socket in holders + queued[1:]:
        await socket.close()
    await asyncio.sleep(1)
    state = json.load(urllib.request.urlopen(base + "/readyz", timeout=10))["sessions"]
    check("all slots released", state["active"] == 0 and state["queued"] == 0, json.dumps(state))
    raise SystemExit(0 if all(results) else 1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", required=True, help="gateway HTTP base, e.g. http://127.0.0.1:9416")
    parser.add_argument("--wav", required=True, help="16 kHz mono PCM16 Hindi speech")
    asyncio.run(main(parser.parse_args()))
