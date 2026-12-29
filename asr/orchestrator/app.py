#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Public transcription API for the adaptive Nemotron pipeline.

Response schema is deliberately unchanged from the existing Flask service, so
callers do not need updating:

    {"status": "success", "transcription": "..."}
    {"status": "error",   "error": "..."}

HTTP callers can request per-attempt diagnostics with ?diagnostics=1.
WebSocket callers receive streaming events at /v1/realtime.

Run from the deployment root with Docker:

    python3 deploy.py --check
    python3 deploy.py
    python3 tests/test_asr.py --config config.yaml --wav sample.wav --mode all

To run the Python orchestrator directly, build the native ASR library and
start the RC6 server separately, then run from asr/orchestrator:

    export NEMO_SPEECH_ASR_LIB=/path/to/libnemo_speech_asr_c.so
    export NEMOTRON_RC6_URL=ws://127.0.0.1:8082/v1/audio/transcriptions/realtime
    python3 app.py --model /path/to/model.gguf --language hi-IN --port 8090
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sys
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

try:
    import uvicorn
    from fastapi import FastAPI, File, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
    from fastapi.responses import JSONResponse
except ImportError:
    sys.exit("pip install 'fastapi[standard]' uvicorn websockets")

import audio as audio_mod
from config import Config
from hindi_punctuation import HindiPunctuation
from live_session import LiveConfig, LiveSession
from pipeline import Pipeline

try:
    import dss_logging  # common/dss_logging.py, copied in by the Dockerfile
except ImportError:
    dss_logging = None

log = logging.getLogger("orchestrator")

_state = {"config": None, "pipeline": None, "punctuation": None, "started_at": 0.0}


def _configure_logging(level: str, json_logs: bool) -> None:
    if dss_logging is not None:
        dss_logging.setup("asr")
        return
    handler = logging.StreamHandler(sys.stderr)
    if json_logs:
        class JsonFormatter(logging.Formatter):
            def format(self, record):
                payload = {
                    "ts": round(record.created, 3),
                    "level": record.levelname,
                    "logger": record.name,
                }
                observation = getattr(record, "observation", None)
                if observation is None:
                    payload["message"] = record.getMessage()
                else:
                    payload.update(observation)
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
    punctuation = None
    try:
        punctuation = HindiPunctuation.from_environment()
        await pipeline.warmup()
        _state["pipeline"] = pipeline
        _state["punctuation"] = punctuation
        _state["started_at"] = time.time()
        log.info("orchestrator ready on %s:%d (Hindi punctuation=%s)",
                 config.server.host, config.server.port, punctuation is not None)
        yield
    finally:
        # Graceful shutdown: finish in-flight decodes, then release the model.
        log.info("shutting down; draining in-flight decodes")
        _state["pipeline"] = None
        _state["punctuation"] = None
        if punctuation is not None:
            punctuation.close()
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
        # docker/entrypoint.sh checks the MPS daemon at startup.
        "mps": os.environ.get("NEMOTRON_MPS") == "on",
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

    punctuation = _state["punctuation"]
    text = await punctuation.apply(outcome.text, config.server.language) if punctuation else outcome.text
    body = {"status": "success", "transcription": text}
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
    upstream_id = socket.headers.get("x-request-id", "")
    request_id = upstream_id if upstream_id.isascii() and 0 < len(upstream_id) <= 128 and all(
        char.isalnum() or char in "._:-" for char in upstream_id
    ) else uuid.uuid4().hex
    received_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    if request_id == upstream_id:
        with contextlib.suppress(ValueError):
            upstream_time = datetime.fromisoformat(socket.headers.get("x-request-received-at", ""))
            if upstream_time.tzinfo is not None:
                received_at = upstream_time.astimezone(timezone.utc).isoformat(timespec="milliseconds")
    started_at = time.monotonic()
    payload_logging = (
        os.environ.get("TRACE_LOG_PAYLOADS") == "1" or os.environ.get("NEMOTRON_LOG_WS_PAYLOADS") == "1"
    )
    audio_bytes = audio_frames = 0
    session = None
    close_reason = "error"
    errors: dict[str, int] = {}
    if dss_logging is not None:
        # The gateway passes its session fields as headers (common/asr_observability.py).
        dss_logging.bind(request_id=request_id, **{
            key: socket.headers.get(header) or None for key, header in (
                ("assessment_id", "x-assessment-id"), ("session_id", "x-gateway-session"),
                ("language", "x-language"), ("assessment_utterance", "x-assessment-utterance"))})
        payload_logging = True  # full messages go to the trace file only

    def observe(kind: str, main: bool = False, **fields) -> None:
        record = {
            "event": kind,
            "service": "asr",
            "request_id": request_id,
            "elapsed_ms": round((time.monotonic() - started_at) * 1000, 3),
            **fields,
        }
        if dss_logging is not None:
            # session_id is the gateway's session; this service's own id keeps its own name.
            own = record.pop("session_id", None) or (session.state.session_id if session is not None else None)
            if own is not None:
                record["service_session_id"] = own
            log.info("%s", kind, extra={"observation": record, "channel": "main" if main else "trace"})
            return
        record["request_received_at"] = received_at
        record["timestamp"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        if session is not None:
            record.setdefault("session_id", session.state.session_id)
        log.info("%s", json.dumps(record, ensure_ascii=False), extra={"observation": record})

    def observe_main(event: dict, metrics: dict) -> None:
        """Compact main-log line for session start/end, each final, and each error message once."""
        kind = event["type"]
        if kind == "final_transcript":
            observe("final", main=True, **{k: event.get(k) for k in (
                "utterance_id", "t", "text", "text_no_itn", "source", "retried", "retry_s", "attempts")}, **metrics)
        elif kind in ("session_started", "session_ended"):
            observe("session.start" if kind == "session_started" else "session.end", main=True,
                    **{k: v for k, v in event.items() if k not in ("type", "session_id", "request_id", "sequence")})
        elif kind == "error":
            message = str(event.get("message"))
            errors[message] = errors.get(message, 0) + 1
            if errors[message] == 1:
                observe("error", main=True, message=message)

    async def send(event: dict, **metrics) -> None:
        event = {**event, "request_id": request_id}
        await socket.send_json(event)
        fields = {"type": event["type"], **metrics}
        for key in ("session_id", "sequence", "utterance_id", "source", "retried"):
            if key in event:
                fields[key] = event[key]
        if payload_logging:
            fields["payload"] = event
        observe("asr.websocket.send", **fields)
        if dss_logging is not None:
            observe_main(event, metrics)

    await socket.accept(headers=[(b"x-request-id", request_id.encode("ascii"))])
    observe("asr.websocket.accept", path=socket.url.path)
    if pipeline is None:
        await send({"type": "error", "message": "model not loaded"})
        await socket.close()
        observe("asr.websocket.close", reason="model_not_loaded", audio_bytes=0, audio_frames=0)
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
        punctuation = _state["punctuation"]
        if punctuation is not None and event["type"] == "final_transcript":
            begin = time.monotonic()
            event["text"] = await punctuation.apply(event["text_itn"], live.language)
            await send(event, punctuation_stage_ms=round((time.monotonic() - begin) * 1000, 3))
        else:
            await send(event)

    try:
        while True:
            message = await socket.receive()
            if message.get("type") == "websocket.disconnect":
                close_reason = "client_disconnect"
                break

            data = message.get("bytes")
            if data is not None:
                audio_bytes += len(data)
                audio_frames += 1
                if session is None:
                    # Audio before any session.update: start with defaults
                    # rather than dropping the first frames on the floor.
                    session = LiveSession(pipeline.recognizer, pipeline.rc6, live, emit, request_id=request_id)
                    await session.start()
                await session.push(data)
                continue

            text = message.get("text")
            if not text:
                continue
            try:
                event = json.loads(text)
            except json.JSONDecodeError:
                observe("asr.websocket.invalid_json", message_bytes=len(text.encode("utf-8")))
                await send({"type": "error", "message": "invalid JSON"})
                continue
            if not isinstance(event, dict):
                observe("asr.websocket.invalid_event", payload_type=type(event).__name__)
                await send({"type": "error", "message": "expected a JSON object"})
                continue

            kind = event.get("type", "")
            metadata = {"type": kind if kind in (
                "session.update", "config", "commit", "input_audio_buffer.commit", "close", "session.close"
            ) else "unsupported"}
            if payload_logging:
                metadata["payload"] = event
            observe("asr.websocket.receive", **metadata)
            if kind in ("session.update", "config"):
                if session is not None:
                    await send({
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
                for field in ("pad_start_ms", "pad_end_ms"):
                    if field in body:
                        setattr(live, field, max(0, min(1000, int(body[field]))))
                session = LiveSession(pipeline.recognizer, pipeline.rc6, live, emit, request_id=request_id)
                await session.start()
            elif kind in ("commit", "input_audio_buffer.commit"):
                if session is not None:
                    await session.commit()
            elif kind in ("close", "session.close"):
                close_reason = "client_close"
                break
            else:
                await send({"type": "error", "message": "unsupported event: " + str(kind)})
    except WebSocketDisconnect:
        # The client vanished mid-utterance. Nothing to deliver, so drop the
        # tail rather than spend a decode nobody will receive.
        close_reason = "client_disconnect"
    except Exception:
        close_reason = "session_error"
        log.exception("realtime session failed request_id=%s", request_id)
        with contextlib.suppress(Exception):
            await send({"type": "error", "message": "session failed"})
    else:
        if session is not None and close_reason == "client_close":
            try:
                await session.finish()
            except Exception:
                close_reason = "finalization_error"
                log.exception("realtime finalization failed request_id=%s", request_id)
    finally:
        if session is not None:
            await session.close()
        with contextlib.suppress(Exception):
            await socket.close()
        observe("asr.websocket.close", main=close_reason not in ("client_close", "client_disconnect"), reason=close_reason,
                audio_bytes=audio_bytes, audio_frames=audio_frames,
                session_id=session.state.session_id if session is not None else None)
        for message, count in errors.items():
            if count > 1:
                observe("error_repeated", main=True, message=message, count=count)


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
        ws_ping_interval=100, ws_ping_timeout=100,  # long silences must not drop the socket
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
