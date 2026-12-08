"""Test the standalone bridge's ASR relay, translation relay, and combined final.

Run from the repository root with the bridge, ASR, and translation
running. Install websockets in the client environment.

    python3 tests/test_bridge.py --config config.yaml --wav sample.wav
    python3 tests/test_bridge.py --base-url http://127.0.0.1:9415 --wav sample.wav --verbose

Use a 16 kHz mono PCM16 speech WAV. --expect-text and
--expect-translation validate known fixture substrings.
"""

import asyncio
from itertools import chain

from smoke_support import (
    audio_frames, audio_language, event_type, http_json, require_text, run,
    service_parser, service_settings, wav_pcm, websocket_exchange, websocket_url,
)


def main():
    parser = service_parser("bridge", audio=True, usage_notes=__doc__)
    parser.add_argument("--target-language")
    parser.add_argument("--expect-translation")
    args = parser.parse_args()
    base, config = service_settings(args, "bridge")
    target = args.target_language or config.get("gateway", {}).get("target_language", "eng_Latn")
    http_json(base + "/health", args.timeout)
    opening = {
        "type": "session.update",
        "session": {"language": audio_language(args, config), "sample_rate": 16000,
                    "target_language": target, "endpointing": False, "output": "both"},
    }
    matched, partials, request_id = asyncio.run(websocket_exchange(
        websocket_url(base, "/v1/realtime"), opening, "session_started",
        chain(audio_frames(wav_pcm(args.wav)), ({"type": "close"},)),
        {"asr": event_type("final_transcript"), "translation": event_type("translation_final"),
         "combined": lambda event: event.get("type") == "utterance" and event.get("is_final") is True,
         "end": event_type("translation_session_ended")},
        args, pace_audio=True,
    ))
    asr_text = require_text(matched["asr"].get("text"), "relayed ASR text", args.expect_text)
    translated = require_text(matched["translation"].get("translation"), "relayed translation", args.expect_translation)
    combined = matched["combined"]
    if combined["transcript"]["text"] != asr_text or (combined.get("translation") or {}).get("text") != translated:
        raise RuntimeError("Combined final differs from the relayed final events")
    print(f"Bridge, partials={partials}, request_id={request_id}: {asr_text} → {translated}")


if __name__ == "__main__":
    run(main)
