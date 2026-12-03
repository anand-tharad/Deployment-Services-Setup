#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Public transcription API for the adaptive Nemotron pipeline.

Response schema is deliberately unchanged from the existing Flask service, so
callers do not need updating:

    {"status": "success", "transcription": "..."}
    {"status": "error",   "error": "..."}

Everything new is additive and opt-in via ?diagnostics=1.

Run:
  export NEMO_SPEECH_ASR_LIB=<checkout>/build/cuda-asr/bin/libnemo_speech_asr_c.so
  python3 app.py --model /path/to/model.gguf --language hi-IN
"""

from __future__ import annotations

import contextlib
import json
import logging
import sys
import time
from contextlib import asynccontextmanager

try:
    import uvicorn
    from fastapi import FastAPI, File, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
    from fastapi.responses import JSONResponse
except ImportError:
    sys.exit("pip install 'fastapi[standard]' uvicorn websockets")

import audio as audio_mod
from config import Config
from live_session import LiveConfig, LiveSession
from pipeline import Pipeline

log = logging.getLogger("orchestrator")

_state = {"config": None, "pipeline": None, "started_at": 0.0}


def _configure_logging(level: str, json_logs: bool) -> None:
    handler = logging.StreamHandler(sys.stderr)
    if json_logs:
        class JsonFormatter(logging.Formatter):
            def format(self, record):
                payload = {
                    "ts": round(record.created, 3),
                    "level": record.levelname,
                    "logger": record.name,
                    "message": record.getMessage(),
                }
                if record.exc_info:
                    payload["exc"] = self.formatException(record.exc_info)
                return json.dumps(payload, ensure_ascii=False)

        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
        )
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(getattr(logging, level.upper(), logging.INFO))


@asynccontextmanager
async def lifespan(app: FastAPI):
    config = _state["config"]
    pipeline = Pipeline(config)
    _state["pipeline"] = pipeline
    _state["started_at"] = time.time()
    # Build encoder graphs now so the first real request is not charged for it.
    await pipeline.warmup()
    log.info("orchestrator ready on %s:%d", config.server.host, config.server.port)
    try:
        yield
    finally:
        # Graceful shutdown: finish in-flight decodes, then release the model.
        log.info("shutting down; draining in-flight decodes")
        pipeline.close()


app = FastAPI(title="Nemotron Adaptive ASR", lifespan=lifespan)


@app.get("/health")
async def health():
    """Liveness. Intentionally does no inference."""
    return {"status": "success", "ready": _state["pipeline"] is not None}


@app.get("/ready")
async def ready():
    """Readiness, including whether the fallback path is currently usable."""
    pipeline = _state["pipeline"]
    if pipeline is None:
        return JSONResponse({"status": "error", "error": "model not loaded"}, status_code=503)
    return {
        "status": "success",
        "uptime_s": round(time.time() - _state["started_at"], 1),
        **pipeline.status(),
    }


@app.post("/transcribe")
async def transcribe(
    request: Request,
    audio_file: UploadFile = File(..., alias="audio"),
    diagnostics: int = Query(0, description="1 = include per-attempt diagnostics"),
):
    config = _state["config"]
    pipeline = _state["pipeline"]
    if pipeline is None:
        return JSONResponse({"status": "error", "error": "model not loaded"}, status_code=503)

    limit = config.server.max_upload_mb * 1024 * 1024
    data = await audio_file.read()
    if len(data) > limit:
        return JSONResponse(
            {"status": "error", "error": "upload exceeds %d MB" % config.server.max_upload_mb},
            status_code=413,
        )

    request_id = request.headers.get("x-request-id", "")

    try:
        canonical = audio_mod.canonicalize(data)
    except audio_mod.AudioError as error:
        # Bad input is the client's problem, not a server fault.
        return JSONResponse({"status": "error", "error": str(error)}, status_code=400)

    try:
        outcome = await pipeline.transcribe(canonical, request_id=request_id)
    except Exception:
        log.exception("transcription failed")
        return JSONResponse(
            {"status": "error", "error": "transcription failed; check service logs"},
            status_code=500,
        )

    log.info("request complete %s", json.dumps(outcome.diagnostics(), ensure_ascii=False))

    body = {"status": "success", "transcription": outcome.text}
    if diagnostics:
        body["diagnostics"] = outcome.diagnostics()
    return body


@app.websocket("/v1/realtime")
async def realtime(socket: WebSocket):
    """Live session: PCM16 in, transcript events out.

    Client -> server
      {"type":"session.update","session":{...}}   optional, must precede audio
      binary frames                               raw PCM16 at sample_rate
      {"type":"commit"}                           force an utterance boundary
      {"type":"close"}                            flush the tail and end

    Server -> client
      session_started / partial_transcript / endpoint_detected /
      final_transcript / session_ended / error

    Partials are emitted as decoded and never retried. Only a final can be
    empty in a way worth a second opinion.
    """
    config = _state["config"]
    pipeline = _state["pipeline"]
    await socket.accept()
    if pipeline is None:
        await socket.send_json({"type": "error", "message": "model not loaded"})
        await socket.close()
        return

    live = LiveConfig(
        language=config.server.language,
        primary_blank_penalty=config.rc3.primary_blank_penalty,
        retry_blank_penalty=config.rc3.retry_blank_penalty,
        primary=config.policy.primary,
        rc3_mode=config.rc3.mode,
        rc6_mode=config.rc6.mode,
        prefer=config.policy.prefer,
        rc6_enabled=config.rc6.enabled,
    )

    async def emit(event: dict) -> None:
        await socket.send_json(event)

    session = None
    try:
        while True:
            message = await socket.receive()
            if message.get("type") == "websocket.disconnect":
                break

            data = message.get("bytes")
            if data is not None:
                if session is None:
                    # Audio before any session.update: start with defaults
                    # rather than dropping the first frames on the floor.
                    session = LiveSession(pipeline.recognizer, pipeline.rc6, live, emit)
                    await session.start()
                await session.push(data)
                continue

            text = message.get("text")
            if not text:
                continue
            try:
                event = json.loads(text)
            except json.JSONDecodeError:
                await socket.send_json({"type": "error", "message": "invalid JSON"})
                continue

            kind = event.get("type", "")
            if kind in ("session.update", "config"):
                if session is not None:
                    await socket.send_json({
                        "type": "error",
                        "message": "session configuration cannot change after audio starts",
                    })
                    continue
                body = event.get("session") or event
                live.sample_rate = int(body.get("sample_rate", live.sample_rate))
                live.language = body.get("language") or live.language
                live.endpointing_ms = int(body.get("endpointing_ms", live.endpointing_ms))
                # Opt in to server-side pause detection; otherwise the client
                # owns turn boundaries via commit/close.
                if "endpointing" in body:
                    live.endpointing = bool(body["endpointing"])
                # Per-session overrides of the deployment defaults, so one
                # service can serve a streaming caller and a batch one.
                if body.get("primary") in ("rc3", "rc6"):
                    live.primary = body["primary"]
                for field, attr in (("rc3_mode", "rc3_mode"), ("rc6_mode", "rc6_mode")):
                    if body.get(field) in ("stream", "batch"):
                        setattr(live, attr, body[field])
                live.word_timestamps = bool(body.get("word_timestamps", live.word_timestamps))
                if "retry_blank_penalty" in body:
                    live.retry_blank_penalty = float(body["retry_blank_penalty"])
                session = LiveSession(pipeline.recognizer, pipeline.rc6, live, emit)
                await session.start()
            elif kind in ("commit", "input_audio_buffer.commit"):
                if session is not None:
                    await session.commit()
            elif kind in ("close", "session.close"):
                break
            else:
                await socket.send_json(
                    {"type": "error", "message": "unsupported event: " + kind})
    except WebSocketDisconnect:
        # The client vanished mid-utterance. Nothing to deliver, so drop the
        # tail rather than spend a decode nobody will receive.
        log.info("realtime client disconnected")
    except Exception:
        log.exception("realtime session failed")
        with contextlib.suppress(Exception):
            await socket.send_json({"type": "error", "message": "session failed"})
    else:
        if session is not None:
            with contextlib.suppress(Exception):
                await session.finish()
    finally:
        if session is not None:
            await session.close()
        with contextlib.suppress(Exception):
            await socket.close()


def main() -> int:
    config = Config.load()
    _configure_logging(config.server.log_level, config.server.json_logs)
    _state["config"] = config
    log.info("effective configuration %s",
             json.dumps(config.describe(), ensure_ascii=False))
    uvicorn.run(
        app,
        host=config.server.host,
        port=config.server.port,
        log_config=None,       # keep our structured logging
        access_log=False,      # the per-request line above is richer
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
