"""Exercise the real service transports with synthetic model results.

From the deployment root, with the service Python dependencies installed:

    python3 tests/test_stack_e2e.py

The test starts loopback-only ASGI servers on temporary ports. It needs
no model files, GPU, Docker, or running production services.
"""

import asyncio
import importlib
import importlib.util
import io
import json
import logging
import socket
import sys
import tempfile
import wave
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from smoke_support import ROOT, event_type, run, websocket_exchange


RAW = "वेट मेरा सेवेंटी एट"
NORMALIZED = "वेट मेरा 78"
PUNCTUATED = NORMALIZED + "।"
TRANSLATED = "My weight is 78."
PCM = bytes(3200)
EMPTY_PRIMARY_PCM = b"\x01\x00" * 1600
RETRY_RAW = "वेट मेरा अठहत्तर"
OPTIONS = SimpleNamespace(timeout=10, verbose=False)


@asynccontextmanager
async def serve(app):
    import uvicorn

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", access_log=False, log_config=None))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            for _ in range(200):
                if server.started:
                    break
                if task.done():
                    await task
                    raise RuntimeError("Test server stopped during startup")
                await asyncio.sleep(0.01)
            else:
                raise RuntimeError("Test server startup timed out")
            yield f"127.0.0.1:{port}"
        finally:
            server.should_exit = True
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(task, 10)


def wav_bytes():
    data = io.BytesIO()
    with wave.open(data, "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        stream.writeframes(PCM)
    return data.getvalue()


def load_bridge():
    package = ROOT / "bridge/indic_translate_stream"
    spec = importlib.util.spec_from_file_location(
        "smoke_bridge", package / "__init__.py", submodule_search_locations=[str(package)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return (
        importlib.import_module("smoke_bridge.orchestrator.app"),
        importlib.import_module("smoke_bridge.config").Config,
    )


def fake_rc6(request_ids):
    from fastapi import FastAPI, WebSocket, WebSocketDisconnect

    app = FastAPI()

    @app.websocket("/v1/audio/transcriptions/realtime")
    async def stream(websocket: WebSocket):
        await websocket.accept()
        config = await websocket.receive_json()
        request_ids.append(config["session"].get("request_id"))
        have_audio = False
        empty_primary = False
        try:
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                if message.get("bytes"):
                    empty_primary = empty_primary or message["bytes"] == EMPTY_PRIMARY_PCM
                    if not have_audio and not empty_primary:
                        await websocket.send_json({
                            "type": "conversation.item.input_audio_transcription.delta",
                            "delta": RAW,
                        })
                    have_audio = True
                elif json.loads(message["text"])["type"] == "input_audio_buffer.commit":
                    has_result = have_audio and not empty_primary
                    await websocket.send_json({
                        "type": "conversation.item.input_audio_transcription.completed",
                        "transcript": NORMALIZED if has_result else "",
                        "transcript_no_itn": RAW if has_result else "",
                    })
                    await websocket.send_json({"type": "input_audio_buffer.committed"})
                    have_audio = False
                    empty_primary = False
        except WebSocketDisconnect:
            return

    return app


class FakeRc3Stream:
    partial = RAW

    def push(self, *_):
        pass

    def drain(self):
        return [], True

    def finish(self):
        return [(SimpleNamespace(text=NORMALIZED, text_no_itn=RAW), None)]

    def close(self):
        pass


class FakeRc3:
    def options(self, **fields):
        return fields

    def open_live(self, *_):
        return FakeRc3Stream()

    def transcribe_capturing(self, *_args, **_kwargs):
        prepared = SimpleNamespace(close=lambda: None)
        return [SimpleNamespace(text=NORMALIZED, text_no_itn=RAW)], prepared

    def decode_prepared(self, *_):
        return SimpleNamespace(text=NORMALIZED, text_no_itn=RETRY_RAW)

    def close(self):
        pass


class FixturePunctuation:
    async def apply(self, text, language):
        from hindi_punctuation import restore_punctuation

        if not text or language != "hi-IN":
            return text
        return restore_punctuation(text, [(len(text) - 2, len(text))], [0], [4])


class Observations(logging.Handler):
    def __init__(self):
        super().__init__()
        self.events = []

    def emit(self, record):
        if hasattr(record, "observation"):
            self.events.append(record.observation)


async def check_stack(spool, observations):
    import httpx

    sys.path[:0] = [str(ROOT / name) for name in ("asr/orchestrator", "common", "nmt", "gateway")]
    import app as asr
    import gateway
    from config import Config as AsrConfig
    from indic_translate_stream.backend.fake import FakeBackend
    from indic_translate_stream.config import Config as TranslationConfig
    from indic_translate_stream.service import app as translation
    from pipeline import Pipeline

    bridge, BridgeConfig = load_bridge()
    request_ids = []
    async with AsyncExitStack() as stack:
        rc6 = await stack.enter_async_context(serve(fake_rc6(request_ids)))
        asr_config = AsrConfig()
        asr_config.rc6.url = f"ws://{rc6}/v1/audio/transcriptions/realtime"
        with patch("nemo_sdk.Recognizer", return_value=FakeRc3()):
            pipeline = Pipeline(asr_config)
        stack.callback(pipeline.close)
        asr._configure_logging("INFO", True)
        logging.getLogger().handlers[:] = [observations]
        asr._state.update(config=asr_config, pipeline=pipeline, punctuation=FixturePunctuation())
        asr_host = await stack.enter_async_context(serve(asr.app))

        translation_config = TranslationConfig()
        translation_config.backend.kind = "fake"
        translation._state.update(
            config=translation_config,
            backend=FakeBackend(translation_config.backend, script={PUNCTUATED: TRANSLATED}),
        )
        nmt_host = await stack.enter_async_context(serve(translation.app))

        bridge_config = BridgeConfig()
        bridge_config.orchestrator.asr_url = f"ws://{asr_host}/v1/realtime"
        bridge_config.orchestrator.translation_url = f"ws://{nmt_host}/v1/translation"
        bridge._state["config"] = bridge_config
        bridge_host = await stack.enter_async_context(serve(bridge.app))
        gateway.SETTINGS = replace(
            gateway.SETTINGS, asr_ws_url=bridge_config.orchestrator.asr_url,
            translate_ws_url=bridge_config.orchestrator.translation_url,
            translate_http_url=f"http://{nmt_host}/v1/translate", storage=spool,
        )
        gateway_host = await stack.enter_async_context(serve(gateway.app))

        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            ready = await client.get(f"http://{gateway_host}/readyz")
            ready.raise_for_status()
            upload = await client.post(
                f"http://{asr_host}/transcribe", files={"audio": ("sample.wav", wav_bytes(), "audio/wav")}
            )
            upload.raise_for_status()
            assert upload.json()["transcription"] == PUNCTUATED, upload.json()
            direct = await client.post(f"http://{nmt_host}/v1/translate", json={"text": PUNCTUATED})
            direct.raise_for_status()
            assert direct.json()["text"] == PUNCTUATED and direct.json()["translation"] == TRANSLATED, direct.json()

        for name in ("rc3", "rc6"):
            for mode in ("stream", "batch"):
                outputs, _, _ = await websocket_exchange(
                    f"ws://{asr_host}/v1/realtime",
                    {"type": "session.update", "session": {"primary": name, "rc3_mode": mode, "rc6_mode": mode}},
                    "session_started", [PCM, PCM, {"type": "close"}],
                    {"final": event_type("final_transcript"), "end": event_type("session_ended")}, OPTIONS,
                    pace_audio=mode == "stream",
                )
                final = outputs["final"]
                assert (final["text_no_itn"], final["text_itn"], final["text"]) == (RAW, NORMALIZED, PUNCTUATED), final
                assert final["source"] == f"{name}_bp0" and final["attempts"][0]["text"] == RAW, final

        outputs, _, bridge_id = await websocket_exchange(
            f"ws://{bridge_host}/v1/realtime",
            {"type": "session.update", "session": {"output": "both"}},
            "session_started", [PCM, PCM, {"type": "close"}],
            {"combined": lambda event: event.get("type") == "utterance" and event.get("is_final") is True,
             "end": event_type("translation_session_ended")}, OPTIONS, pace_audio=True,
        )
        assert outputs["combined"]["translation"]["text"] == TRANSLATED, outputs
        assert bridge_id and bridge_id in request_ids
        bridge_services = {item["service"] for item in observations.events if item.get("request_id") == bridge_id}
        assert {"bridge", "asr", "translation"} <= bridge_services, bridge_services

        for mode, pcm, expected_raw in (
            ("nemotron-streaming", PCM, RAW),
            ("nemotron-batch", PCM, RAW),
            ("nemotron-streaming", EMPTY_PRIMARY_PCM, RETRY_RAW),
        ):
            outputs, partials, request_id = await websocket_exchange(
                f"ws://{gateway_host}/v1/asr",
                {"type": "session.start", "assessment_id": "synthetic-stack-smoke", "lang": "hi-IN", "asr_type": mode},
                "session.started",
                [pcm, pcm, {"type": "close" if mode == "nemotron-streaming" else "commit"}],
                {"final": lambda event: event.get("is_final") is True}, OPTIONS, pace_audio=True,
            )
            final = outputs["final"]
            assert (final["raw_text"], final["text"], final["translation"]) == (
                expected_raw, PUNCTUATED, TRANSLATED,
            ), final
            assert request_id and request_id in request_ids
            services = {item["service"] for item in observations.events if item.get("request_id") == request_id}
            assert {"gateway", "asr", "translation"} <= services, services
            if pcm == EMPTY_PRIMARY_PCM:
                assert any(item.get("request_id") == request_id and item.get("retried")
                           and item.get("source") == "rc3_bp1" for item in observations.events)
            print(f"Gateway {mode}: final and shared request ID verified; "
                  f"partials={partials}, fallback={pcm == EMPTY_PRIMARY_PCM}")


def main():
    # Set before importing the gateway, which creates its spool directory.
    with tempfile.TemporaryDirectory(prefix="nemotron-stack-e2e-") as directory:
        spool = Path(directory)
        with patch.dict("os.environ", {"GATEWAY_STORAGE": str(spool), "TRACE_LOG_PAYLOADS": "1"}):
            asyncio.run(check_stack(spool, Observations()))
    print("ASR HTTP, RC3/RC6 stream and batch, translation, bridge, and gateway transports passed")


if __name__ == "__main__":
    run(main)
