"""Send each wav through the deployment's /v1/realtime WebSocket exactly like the
gateway/test client does (session.update, 160 ms PCM16 frames, close) and record the final.

python svc_client.py --paths paths.txt --url ws://127.0.0.1:9423/v1/realtime --out out.jsonl [--pace] [--concurrency 4]
Resumable: paths already in --out are skipped.
"""
import argparse, asyncio, json, os, time, wave
import aiohttp

FRAME = 16000 * 2 * 160 // 1000
PAD = [0, 0]  # ms of padding before / after the clip
PAD_KIND = ["zero", -70.0]  # zero | white | pink, and the noise level in dBFS
DITHER = [0.0]  # Gaussian dither std in int16 LSB added to the clip itself
FIRST = 0  # bytes in the first packet (0 = same as FRAME)


def pcm(path):
    with wave.open(path) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2), path
        return w.readframes(w.getnframes())


def noise(ms, rng):
    import numpy as np
    n = 16 * ms
    if n == 0 or PAD_KIND[0] == "zero":
        return bytes(2 * n)
    x = rng.standard_normal(n)
    if PAD_KIND[0] == "pink":  # 1/f power: shape white noise in the frequency domain
        f = np.fft.rfftfreq(n)
        f[0] = f[1]
        x = np.fft.irfft(np.fft.rfft(x) / np.sqrt(f), n)
    x *= 32768 * 10 ** (PAD_KIND[1] / 20) / np.sqrt(np.mean(x * x))
    return np.clip(np.round(x), -32768, 32767).astype("<i2").tobytes()


def audio(path):
    import numpy as np, zlib
    rng = np.random.default_rng(zlib.crc32(path.encode()))  # same noise per clip in every run
    clip = pcm(path)
    if DITHER[0]:
        s = np.frombuffer(clip, "<i2").astype(np.float64) + rng.standard_normal(len(clip) // 2) * DITHER[0]
        clip = np.clip(np.round(s), -32768, 32767).astype("<i2").tobytes()
    return noise(PAD[0], rng) + clip + noise(PAD[1], rng)


async def one(session, url, path, pace, timeout, extra=None):
    data = audio(path)
    finals, events, partials, t0 = [], [], [], time.monotonic()
    async with session.ws_connect(url, timeout=aiohttp.ClientWSTimeout(ws_close=timeout), max_msg_size=0) as ws:
        await ws.send_json({"type": "session.update", "session": {
            "language": "hi-IN", "sample_rate": 16000, "endpointing": False, **(extra or {})}})

        async def reader():
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue
                ev = json.loads(msg.data)
                events.append(ev.get("type"))
                if ev.get("type") == "partial_transcript":
                    partials.append(ev.get("text") or "")
                if ev.get("type") == "final_transcript":
                    finals.append(ev)
                if ev.get("type") == "error":
                    finals.append(ev)

        rd = asyncio.create_task(reader())
        bounds = [0] + list(range(FIRST, len(data), FRAME)) if FIRST else list(range(0, len(data), FRAME))
        for k, i in enumerate(bounds):
            chunk = data[i:(bounds[k + 1] if k + 1 < len(bounds) else len(data))]
            await ws.send_bytes(chunk)
            if pace:
                await asyncio.sleep(len(chunk) / 32000)
        await ws.send_json({"type": "close"})
        try:
            await asyncio.wait_for(rd, timeout)
        except asyncio.TimeoutError:
            rd.cancel()
            events.append("client_timeout")
    ok = [f for f in finals if f.get("type") == "final_transcript"]
    return {
        "audio_filepath": path,
        "text": " ".join((f.get("text") or "").strip() for f in ok).strip(),
        "text_no_itn": " ".join((f.get("text_no_itn") or "").strip() for f in ok).strip(),
        "source": ",".join(str(f.get("source")) for f in ok),
        "retried": any(f.get("retried") for f in ok),
        "n_finals": len(ok),
        "errors": [f.get("message") for f in finals if f.get("type") == "error"],
        "events": events[-6:],
        "partials": partials,
        "attempts": [f.get("attempts") for f in ok],
        "elapsed_s": round(time.monotonic() - t0, 3),
    }


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--paths", required=True)
    ap.add_argument("--url", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--pace", action="store_true")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--timeout", type=float, default=120)
    ap.add_argument("--pad-start-ms", type=int, default=0)
    ap.add_argument("--pad-end-ms", type=int, default=0)
    ap.add_argument("--pad-kind", choices=["zero", "white", "pink"], default="zero")
    ap.add_argument("--pad-db", type=float, default=-70.0, help="noise pad level, dBFS RMS")
    ap.add_argument("--dither-lsb", type=float, default=0.0, help="Gaussian dither on the clip, int16 LSB std")
    ap.add_argument("--first-packet-ms", type=int, default=0)
    ap.add_argument("--packet-ms", type=int, default=160)
    ap.add_argument("--session", default="{}", help="JSON merged into session.update")
    a = ap.parse_args()
    PAD[0], PAD[1] = a.pad_start_ms, a.pad_end_ms
    PAD_KIND[0], PAD_KIND[1], DITHER[0] = a.pad_kind, a.pad_db, a.dither_lsb
    global FIRST, FRAME
    FIRST = 32 * a.first_packet_ms
    FRAME = 32 * a.packet_ms
    paths = [l.strip() for l in open(a.paths) if l.strip()]
    done = set()
    if os.path.exists(a.out):
        done = {json.loads(l)["audio_filepath"] for l in open(a.out, encoding="utf-8")}
    todo = [p for p in paths if p not in done]
    print(f"{len(paths)} paths, {len(done)} done, {len(todo)} to go", flush=True)
    q = asyncio.Queue()
    for p in todo:
        q.put_nowait(p)
    out = open(a.out, "a", encoding="utf-8")
    n = 0

    async def worker(session):
        nonlocal n
        while not q.empty():
            p = q.get_nowait()
            for attempt in range(3):
                try:
                    r = await one(session, a.url, p, a.pace, a.timeout, json.loads(a.session))
                    break
                except Exception as e:
                    r = {"audio_filepath": p, "text": "", "error": f"{type(e).__name__}: {e}", "attempt": attempt}
                    await asyncio.sleep(2)
            out.write(json.dumps(r, ensure_ascii=False) + "\n"); out.flush()
            n += 1
            if n % 200 == 0:
                print(f"{n}/{len(todo)} {time.strftime('%H:%M:%S')}", flush=True)

    async with aiohttp.ClientSession() as session:
        await asyncio.gather(*(worker(session) for _ in range(a.concurrency)))
    print("finished", n, flush=True)


if __name__ == "__main__":
    asyncio.run(main())
