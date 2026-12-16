"""Query RC6 directly (inside the container) with word timestamps, one stream at a time.
python3 rc6_words2.py <wav_dir> <unused> <start_pad_ms> [rc6_port] [end_pad_ms]   (run inside the ASR container)"""
import asyncio, glob, json, os, sys, wave
import websockets

WAVS, OUT, PAD, EPAD = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[5]) if len(sys.argv) > 5 else 0
URL = f"ws://127.0.0.1:{sys.argv[4] if len(sys.argv) > 4 else 8082}/v1/audio/transcriptions/realtime"
FRAME = 16000 * 2 * 160 // 1000


async def one(path):
    with wave.open(path) as w:
        pcm = bytes(2 * 16 * PAD) + w.readframes(w.getnframes()) + bytes(2 * 16 * EPAD); dur = w.getnframes() / 16000
    async with websockets.connect(URL, max_size=None) as ws:
        await ws.send(json.dumps({"type": "session.update", "session": {
            "sample_rate": 16000, "language": "hi-IN", "word_timestamps": True}}))
        for i in range(0, len(pcm), FRAME):
            await ws.send(pcm[i:i + FRAME])
        await ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
        final = None
        async for msg in ws:
            ev = json.loads(msg)
            if ev.get("type", "").endswith(".completed"):
                final = ev
            if ev.get("type") in ("input_audio_buffer.committed", "error"):
                break
    return {"file": os.path.basename(path), "pad_ms": PAD, "end_pad_ms": EPAD, "audio_end_s": round(PAD / 1000 + dur, 3),
            "transcript": (final or {}).get("transcript", ""), "words": (final or {}).get("words", [])}


async def main():
    for p in sorted(glob.glob(os.path.join(WAVS, "*.wav"))):
        print(json.dumps(await one(p), ensure_ascii=True), flush=True)


asyncio.run(main())
