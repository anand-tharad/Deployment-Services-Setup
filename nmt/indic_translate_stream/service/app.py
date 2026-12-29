# SPDX-License-Identifier: Apache-2.0
"""The translation service process.

Transcript events in, translation events out, over a WebSocket at
``/v1/translation``. It knows nothing about audio, about the ASR, or about who
is speaking -- it is handed the same event vocabulary the ASR emits and
answers in translation events.

Keeping it to that contract is what makes it independently deployable: it can
be benchmarked alone, replayed against a recorded ASR transcript log with no
microphone, restarted without disturbing a live ASR session, and scaled
separately from the bridge in front of it.

There is also a plain ``POST /v1/translate`` for one-shot translation. Nothing
in the streaming path uses it; it exists so the model and the prompt contract
can be exercised and benchmarked without constructing a session at all.

From the deployment root, select translation.backend in config.yaml,
run python3 deploy.py, then test the translation service directly:

    python3 tests/test_translation.py --config config.yaml --mode both

For direct development with an ONNX server already running and the
requirements installed:

    PYTHONPATH="$PWD/common:$PWD/nmt" TRANSLATE_BACKEND_KIND=onnx \
      TRANSLATE_BACKEND_URL=http://127.0.0.1:8092 \
      TRANSLATE_SERVICE_PORT=9414 python3 -m indic_translate_stream.service.app
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
from typing import Any, Optional

try:
    from fastapi import FastAPI, WebSocket, WebSocketDisconnect
    from fastapi.responses import JSONResponse
    import uvicorn
except ImportError:  # pragma: no cover - deployment-only path
    sys.exit("pip install -r requirements.txt")

from .. import backend as backend_factory
from asr_observability import TransportObservability, current_request_id

from .. import postprocess
from ..backend.base import BackendError
from ..config import Config
from ..core import events as ev
from ..core.engine import TranslationEngine
from ..core.events import AsrEvent
from ..logging_setup import configure as configure_logging

log = logging.getLogger("translate.service")

app = FastAPI(title="indic-translate-stream", version="0.1.0")
app.add_middleware(TransportObservability, service="translation",
                   main_types={"translation_session_started": "nmt.session_started",
                               "translation_final": "nmt.final", "translation_error": "nmt.error"})
_state: dict[str, Any] = {"config": None, "backend": None}


def _config() -> Config:
    config = _state["config"]
    if config is None:  # pragma: no cover - only when imported without main()
        config = Config.load()
        _state["config"] = config
    return config


def _backend():
    if _state["backend"] is None:
        _state["backend"] = backend_factory.build(_config().backend)
    return _state["backend"]


# ------------------------------------------------------------------ http --


@app.get("/health")
async def health() -> JSONResponse:
    ok = await _backend().health()
    return JSONResponse(
        {
            "status": "ok" if ok else "degraded",
            "backend": _config().backend.kind,
            "model": _config().backend.model,
            "target_language": _config().language.target,
        },
        status_code=200 if ok else 503,
    )


@app.post("/v1/translate")
async def translate_once(body: dict) -> JSONResponse:
    """One-shot translation. Not part of the streaming path."""
    text = (body.get("text") or "").strip()
    if not text:
        return JSONResponse({"error": "text is required"}, status_code=400)
    config = _config()
    # ASR owns source ITN and punctuation.
    display_text = text
    try:
        result = await _backend().translate(
            display_text,
            target_language=body.get("target_language") or config.language.target,
            # final_max_new_tokens, not max_new_tokens: this endpoint
            # translates a whole text, where the preview window's 512-token
            # cap truncates silently. A five-minute utterance measured 932
            # output tokens.
            max_new_tokens=int(
                body.get("max_new_tokens") or config.backend.final_max_new_tokens
            ),
            timeout_s=float(body.get("timeout_s") or config.backend.final_timeout_s),
            request_id=current_request_id(),
        )
    except BackendError as error:
        return JSONResponse({"error": str(error)}, status_code=502)
    final_translation = await postprocess.apply_post_translation(
        result.text, display_text, config.postprocess
    )
    return JSONResponse(
        {
            "text": display_text,
            "translation": final_translation,
            "raw_text": text,
            "raw_translation": result.text,
            "elapsed_s": round(result.elapsed_s, 4),
            "ttft_s": round(result.ttft_s, 4) if result.ttft_s is not None else None,
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
            # A caller batching thousands of these cannot otherwise tell a
            # complete translation from a prefix of one.
            "truncated": result.truncated,
        }
    )


# ------------------------------------------------------------- websocket --


@app.websocket("/v1/translation")
async def translation(socket: WebSocket) -> None:
    """Transcript events in, translation events out.

    Client -> server
      {"type":"session.update","session":{...}}     optional, before transcripts
      {"type":"partial_transcript","text":"..."}    cumulative hypothesis
      {"type":"endpoint_detected","utterance_id":1}
      {"type":"final_transcript","utterance_id":1,"text":"..."}
      {"type":"session_ended"}

    Server -> client
      translation_partial / translation_final / translation_error /
      translation_session_ended

    Inbound names are the ASR's own, so a bridge can forward ASR events here
    unchanged and a recorded session replays as a fixture.
    """
    config = _config()
    await socket.accept()

    send_lock = asyncio.Lock()

    async def emit(event: dict) -> None:
        # The engine publishes from several tasks (a pump, a final, the
        # session summary); a websocket send is not reentrant.
        async with send_lock:
            await socket.send_json(event)

    engine: Optional[TranslationEngine] = None
    try:
        while True:
            raw = await socket.receive_text()
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                await emit({"type": ev.TRANSLATION_ERROR, "message": "invalid JSON"})
                continue
            if not isinstance(payload, dict):
                await emit({"type": ev.TRANSLATION_ERROR, "message": "expected an object"})
                continue

            kind = payload.get("type")
            if kind in ("session.update", "config"):
                if engine is not None:
                    await emit(
                        {
                            "type": ev.TRANSLATION_ERROR,
                            "message": "session configuration cannot change after transcripts start",
                        }
                    )
                    continue
                engine = _open(config, payload.get("session") or payload, emit)
                await emit(
                    {
                        "type": "translation_session_started",
                        "session_id": engine.state.session_id,
                        "target_language": engine.config.language.target,
                        "backend": config.backend.kind,
                        "partials_enabled": engine.config.partial.enabled,
                    }
                )
                continue

            if engine is None:
                # Transcripts before any session.update: start with defaults
                # rather than dropping the opening words of the session.
                engine = _open(config, {}, emit)

            try:
                event = AsrEvent.parse(payload)
            except ValueError as error:
                await emit({"type": ev.TRANSLATION_ERROR, "message": str(error)})
                continue
            await engine.handle(event)
            if event.type == ev.SESSION_ENDED:
                break
    except WebSocketDisconnect:
        log.info("translation client disconnected")
    except Exception:
        log.exception("translation session failed")
        with contextlib.suppress(Exception):
            await emit({"type": ev.TRANSLATION_ERROR, "message": "session failed"})
    finally:
        if engine is not None:
            # A disconnect means nobody is waiting for the final; drop it
            # rather than hold a decode slot for a socket that is gone.
            await engine.aclose()
        with contextlib.suppress(Exception):
            await socket.close()


def _open(config: Config, session: dict, emit) -> TranslationEngine:
    """Build an engine, with the per-session overrides a client may send."""
    import copy

    local = copy.deepcopy(config)
    if session.get("target_language"):
        local.language.target = str(session["target_language"])
        local.validate()
    if "partials" in session:
        local.partial.enabled = bool(session["partials"])
    if session.get("min_tokens"):
        local.partial.min_tokens = int(session["min_tokens"])
    if session.get("min_request_interval_ms"):
        local.partial.min_request_interval_ms = int(session["min_request_interval_ms"])
    engine = TranslationEngine(
        local, _backend(), emit, session_id=session.get("session_id") or None
    )
    log.info(
        "translation session %s opened (backend=%s target=%s partials=%s)",
        engine.state.session_id,
        local.backend.kind,
        local.language.target,
        local.partial.enabled,
    )
    return engine


# ------------------------------------------------------------------ main --


def main(argv: Optional[list[str]] = None) -> int:
    config = Config.load(argv if argv is not None else sys.argv[1:], section="service")
    configure_logging(config.service.log_level, config.service.json_logs, service="translation")
    _state["config"] = config
    # A standalone, easily-grepped line -- the backend is buried in the full
    # JSON dump below too, but "grep backend" on a long-running log's
    # thousands of lines should not require parsing that blob to find it.
    log.info("backend=%s url=%s", config.backend.kind, config.backend.url)
    log.info("effective configuration %s", json.dumps(config.describe(), ensure_ascii=False))
    uvicorn.run(
        app,
        host=config.service.host,
        port=config.service.port,
        log_config=None,
        access_log=False,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
