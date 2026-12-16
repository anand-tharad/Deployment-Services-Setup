"""Speak once, transcribe on several orchestrators side by side (ASR only, /v1/realtime).

    python asr/scripts/mic_compare.py --ssh
    python asr/scripts/mic_compare.py --target prod=ws://127.0.0.1:9413/v1/realtime --target v2=ws://127.0.0.1:9423/v1/realtime

Enter starts an utterance, Enter stops it, q + Enter quits. See README.md.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import sys
import time
import wave
from pathlib import Path

import websockets

RATE, BLOCK_MS = 16_000, 160
DEFAULT_TARGETS = [
    "prod=ws://127.0.0.1:9413/v1/realtime",
    "v1=ws://127.0.0.1:9433/v1/realtime",
    "v2=ws://127.0.0.1:9423/v1/realtime",
]


def silence(ms: int) -> bytes:
    return bytes(2 * RATE * ms // 1000)


class Stream:
    """One orchestrator session for one utterance."""

    def __init__(self, name: str, url: str, session: dict):
        self.name, self.url, self.session = name, url, session
        self.partial, self.finals, self.error = "", [], ""
        self.ws = None
        self.reader = None
        self.t_close = self.t_final = None

    async def open(self) -> None:
        try:
            self.ws = await websockets.connect(self.url, max_size=None, open_timeout=5)
            await self.ws.send(json.dumps({"type": "session.update", "session": self.session}))
            self.reader = asyncio.create_task(self._read())
        except Exception as e:
            self.error = f"connect failed: {type(e).__name__}: {e}"

    async def _read(self) -> None:
        with contextlib.suppress(websockets.ConnectionClosed):
            async for raw in self.ws:
                ev = json.loads(raw)
                kind = ev.get("type")
                if kind == "partial_transcript":
                    self.partial = ev.get("text") or ""
                elif kind == "final_transcript":
                    self.finals.append(ev)
                    self.partial = ""
                    self.t_final = time.monotonic()
                elif kind == "error":
                    self.error = ev.get("message") or "error"
                elif kind == "session_ended":
                    return

    async def send(self, pcm: bytes) -> None:
        if self.ws is None or self.error:
            return
        try:
            await self.ws.send(pcm)
        except Exception as e:
            self.error = f"send failed: {e}"

    async def close(self, timeout: float) -> None:
        if self.ws is None:
            return
        self.t_close = time.monotonic()
        with contextlib.suppress(Exception):
            await self.ws.send(json.dumps({"type": "close"}))
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.reader, timeout)
        with contextlib.suppress(Exception):
            await self.ws.close()

    def result(self) -> dict:
        text = " ".join((f.get("text") or "").strip() for f in self.finals).strip()
        return {
            "name": self.name,
            "text": text,
            "text_no_itn": " ".join((f.get("text_no_itn") or "").strip() for f in self.finals).strip(),
            "source": ",".join(str(f.get("source")) for f in self.finals),
            "retried": any(f.get("retried") for f in self.finals),
            "final_latency_s": round(self.t_final - self.t_close, 3) if self.t_final and self.t_close else None,
            "error": self.error,
        }


class Live:
    """Redraws one partial line per target in place."""

    def __init__(self, streams: list[Stream]):
        self.streams, self.drawn = streams, 0
        self.width = max(40, shutil.get_terminal_size((120, 20)).columns - 1)
        self.label = max(len(s.name) for s in streams)

    def draw(self, header: str) -> None:
        out = [f"\x1b[{self.drawn}F"] if self.drawn else []
        lines = [header] + [f"{s.name:>{self.label}} | {s.error or s.partial}" for s in self.streams]
        for line in lines:
            if len(line) > self.width:
                line = line[: self.label + 3] + "…" + line[-(self.width - self.label - 4):]
            out.append("\x1b[2K" + line + "\n")
        sys.stdout.write("".join(out))
        sys.stdout.flush()
        self.drawn = len(lines)


async def utterance(args, targets, outdir: Path, n: int) -> bool:
    import sounddevice as sd

    session = {"language": args.lang, "sample_rate": RATE, "endpointing": False}
    streams = [Stream(name, url, session) for name, url in targets]
    await asyncio.gather(*(s.open() for s in streams))
    if args.pad_start_ms:
        await asyncio.gather(*(s.send(silence(args.pad_start_ms)) for s in streams))

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[bytes] = asyncio.Queue()
    recorded = bytearray()

    def callback(indata, frames, time_info, status):
        loop.call_soon_threadsafe(queue.put_nowait, bytes(indata))

    live = Live(streams)
    t0 = time.monotonic()
    stop = asyncio.create_task(asyncio.to_thread(sys.stdin.readline))
    with sd.RawInputStream(samplerate=RATE, channels=1, dtype="int16",
                           blocksize=RATE * BLOCK_MS // 1000, device=args.device, callback=callback):
        while not stop.done():
            try:
                pcm = await asyncio.wait_for(queue.get(), timeout=0.1)
            except asyncio.TimeoutError:
                continue
            recorded.extend(pcm)
            await asyncio.gather(*(s.send(pcm) for s in streams))
            live.draw(f"● recording {time.monotonic() - t0:5.1f}s  (Enter to stop)")
    if args.pad_end_ms:
        await asyncio.gather(*(s.send(silence(args.pad_end_ms)) for s in streams))
    live.draw("◌ finalizing…")
    await asyncio.gather(*(s.close(args.timeout) for s in streams))

    stem = f"utt_{n:03d}_{time.strftime('%H%M%S')}"
    with wave.open(str(outdir / f"{stem}.wav"), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(RATE)
        w.writeframes(bytes(recorded))
    results = [s.result() for s in streams]
    record = {"utterance": stem, "duration_s": round(len(recorded) / (2 * RATE), 2),
              "pad_start_ms": args.pad_start_ms, "pad_end_ms": args.pad_end_ms, "results": results}
    with open(outdir / "results.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")

    sys.stdout.write(f"\x1b[{live.drawn}F\x1b[J")
    print(f"── {stem}  {record['duration_s']}s  (saved {outdir / (stem + '.wav')})")
    texts = {r["text"] for r in results if not r["error"]}
    for r in results:
        tag = f"[{r['source'] or '-'}{' retried' if r['retried'] else ''}"
        tag += f", {r['final_latency_s']}s]" if r["final_latency_s"] is not None else "]"
        body = r["error"] and f"ERROR {r['error']}" or r["text"] or "(blank)"
        print(f"{r['name']:>{live.label}} | {body}   {tag}")
    if len(texts) == 1 and len(results) > 1:
        print(f"{'':>{live.label}}   (all identical)")
    print()
    return True


def open_tunnel(args, targets) -> subprocess.Popen | None:
    if not args.ssh:
        return None
    forwards = []
    for _, url in targets:
        port = url.split("://", 1)[1].split("/", 1)[0].rsplit(":", 1)[1]
        forwards += ["-L", f"{port}:127.0.0.1:{port}"]
    cmd = ["ssh", "-N", "-o", "ExitOnForwardFailure=yes", "-J", args.jump, *forwards, args.host]
    print("tunnel:", " ".join(cmd))
    proc = subprocess.Popen(cmd)
    time.sleep(3)
    if proc.poll() is not None:
        sys.exit("ssh tunnel failed (is a local port already in use?)")
    return proc


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--target", action="append", help="name=ws://host:port/v1/realtime (repeatable)")
    ap.add_argument("--ssh", action="store_true", help="open an ssh tunnel to the targets' ports first")
    ap.add_argument("--jump", default="user1@spark-d341")
    ap.add_argument("--host", default="user1@192.168.10.35")
    ap.add_argument("--lang", default="hi-IN")
    ap.add_argument("--pad-start-ms", type=int, default=0, help="client-side zeros before the mic audio (the orchestrator pads by default)")
    ap.add_argument("--pad-end-ms", type=int, default=0, help="zeros sent after the mic audio")
    ap.add_argument("--device", default=None, help="sounddevice input name or index")
    ap.add_argument("--timeout", type=float, default=30)
    ap.add_argument("--out", type=Path, default=Path("mic_compare_runs"))
    args = ap.parse_args()
    if args.device is not None and args.device.isdigit():
        args.device = int(args.device)
    targets = [t.split("=", 1) for t in (args.target or DEFAULT_TARGETS)]
    if os.name == "nt":
        os.system("")  # enable ANSI escapes in the Windows console

    outdir = args.out / time.strftime("%Y%m%d_%H%M%S")
    outdir.mkdir(parents=True, exist_ok=True)
    tunnel = open_tunnel(args, targets)
    print("targets:", ", ".join(f"{n}={u}" for n, u in targets))
    print(f"pad: start {args.pad_start_ms} ms, end {args.pad_end_ms} ms   saving to {outdir}\n")
    try:
        n = 0
        while True:
            cmd = (await asyncio.to_thread(input, "Enter = start speaking, q = quit > ")).strip().lower()
            if cmd == "q":
                break
            n += 1
            await utterance(args, targets, outdir, n)
    finally:
        if tunnel:
            tunnel.terminate()


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
