"""Concurrent real-time sessions against the gateway or the ASR service.

Keeps --sessions sessions open at once. Each streams one clip in 100 ms frames
at real-time pace, commits and waits for its final. Clips are measured once
each; while measured clips remain, finished sessions are replaced by
unmeasured background sessions so the load stays constant to the end.

--target gateway (ws://host:9416/v1/asr): latency = audio end to the final with
its translation (end to end); also the queue wait before session.started.
--target asr (ws://host:9413/v1/realtime): latency = audio end to the ASR final.

    python3 gateway/scripts/load_test.py --url ws://127.0.0.1:9416/v1/asr --clips clips/ \\
        --sessions 60 --out run60.jsonl
    python3 gateway/scripts/load_test.py --target asr --url ws://127.0.0.1:9413/v1/realtime \\
        --clips clips.txt --sessions 40 --limit 300

--clips is a folder of 16 kHz mono PCM16 WAVs or a text file with one path per
line. Hindi audio only.
"""

import argparse
import asyncio
import json
import random
import statistics
import sys
import time
import uuid
import wave
from pathlib import Path

import websockets

FRAME = 3200  # 100 ms of 16 kHz PCM16


def load_clips(spec, limit):
    path = Path(spec)
    paths = sorted(path.glob("*.wav")) if path.is_dir() else [Path(line.strip()) for line in path.open() if line.strip()]
    clips = []
    for p in paths[:limit or None]:
        with wave.open(str(p)) as w:
            if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (16000, 1, 2):
                print(f"skip {p}: not 16 kHz mono PCM16", file=sys.stderr)
                continue
            clips.append((p.name, w.readframes(w.getnframes())))
    if not clips:
        raise SystemExit("no usable clips")
    return clips


async def session(args, name, audio):
    row = {"clip": name, "audio_s": round(len(audio) / 32000, 2)}
    began = time.monotonic()
    try:
        async with websockets.connect(args.url, max_size=None, open_timeout=30, ping_interval=None) as socket:
            if args.target == "gateway":
                await socket.send(json.dumps({"type": "session.start", "assessment_id": f"load-{uuid.uuid4().hex[:12]}",
                                              "lang": "hi-IN", "asr_type": "nemotron-streaming", "endpointing": False}))
                event = json.loads(await asyncio.wait_for(socket.recv(), args.queue_wait_s))
                if event.get("type") != "session.started":
                    row.update(error=event.get("code") or event.get("type"), detail=str(event)[:200])
                    return row
                row["queue_wait_s"] = round(time.monotonic() - began, 3)
            final = asyncio.get_running_loop().create_future()

            async def receive():
                async for raw in socket:
                    event = json.loads(raw)
                    if event.get("type") == "error":
                        final.done() or final.set_exception(RuntimeError(event.get("code") or event.get("message")))
                        return
                    if event.get("is_final") or event.get("type") == "final_transcript":
                        final.done() or final.set_result((time.monotonic(), event))
                        return

            receiver = asyncio.create_task(receive())
            start = time.monotonic()
            for i, offset in enumerate(range(0, len(audio), FRAME)):
                await socket.send(audio[offset:offset + FRAME])
                await asyncio.sleep(max(0.0, start + (i + 1) * 0.1 - time.monotonic()))
            audio_end = time.monotonic()
            await socket.send(json.dumps({"type": "commit"}))
            try:
                arrived, event = await asyncio.wait_for(final, args.final_timeout_s)
            finally:
                receiver.cancel()
            row.update(latency_s=round(arrived - audio_end, 3), text=event.get("text", ""),
                       translation=event.get("translation"), translation_status=event.get("translation_status"))
    except asyncio.TimeoutError:
        row["error"] = "timeout"
    except Exception as error:  # noqa: BLE001 - every failure is a result here
        row["error"] = type(error).__name__
        row["detail"] = str(error)[:200]
    return row


def pct(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, round(q * (len(values) - 1)))] if values else None


async def main(args):
    clips = load_clips(args.clips, args.limit)
    todo = list(range(len(clips)))
    rows = []
    out = open(args.out, "w", encoding="utf-8") if args.out else None

    async def worker(index):
        await asyncio.sleep(index * args.ramp_s / max(1, args.sessions))
        while todo:
            clip = todo.pop(0)
            row = await session(args, *clips[clip])
            rows.append(row)
            if out:
                out.write(json.dumps(row, ensure_ascii=False) + "\n")
                out.flush()
            done = len(rows)
            if done % 25 == 0 or done == len(clips):
                print(f"{done}/{len(clips)}", file=sys.stderr, flush=True)
        # Background traffic until every measured clip is in.
        while len(rows) < len(clips):
            await session(args, *random.choice(clips))

    began = time.monotonic()
    await asyncio.gather(*(worker(i) for i in range(args.sessions)))
    ok = [r for r in rows if "latency_s" in r]
    errors = {}
    for r in rows:
        if "error" in r:
            errors[r["error"]] = errors.get(r["error"], 0) + 1
    latencies = [r["latency_s"] for r in ok]
    waits = [r["queue_wait_s"] for r in ok if "queue_wait_s" in r]
    summary = {
        "target": args.target, "sessions": args.sessions, "measured": len(rows), "ok": len(ok), "errors": errors,
        "latency_p50_s": pct(latencies, 0.5), "latency_p95_s": pct(latencies, 0.95),
        "latency_max_s": max(latencies) if latencies else None,
        "over_1s": sum(1 for v in latencies if v > 1.0),
        "empty_finals": sum(1 for r in ok if not r["text"]),
        "translation_status": {s: sum(1 for r in ok if r.get("translation_status") == s)
                               for s in {r.get("translation_status") for r in ok} if s},
        "queue_wait_p95_s": pct(waits, 0.95), "queue_wait_max_s": max(waits) if waits else None,
        "wall_s": round(time.monotonic() - began, 1),
        "mean_audio_s": round(statistics.mean(r["audio_s"] for r in rows), 2),
    }
    print(json.dumps(summary, ensure_ascii=False))
    if out:
        out.write(json.dumps({"summary": summary}, ensure_ascii=False) + "\n")
        out.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", required=True)
    parser.add_argument("--target", choices=("gateway", "asr"), default="gateway")
    parser.add_argument("--clips", required=True, help="folder of WAVs or a file listing them")
    parser.add_argument("--limit", type=int, default=0, help="measure only the first N clips")
    parser.add_argument("--sessions", type=int, default=20, help="sessions open at once")
    parser.add_argument("--ramp-s", type=float, default=10.0, help="spread session starts over this time")
    parser.add_argument("--queue-wait-s", type=float, default=60.0, help="give up waiting for session.started")
    parser.add_argument("--final-timeout-s", type=float, default=45.0)
    parser.add_argument("--out", help="JSONL: one row per measured clip, then the summary")
    asyncio.run(main(parser.parse_args()))
