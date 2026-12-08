"""Test translation directly with text, including its HTTP and WebSocket APIs.

Run from the repository root with the translation service serving.
WebSocket mode requires websockets. ASR audio is unnecessary.

    python3 tests/test_translation.py --config config.yaml
    python3 tests/test_translation.py --mode http
    python3 tests/test_translation.py --mode ws --verbose
    python3 tests/test_translation.py --mode onnx --base-url http://127.0.0.1:8092
    python3 tests/test_translation.py --mode onnx --base-url http://127.0.0.1:8092 --beam-size 1
    python3 tests/test_translation.py --mode vllm --base-url http://127.0.0.1:8091 --served-model indic-translate

The public service defaults to port 9414. Direct backend commands
must run where the model port is reachable. Use --text and
--expect-translation to check a known fixture.
"""

import asyncio
import sys
import uuid

from smoke_support import (
    ROOT, event_type, http_json, require_text, run, service_parser, service_settings,
    websocket_exchange, websocket_url,
)


async def check_websocket(args, base, target):
    session_id = f"smoke-{uuid.uuid4().hex}"
    opening = {"type": "session.update", "session": {"target_language": target}}
    messages = [
        {"type": "partial_transcript", "text": args.text, "sequence": 1},
        {"type": "endpoint_detected", "utterance_id": 1, "sequence": 2},
        {"type": "final_transcript", "text": args.text, "utterance_id": 1, "sequence": 3},
        {"type": "session_ended", "sequence": 4},
    ]
    for message in messages:
        message["session_id"] = session_id
    events, partials, request_id = await websocket_exchange(
        websocket_url(base, "/v1/translation"), opening, "translation_session_started", messages,
        {"final": event_type("translation_final"), "end": event_type("translation_session_ended")}, args,
    )
    final = events["final"]
    if final.get("source_text") != args.text:
        raise RuntimeError("Translation did not preserve the supplied ASR final as its source text")
    text = require_text(final.get("translation"), "WebSocket translation", args.expect_translation)
    print(f"Translation WS, partials={partials}, request_id={request_id}: {text}")


def check_backend(args, target):
    base = args.base_url.rstrip("/")
    if args.mode == "onnx":
        payload = {
            "text": args.text, "src_lang": args.source_language, "tgt_lang": target,
        }
        if args.beam_size is not None:
            payload["beam_size"] = args.beam_size
        result = http_json(base + "/translate", args.timeout, payload=payload)
        text = result.get("text")
    else:
        sys.path.insert(0, str(ROOT / "nmt"))
        from indic_translate_stream.prompt import build_messages

        api = base if base.endswith("/v1") else base + "/v1"
        result = http_json(api + "/chat/completions", args.timeout, payload={
            "model": args.served_model, "messages": build_messages(args.text, target), "max_tokens": 128,
        })
        text = result["choices"][0]["message"]["content"]
    print(f"Translation {args.mode} backend:", require_text(text, "backend translation", args.expect_translation))


def main():
    parser = service_parser("translation", usage_notes=__doc__)
    parser.add_argument("--mode", choices=("http", "ws", "both", "onnx", "vllm"), default="both")
    parser.add_argument("--text", default="मुझे 4 दिन से बुखार है।")
    parser.add_argument("--target-language")
    parser.add_argument("--source-language", default="hin_Deva", help="source language for direct ONNX testing")
    parser.add_argument("--beam-size", type=int, help="direct ONNX only; 1 is greedy; server default is 5")
    parser.add_argument("--served-model", default="indic-translate", help="vLLM's served model name")
    parser.add_argument("--expect-translation", help="expected substring in the translation")
    args = parser.parse_args()
    if args.beam_size is not None and (args.mode != "onnx" or args.beam_size < 1):
        parser.error("--beam-size must be positive and is only available with --mode onnx")
    args.text = args.text.strip()
    if not args.text:
        parser.error("--text must contain text")
    if args.mode in ("onnx", "vllm") and not args.base_url:
        parser.error("direct backend tests require --base-url pointing to the model server")
    base, config = service_settings(args, "translation")
    target = args.target_language or config.get("gateway", {}).get("target_language", "eng_Latn")
    if args.mode in ("onnx", "vllm"):
        check_backend(args, target)
        return
    http_json(base + "/health", args.timeout)
    if args.mode in ("http", "both"):
        result = http_json(base + "/v1/translate", args.timeout,
                           payload={"text": args.text, "target_language": target})
        if result.get("text") != args.text:
            raise RuntimeError("Translation changed the source text")
        print("Translation HTTP:", require_text(result.get("translation"), "HTTP translation", args.expect_translation))
    if args.mode in ("ws", "both"):
        asyncio.run(check_websocket(args, base, target))


if __name__ == "__main__":
    run(main)
