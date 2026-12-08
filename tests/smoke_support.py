"""Shared transport helpers for the standalone module smoke tests.

Import this module from the scripts in tests/. It has no standalone
command. Run the individual scripts listed in tests/README.md from the
repository root. WebSocket tests require the websockets package.
"""

import argparse
import asyncio
import contextlib
import json
import sys
import tempfile
import time
import uuid
import wave
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PORTS = {"asr": 9413, "translation": 9414, "bridge": 9415, "gateway": 9416}


def deployment_config(path):
    if not path:
        return {}
    sys.path.insert(0, str(ROOT))
    from deploy import compose_args, output

    with tempfile.TemporaryDirectory(prefix="nemotron-smoke-") as directory:
        env_file = Path(directory) / "empty.env"
        env_file.touch()
        command = compose_args(Path(path).resolve(), env_file)
        return json.loads(output([*command, "config", "--format", "json"]))["x-deployment"]


def service_parser(service, *, audio=False, usage_notes=None):
    parser = argparse.ArgumentParser(
        description=usage_notes or f"Smoke-test the {service} service independently",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--config", type=Path, help="read port and language from deployment config.yaml")
    parser.add_argument("--base-url", help=f"default: http://127.0.0.1:{DEFAULT_PORTS[service]}")
    parser.add_argument("--timeout", type=float, default=90)
    parser.add_argument("--verbose", action="store_true", help="print complete response events")
    if audio:
        parser.add_argument("--wav", required=True, type=Path, help="16 kHz mono PCM16 WAV with speech")
        parser.add_argument("--language", help="default: configured ASR language or hi-IN")
        parser.add_argument("--expect-text", help="assert that the final contains this text")
    return parser


def service_settings(args, service):
    config = deployment_config(args.config)
    port = config.get(service, {}).get("port", DEFAULT_PORTS[service])
    base = (args.base_url or f"http://127.0.0.1:{port}").rstrip("/")
    return base, config


def websocket_url(base, path):
    url = urlsplit(base)
    scheme = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}[url.scheme]
    return urlunsplit((scheme, url.netloc, url.path.rstrip("/") + path, "", ""))


def http_json(url, timeout, *, payload=None, body=None, content_type=None):
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        content_type = "application/json"
    headers = {"Content-Type": content_type} if content_type else {}
    with urlopen(Request(url, data=body, headers=headers), timeout=timeout) as response:
        return json.load(response)


def require_text(value, label, contains=None):
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"{label} is missing or empty")
    if contains is not None and contains not in value:
        raise RuntimeError(f"{label} did not contain {contains!r}: {value!r}")
    return value


def audio_language(args, config):
    return args.language or config.get("asr", {}).get("language", "hi-IN")


def wav_pcm(path):
    with wave.open(str(path), "rb") as source:
        if (source.getframerate(), source.getnchannels(), source.getsampwidth()) != (16000, 1, 2):
            raise ValueError("WAV must be 16 kHz, mono, PCM16")
        pcm = source.readframes(source.getnframes())
    if not pcm:
        raise ValueError("WAV is empty")
    return pcm


def upload_wav(base, path, timeout):
    wav_pcm(path)
    boundary = uuid.uuid4().hex
    header = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="audio"; filename="sample.wav"\r\n'
        "Content-Type: audio/wav\r\n\r\n"
    ).encode("ascii")
    body = header + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode("ascii")
    return http_json(base + "/transcribe?diagnostics=1", timeout, body=body,
                     content_type=f"multipart/form-data; boundary={boundary}")


def audio_frames(pcm):
    frame_bytes = 16000 * 2 * 160 // 1000
    return (pcm[offset:offset + frame_bytes] for offset in range(0, len(pcm), frame_bytes))


async def websocket_exchange(url, opening, ack_type, messages, expected, args, *, pace_audio=False):
    """Check one session; expected maps result names to event predicates."""
    import websockets

    async def exchange():
        async with websockets.connect(url, max_size=None) as socket:
            await socket.send(json.dumps(opening, ensure_ascii=False))
            while True:
                ack = read_event(await socket.recv(), args.verbose)
                if ack.get("type") == ack_type:
                    break
                # The bridge opens both upstream sockets concurrently.
                if ack.get("type") != "translation_session_started":
                    raise RuntimeError(f"Expected {ack_type}, got {ack}")
            headers = getattr(getattr(socket, "response", None), "headers", None)
            if headers is None:
                headers = getattr(socket, "response_headers", {})
            request_id = headers.get("x-request-id")
            if request_id and ack.get("request_id") not in (None, request_id):
                raise RuntimeError("Handshake and response request IDs differ")

            async def receive():
                matched = {}
                partials = 0
                async for raw in socket:
                    event = read_event(raw, args.verbose)
                    if request_id and event.get("request_id") not in (None, request_id):
                        raise RuntimeError("Request ID changed during the session")
                    partials += event.get("is_final") is False or event.get("type") == "translation_partial"
                    for name, predicate in expected.items():
                        if name not in matched and predicate(event):
                            matched[name] = event
                    if len(matched) == len(expected):
                        return matched, partials
                raise RuntimeError(f"Socket closed before events arrived: {sorted(expected.keys() - matched.keys())}")

            reader = asyncio.create_task(receive())
            try:
                for message in messages:
                    if isinstance(message, bytes):
                        await socket.send(message)
                        if pace_audio:
                            await asyncio.sleep(len(message) / (16000 * 2))
                    else:
                        await socket.send(json.dumps(message, ensure_ascii=False))
                    if reader.done():
                        break
                matched, partials = await reader
                return matched, partials, request_id
            finally:
                if not reader.done():
                    reader.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await reader

    return await asyncio.wait_for(exchange(), args.timeout)


def read_event(raw, verbose):
    event = json.loads(raw)
    if verbose:
        print(json.dumps(event, ensure_ascii=False), flush=True)
    if event.get("type") in ("error", "translation_error"):
        raise RuntimeError(event.get("message") or repr(event))
    return event


def event_type(kind):
    return lambda event: event.get("type") == kind


def run(main):
    started = time.monotonic()
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except Exception as error:
        print(f"FAIL: {type(error).__name__}: {error}", file=sys.stderr)
        raise SystemExit(1) from None
    print(f"PASS ({time.monotonic() - started:.2f}s)")
