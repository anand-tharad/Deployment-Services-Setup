"""Check ASR HTTP upload and RC3/RC6 WebSocket streaming or batch.

Run from the repository root with ASR already serving and a 16 kHz mono
PCM16 speech WAV. WebSocket modes require websockets.

    python3 tests/test_asr.py --config config.yaml --wav sample.wav --mode all --primary both --require-primary
    python3 tests/test_asr.py --wav sample.wav --mode http
    python3 tests/test_asr.py --wav sample.wav --mode batch --primary rc3 --verbose
    python3 tests/test_asr.py --wav sample.wav --mode stream --expect-itn 78

The default endpoint is http://127.0.0.1:9413. Use --base-url for a
different host, --config for a configured port, and --expect-no-itn,
--expect-itn, or --expect-text to check a known fixture.
"""

import asyncio
from itertools import chain

from smoke_support import (
    audio_frames, audio_language, event_type, http_json, require_text, run,
    service_parser, service_settings, upload_wav, wav_pcm, websocket_exchange, websocket_url,
)


async def check_websocket(args, base, language, primary, mode, pcm):
    opening = {
        "type": "session.update",
        "session": {"language": language, "sample_rate": 16000, "endpointing": False,
                    "primary": primary, "rc3_mode": mode, "rc6_mode": mode},
    }
    events, partials, request_id = await websocket_exchange(
        websocket_url(base, "/v1/realtime"), opening, "session_started",
        chain(audio_frames(pcm), ({"type": "close"},)),
        {"endpoint": event_type("endpoint_detected"), "final": event_type("final_transcript"),
         "end": event_type("session_ended")},
        args, pace_audio=mode == "stream",
    )
    final = events["final"]
    text = require_text(final.get("text"), "ASR final", args.expect_text)
    for field, expected in (("text_no_itn", args.expect_no_itn), ("text_itn", args.expect_itn)):
        if expected is not None:
            require_text(final.get(field), field, expected)
    if args.require_primary and final.get("source") != f"{primary}_bp0":
        raise RuntimeError(f"Expected {primary}_bp0; selected {final.get('source')!r}")
    print(f"ASR {primary}/{mode}, source={final.get('source')}, partials={partials}, request_id={request_id}: {text}")


def main():
    parser = service_parser("asr", audio=True, usage_notes=__doc__)
    parser.add_argument("--mode", choices=("stream", "batch", "http", "all"), default="stream")
    parser.add_argument("--primary", choices=("rc3", "rc6", "both"), default="rc6")
    parser.add_argument("--require-primary", action="store_true", help="fail if a fallback wins the turn")
    parser.add_argument("--expect-no-itn", help="substring expected in the pre-ITN final")
    parser.add_argument("--expect-itn", help="substring expected in the ITN final before Hindi-Punk")
    args = parser.parse_args()
    base, config = service_settings(args, "asr")
    ready = http_json(base + "/ready", args.timeout)
    if ready.get("status") != "success":
        raise RuntimeError(f"ASR is not ready: {ready}")
    if args.mode in ("http", "all"):
        result = upload_wav(base, args.wav, args.timeout)
        print("ASR HTTP:", require_text(result.get("transcription"), "HTTP transcript", args.expect_text))
    if args.mode != "http":
        pcm = wav_pcm(args.wav)
        modes = ("stream", "batch") if args.mode == "all" else (args.mode,)
        primaries = ("rc3", "rc6") if args.primary == "both" else (args.primary,)
        for primary in primaries:
            for mode in modes:
                asyncio.run(check_websocket(args, base, audio_language(args, config), primary, mode, pcm))


if __name__ == "__main__":
    run(main)
