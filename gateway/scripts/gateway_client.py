"""Send an audio file or microphone audio to the hospital ASR gateway.

Run from the deployment root after starting the gateway:

    python3 gateway/scripts/gateway_client.py --file Hindi.wav --type nemotron-streaming --url ws://127.0.0.1:9416/v1/asr
    python3 gateway/scripts/gateway_client.py --file recording.mp3 --type nemotron-batch --url ws://127.0.0.1:9416/v1/asr
    python3 gateway/scripts/gateway_client.py --mic --type nemotron-streaming --url ws://127.0.0.1:9416/v1/asr

File mode requires ffmpeg. Microphone mode requires sounddevice.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import websockets


async def receive_events(socket, final: asyncio.Event) -> None:
    """Print every gateway event; final is set only by an authoritative result."""
    try:
        async for raw in socket:
            event = json.loads(raw)
            print(json.dumps(event, ensure_ascii=False), flush=True)
            if event.get("type") == "error":
                final.set()
                raise RuntimeError(event.get("message", "gateway error"))
            if event.get("is_final") is True:
                final.set()
    except websockets.ConnectionClosed:
        final.set()


def pcm_from_file(path: Path) -> bytes:
    """Decode any ffmpeg-supported audio file to the gateway's PCM contract."""
    if not path.is_file():
        raise ValueError(f"audio file does not exist: {path}")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        # A WAV already in the gateway's format needs no decoder.
        import wave
        try:
            with wave.open(str(path)) as w:
                if (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16_000, 1, 2):
                    return w.readframes(w.getnframes())
        except (wave.Error, EOFError):
            pass
        raise RuntimeError("ffmpeg is required for this file (only 16 kHz mono 16-bit WAV works without it)")
    completed = subprocess.run(
        [
            ffmpeg, "-v", "error", "-nostdin", "-i", str(path),
            "-f", "s16le", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1", "pipe:1",
        ],
        check=False,
        capture_output=True,
    )
    if completed.returncode:
        raise RuntimeError("ffmpeg could not decode the input: " + completed.stderr.decode(errors="replace"))
    if not completed.stdout:
        raise RuntimeError("decoded audio is empty")
    return completed.stdout


async def send_pcm(socket, pcm: bytes, asr_type: str, chunk_ms: int) -> None:
    bytes_per_chunk = 16_000 * 2 * chunk_ms // 1_000
    for offset in range(0, len(pcm), bytes_per_chunk):
        started = time.monotonic()
        await socket.send(pcm[offset : offset + bytes_per_chunk])
        # Pacing gives streaming ASR time to issue meaningful partials. Batch
        # mode sends as fast as the WebSocket accepts data.
        if asr_type == "nemotron-streaming":
            await asyncio.sleep(max(0, chunk_ms / 1_000 - (time.monotonic() - started)))


async def send_microphone(socket, asr_type: str, chunk_ms: int, save_wav=None) -> None:
    try:
        import sounddevice as sd
    except ImportError as error:
        raise RuntimeError("microphone mode needs: python -m pip install sounddevice") from error
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[bytes] = asyncio.Queue()

    def callback(indata, frames, time_info, status) -> None:
        if status:
            print(f"microphone warning: {status}", file=sys.stderr)
        loop.call_soon_threadsafe(queue.put_nowait, bytes(indata))

    print("Listening. Press Enter to commit this utterance.", file=sys.stderr)
    with sd.RawInputStream(
        samplerate=16_000,
        channels=1,
        dtype="int16",
        blocksize=16_000 * chunk_ms // 1_000,
        callback=callback,
    ):
        stop = asyncio.create_task(asyncio.to_thread(input))
        sent = bytearray()
        while not stop.done():
            try:
                pcm = await asyncio.wait_for(queue.get(), timeout=0.1)
            except asyncio.TimeoutError:
                continue
            await socket.send(pcm)
            sent += pcm
        await stop
    if save_wav:  # exactly what was sent, to replay with --file
        import wave
        with wave.open(str(save_wav), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(16_000)
            out.writeframes(bytes(sent))
        print(f"saved {len(sent) / 32_000:.1f}s of microphone audio to {save_wav}", file=sys.stderr)


async def run(args: argparse.Namespace) -> None:
    async with websockets.connect(args.url, max_size=None) as socket:
        await socket.send(json.dumps({
            "type": "session.start",
            "assessment_id": args.assessment_id,
            "lang": args.lang,
            "asr_type": args.asr_type,
            "endpointing": args.endpointing,
        }))
        started = json.loads(await socket.recv())
        if started.get("type") != "session.started":
            raise RuntimeError("gateway did not accept the session: " + repr(started))
        print(json.dumps(started, ensure_ascii=False), flush=True)

        final = asyncio.Event()
        receiver = asyncio.create_task(receive_events(socket, final))
        try:
            if args.file:
                await send_pcm(socket, pcm_from_file(args.file), args.asr_type, args.chunk_ms)
            else:
                await send_microphone(socket, args.asr_type, args.chunk_ms, args.save_wav)
            await socket.send(json.dumps({"type": "commit"}))
            await asyncio.wait_for(final.wait(), timeout=args.timeout)
        finally:
            receiver.cancel()
            with __import__("contextlib").suppress(asyncio.CancelledError):
                await receiver


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Audio-file and microphone client for gateway :5020")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--file", type=Path, help="any ffmpeg-readable audio file")
    source.add_argument("--mic", action="store_true", help="record until Enter is pressed")
    parser.add_argument("--url", default="ws://127.0.0.1:5020/v1/asr")
    parser.add_argument("--assessment-id", default="DEMO-ASSESSMENT-001")
    parser.add_argument("--lang", default="hi-IN")
    parser.add_argument(
        "--type", dest="asr_type",
        choices=("nemotron-streaming", "nemotron-batch", "bodhan-batch", "hi-batch"),
        default="nemotron-streaming",
    )
    parser.add_argument("--endpointing", action="store_true", help="also commit on detected silence")
    parser.add_argument("--chunk-ms", type=int, default=200)
    parser.add_argument("--save-wav", type=Path, help="with --mic: also write the audio sent to this WAV")
    parser.add_argument("--timeout", type=float, default=600.0)
    return parser.parse_args()


if __name__ == "__main__":
    try:
        asyncio.run(run(parse_args()))
    except KeyboardInterrupt:
        print("cancelled", file=sys.stderr)
    except Exception as error:
        print("client error:", error, file=sys.stderr)
        raise SystemExit(1)
