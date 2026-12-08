"""Test the public gateway from session.start through a translated final.

Run from the repository root with gateway, ASR, and translation running.
Use websockets and a 16 kHz mono PCM16 speech WAV.

    python3 tests/test_gateway.py --config config.yaml --wav sample.wav --end close
    python3 tests/test_gateway.py --config config.yaml --wav sample.wav --asr-type nemotron-batch
    python3 tests/test_gateway.py --base-url http://127.0.0.1:9416 --wav sample.wav --verbose

Streaming defaults to commit. --end close checks graceful draining.
Batch modes require commit. Bodhan and IndicConformer batch modes
require the corresponding gateway backend to be configured.
"""

import asyncio
import uuid
from itertools import chain

from smoke_support import (
    audio_frames, audio_language, http_json, require_text, run, service_parser, service_settings,
    wav_pcm, websocket_exchange, websocket_url,
)


def main():
    parser = service_parser("gateway", audio=True, usage_notes=__doc__)
    parser.add_argument("--asr-type", choices=("nemotron-streaming", "nemotron-batch", "bodhan-batch", "hi-batch"),
                        default="nemotron-streaming")
    parser.add_argument("--expect-translation")
    parser.add_argument("--end", choices=("commit", "close"), default="commit",
                        help="close tests graceful draining in streaming mode")
    args = parser.parse_args()
    if args.end == "close" and args.asr_type != "nemotron-streaming":
        parser.error("batch mode requires commit to start processing the audio")
    base, config = service_settings(args, "gateway")
    ready = http_json(base + "/readyz", args.timeout)
    if ready.get("status") != "ready":
        raise RuntimeError(f"Gateway is not ready: {ready}")
    opening = {
        "type": "session.start",
        "assessment_id": f"smoke-{uuid.uuid4().hex}",
        "lang": audio_language(args, config),
        "asr_type": args.asr_type,
        "endpointing": False,
    }
    matched, partials, request_id = asyncio.run(websocket_exchange(
        websocket_url(base, "/v1/asr"), opening, "session.started",
        chain(audio_frames(wav_pcm(args.wav)), ({"type": args.end},)),
        {"final": lambda event: event.get("is_final") is True},
        args, pace_audio=args.asr_type == "nemotron-streaming",
    ))
    final = matched["final"]
    if final.get("assessment_id") != opening["assessment_id"]:
        raise RuntimeError("Gateway final did not preserve assessment_id")
    text = require_text(final.get("text"), "gateway ASR text", args.expect_text)
    translation = require_text(final.get("translation"), "gateway translation", args.expect_translation)
    print(f"Gateway {args.asr_type}, partials={partials}, request_id={request_id}: {text} → {translation}")


if __name__ == "__main__":
    run(main)
