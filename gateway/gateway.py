"""One WebSocket gateway for streaming and batch ASR.

The public contract deliberately stays small: audio enters as PCM16 binary
frames and result snapshots leave as JSON.  Nemotron's retry policy remains in
the existing orchestrator; this service never decides between RC6, RC3-BP0,
or RC3-BP1 itself.

From the deployment root, run python3 deploy.py to start the stack, then:

    python3 tests/test_gateway.py --config config.yaml --wav sample.wav

For direct development with ASR and translation already running:

    PYTHONPATH="$PWD/common" GATEWAY_PORT=9416 python3 gateway/gateway.py
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import websockets
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from asr_observability import TransportObservability, connect_traced, current_request_id, observe, trace_headers


LOG = logging.getLogger("asr_gateway")
IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
SUPPORTED_TYPES = {"nemotron-streaming", "nemotron-batch", "bodhan-batch", "hi-batch"}


@dataclass(frozen=True)
class Settings:
    host: str = os.getenv("GATEWAY_HOST", "0.0.0.0")
    port: int = int(os.getenv("GATEWAY_PORT", "5020"))
    asr_ws_url: str = os.getenv("NEMOTRON_WS_URL", "ws://127.0.0.1:8090/v1/realtime")
    translate_ws_url: str = os.getenv(
        "TRANSLATE_WS_URL", "ws://127.0.0.1:8100/v1/translation"
    )
    translate_http_url: str = os.getenv(
        "TRANSLATE_HTTP_URL", "http://127.0.0.1:8100/v1/translate"
    )
    bodhan_url: str = os.getenv("BODHAN_URL", "http://127.0.0.1:8000")
    bodhan_api_key: str = os.getenv("BODHAN_API_KEY", "")
    bodhan_enabled: bool = os.getenv("BODHAN_ENABLED", "false").lower() in {"1", "true", "yes"}
    hi_asr_url: str = os.getenv("HI_ASR_URL", "http://127.0.0.1:5000/transcribe")
    hi_enabled: bool = os.getenv("HI_ENABLED", "false").lower() in {"1", "true", "yes"}
    storage: Path = Path(os.getenv("GATEWAY_STORAGE", "runtime/gateway"))
    max_session_bytes: int = int(os.getenv("GATEWAY_MAX_SESSION_MB", "200")) * 1024 * 1024
    endpointing_ms: int = int(os.getenv("GATEWAY_ENDPOINTING_MS", "800"))
    target_language: str = os.getenv("GATEWAY_TARGET_LANGUAGE", "eng_Latn")


SETTINGS = Settings()
SETTINGS.storage.mkdir(parents=True, exist_ok=True)
app = FastAPI(title="Hospital ASR Gateway", version="0.1.0")
app.add_middleware(TransportObservability, service="gateway", perimeter=True)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Restrict in production
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

class ProtocolError(ValueError):
    pass


def _event_log(event: str, **fields: Any) -> None:
    observe(event, **fields)


def _require_identifier(value: Any, name: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ProtocolError(f"{name} must be 1-128 characters: letters, numbers, ., _, :, or -")
    return value


def _join_translation(event: dict[str, Any]) -> str:
    """Indic Translate emits a stable prefix and a revisable tail."""
    stable = (event.get("stable_text") or "").strip()
    pending = (event.get("pending_text") or "").strip()
    return " ".join(part for part in (stable, pending) if part)


def _bodhan_language(language: str) -> str:
    """Bodhan accepts ISO language codes (``hi``), not BCP-47 tags (``hi-IN``)."""
    return language.replace("_", "-").split("-", 1)[0].lower()


def _pcm_to_wav(pcm_path: Path, wav_path: Path) -> None:
    with wave.open(str(wav_path), "wb") as out, pcm_path.open("rb") as source:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16_000)
        while chunk := source.read(1 << 20):
            out.writeframes(chunk)


class PcmSpool:
    """Disk-backed PCM accumulator; batch audio never has to live in RAM."""

    def __init__(self, settings: Settings, session_id: str) -> None:
        self.settings = settings
        self.settings.storage.mkdir(parents=True, exist_ok=True)
        self.pcm_path = settings.storage / f"{session_id}.pcm"
        self.wav_path = settings.storage / f"{session_id}.wav"
        self.size = 0

    def append(self, data: bytes) -> None:
        if self.size + len(data) > self.settings.max_session_bytes:
            raise ProtocolError("batch audio exceeds configured session size")
        with self.pcm_path.open("ab") as target:
            target.write(data)
        self.size += len(data)

    def build_wav(self) -> Path:
        if not self.size:
            raise ProtocolError("cannot commit a batch session with no audio")
        _pcm_to_wav(self.pcm_path, self.wav_path)
        return self.wav_path

    def cleanup(self) -> None:
        self.pcm_path.unlink(missing_ok=True)
        self.wav_path.unlink(missing_ok=True)


@dataclass
class PublicSession:
    assessment_id: str
    session_id: str
    language: str
    asr_type: str
    endpointing: bool
    next_utterance_id: int = 1
    active_utterance_id: int | None = None

    def active(self) -> int:
        if self.active_utterance_id is None:
            self.active_utterance_id = self.next_utterance_id
        return self.active_utterance_id

    def finish_active(self) -> int:
        current = self.active()
        self.next_utterance_id = current + 1
        self.active_utterance_id = None
        return current

    def result(
        self,
        utterance_id: int,
        text: str,
        translation: str,
        is_final: bool,
        *,
        raw_text: str | None = None,
        raw_translation: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "assessment_id": self.assessment_id,
            "session_id": self.session_id,
            "utterance_id": utterance_id,
            "text": text,
            "translation": translation,
            "is_final": is_final,
        }
        # Only ever passed for a final result -- raw_text/raw_translation are
        # the pre-ITN/pre-postprocessing values, and partials never go through
        # either step. Omitted rather than duplicated so a partial's shape
        # stays exactly what it was before this field existed.
        if raw_text is not None:
            body["raw_text"] = raw_text
        if raw_translation is not None:
            body["raw_translation"] = raw_translation
        return body


def _start_session(payload: dict[str, Any]) -> PublicSession:
    assessment_id = _require_identifier(payload.get("assessment_id"), "assessment_id")
    language = _require_identifier(payload.get("lang"), "lang")
    asr_type = payload.get("asr_type")
    if asr_type not in SUPPORTED_TYPES:
        raise ProtocolError(
            "asr_type must be nemotron-streaming, nemotron-batch, bodhan-batch, or hi-batch"
        )
    endpointing = bool(payload.get("endpointing", False))
    if asr_type != "nemotron-streaming" and endpointing:
        raise ProtocolError("endpointing is available only with nemotron-streaming")
    return PublicSession(
        assessment_id=assessment_id,
        session_id="gw-" + uuid.uuid4().hex,
        language=language,
        asr_type=asr_type,
        endpointing=endpointing,
    )


async def _send_error(socket: WebSocket, session: PublicSession | None, message: str) -> None:
    body: dict[str, Any] = {"type": "error", "message": message}
    if session:
        body.update({"assessment_id": session.assessment_id, "session_id": session.session_id})
    await socket.send_json(body)


async def _translate_once(text: str, session: PublicSession) -> tuple[str, str, str, str]:
    """Returns (display_text, translation, raw_text, raw_translation).

    ASR supplies the source text. Translation may apply optional cleanup
    to its output and includes the original translation when available.
    """
    if not text.strip():
        return "", "", "", ""
    body = {"text": text, "target_language": SETTINGS.target_language}
    async with httpx.AsyncClient(timeout=180.0) as client:
        response = await client.post(SETTINGS.translate_http_url, json=body, headers=trace_headers())
        observe("upstream.http.response", upstream="translation", status=response.status_code)
        response.raise_for_status()
    payload = response.json()
    translation = payload.get("translation")
    if not isinstance(translation, str):
        raise RuntimeError("translation service returned no translation")
    display_text = payload.get("text")
    if not isinstance(display_text, str):
        display_text = text
    raw_translation = payload.get("raw_translation")
    if not isinstance(raw_translation, str):
        raw_translation = translation
    return display_text, translation, text, raw_translation


async def _nemotron_batch(spool: PcmSpool, session: PublicSession) -> tuple[str, str | None]:
    """Read the completed PCM/WAV turn through Nemotron's batch interaction mode.

    The orchestrator still owns RC6/RC3 fallback and receives the request-level
    language.  The WAV exists as the collated batch artifact; PCM frames are
    replayed from it because this upstream API is a realtime WebSocket.
    """
    wav_path = await asyncio.to_thread(spool.build_wav)
    async with connect_traced(websockets.connect, SETTINGS.asr_ws_url, max_size=None) as asr:
        await asr.send(json.dumps({
            "type": "session.update",
            "session": {
                "sample_rate": 16_000,
                "language": session.language,
                "endpointing": False,
                "rc3_mode": "batch",
                "rc6_mode": "batch",
            },
        }))
        with wave.open(str(wav_path), "rb") as source:
            while frames := source.readframes(8_000):
                await asr.send(frames)
        await asr.send(json.dumps({"type": "commit"}))
        while True:
            raw = await asr.recv()
            event = json.loads(raw)
            observe("upstream.websocket.receive", upstream="asr", payload=event)
            if event.get("type") == "final_transcript":
                return str(event.get("text") or ""), event.get("text_no_itn")
            if event.get("type") == "error":
                raise RuntimeError(str(event.get("message") or "Nemotron batch error"))


async def _bodhan_batch(spool: PcmSpool, session: PublicSession) -> str:
    wav_path = await asyncio.to_thread(spool.build_wav)
    headers = trace_headers()
    if SETTINGS.bodhan_api_key:
        headers["X-API-Key"] = SETTINGS.bodhan_api_key
    async with httpx.AsyncClient(timeout=620.0) as client:
        # A normal file handle is a synchronous context manager; only the HTTP
        # client belongs in ``async with``.
        with wav_path.open("rb") as audio:
            response = await client.post(
                SETTINGS.bodhan_url.rstrip("/") + "/v1/transcriptions",
                headers=headers,
                data={
                    "lang": _bodhan_language(session.language),
                    "wait": "true",
                    "timeout": "600",
                    "source": "upload",
                },
                files={"file": ("utterance.wav", audio, "audio/wav")},
            )
        observe("upstream.http.response", upstream="bodhan", status=response.status_code)
        response.raise_for_status()
    payload = response.json()
    transcript = payload.get("transcript")
    if not isinstance(transcript, str):
        raise RuntimeError("Bodhan returned no transcript")
    return transcript


async def _hi_batch(spool: PcmSpool, session: PublicSession) -> str:
    """Call the fixed-Hindi IndicConformer Flask service from hi_service.py."""
    wav_path = await asyncio.to_thread(spool.build_wav)
    async with httpx.AsyncClient(timeout=620.0) as client:
        with wav_path.open("rb") as audio:
            response = await client.post(
                SETTINGS.hi_asr_url,
                headers=trace_headers(),
                files={"file": ("utterance.wav", audio, "audio/wav")},
            )
        observe("upstream.http.response", upstream="hindi_asr", status=response.status_code)
        response.raise_for_status()
    payload = response.json()
    transcript = payload.get("text")
    if not isinstance(transcript, str):
        raise RuntimeError("Hindi ASR service returned no text")
    return transcript


async def _run_batch(socket: WebSocket, public: PublicSession, spool: PcmSpool) -> None:
    utterance_id = public.active()
    started = time.monotonic()
    asr_raw_text = None
    try:
        if public.asr_type == "nemotron-batch":
            text, asr_raw_text = await _nemotron_batch(spool, public)
        elif public.asr_type == "bodhan-batch":
            text = await _bodhan_batch(spool, public)
        else:
            text = await _hi_batch(spool, public)
        display_text, translation, raw_text, raw_translation = await _translate_once(text, public)
        await socket.send_json(public.result(
            utterance_id, display_text, translation, True,
            raw_text=asr_raw_text if asr_raw_text is not None else raw_text, raw_translation=raw_translation,
        ))
        _event_log(
            "batch_complete",
            assessment_id=public.assessment_id,
            session_id=public.session_id,
            utterance_id=utterance_id,
            asr_type=public.asr_type,
            language=public.language,
            elapsed_s=round(time.monotonic() - started, 3),
        )
        public.finish_active()
    finally:
        spool.cleanup()


async def _stream(socket: WebSocket, public: PublicSession) -> None:
    """Proxy one client session directly to ASR and translation services.

    The former :8200 bridge remains useful for standalone testing but is not in
    this request path: this gateway performs the minimal event relay itself.
    """
    upstream_to_public: dict[int, int] = {}
    source_text: dict[int, str] = {}
    raw_source_text: dict[int, str] = {}
    translation_text: dict[int, str] = {}

    async with connect_traced(websockets.connect, SETTINGS.asr_ws_url, max_size=None) as asr, connect_traced(
        websockets.connect, SETTINGS.translate_ws_url, max_size=None
    ) as translator:
        await asr.send(json.dumps({
            "type": "session.update",
            "session": {
                "sample_rate": 16_000,
                "language": public.language,
                "endpointing": public.endpointing,
                "endpointing_ms": SETTINGS.endpointing_ms,
                "rc3_mode": "stream",
                "rc6_mode": "stream",
            },
        }))
        await translator.send(json.dumps({
            "type": "session.update",
            "session": {"target_language": SETTINGS.target_language},
        }))

        async def next_client() -> tuple[str, Any]:
            return "client", await socket.receive()

        async def next_asr() -> tuple[str, Any]:
            event = json.loads(await asr.recv())
            observe("upstream.websocket.receive", upstream="asr", payload=event)
            return "asr", event

        async def next_translation() -> tuple[str, Any]:
            event = json.loads(await translator.recv())
            observe("upstream.websocket.receive", upstream="translation", payload=event)
            return "translation", event

        tasks = {
            asyncio.create_task(next_client()),
            asyncio.create_task(next_asr()),
            asyncio.create_task(next_translation()),
        }
        closing = False
        try:
            while tasks:
                done, _ = await asyncio.wait(
                    tasks, timeout=180 if closing else None, return_when=asyncio.FIRST_COMPLETED
                )
                if not done:
                    observe("gateway.drain_timeout")
                    return
                for task in done:
                    tasks.remove(task)
                    origin, event = await task
                    if origin == "client":
                        if event.get("type") == "websocket.disconnect":
                            return
                        data = event.get("bytes")
                        if data is not None:
                            public.active()
                            await asr.send(data)
                        elif event.get("text"):
                            control = json.loads(event["text"])
                            kind = control.get("type")
                            if kind == "commit":
                                await asr.send(json.dumps({"type": "commit"}))
                            elif kind == "close":
                                closing = True
                                await asr.send(json.dumps({"type": "close"}))
                            else:
                                await _send_error(socket, public, "expected binary PCM, commit, or close")
                        if not closing:
                            tasks.add(asyncio.create_task(next_client()))
                    elif origin == "asr":
                        kind = event.get("type")
                        if kind in {"partial_transcript", "endpoint_detected", "final_transcript"}:
                            await translator.send(json.dumps(event, ensure_ascii=False))
                        if kind == "partial_transcript":
                            utterance_id = public.active()
                            text = str(event.get("text") or "")
                            source_text[utterance_id] = text
                            await socket.send_json(public.result(
                                utterance_id, text, translation_text.get(utterance_id, ""), False
                            ))
                        elif kind == "final_transcript":
                            upstream_id = int(event.get("utterance_id", 0))
                            utterance_id = public.finish_active()
                            upstream_to_public[upstream_id] = utterance_id
                            source_text[utterance_id] = str(event.get("text") or "")
                            if isinstance(event.get("text_no_itn"), str):
                                raw_source_text[utterance_id] = event["text_no_itn"]
                        elif kind == "error":
                            await _send_error(socket, public, str(event.get("message") or "Nemotron error"))
                        elif kind == "session_ended" and closing:
                            await translator.send(json.dumps(event))
                            continue
                        tasks.add(asyncio.create_task(next_asr()))
                    else:
                        kind = event.get("type")
                        upstream_id = event.get("asr_utterance_id")
                        if upstream_id is None:
                            upstream_id = event.get("utterance_id")
                        utterance_id = upstream_to_public.get(int(upstream_id or 0))
                        if utterance_id is None:
                            utterance_id = public.active()
                        if kind == "translation_partial":
                            translation_text[utterance_id] = _join_translation(event)
                            await socket.send_json(public.result(
                                utterance_id,
                                source_text.get(utterance_id, str(event.get("source_text") or "")),
                                translation_text[utterance_id],
                                False,
                            ))
                        elif kind == "translation_final":
                            text = str(event.get("source_text") or source_text.get(utterance_id, ""))
                            translation = str(event.get("translation") or "")
                            raw_text = raw_source_text.get(
                                utterance_id, str(event.get("raw_text") or source_text.get(utterance_id, ""))
                            )
                            raw_translation = str(event.get("raw_translation") or "")
                            await socket.send_json(public.result(
                                utterance_id, text, translation, True,
                                raw_text=raw_text, raw_translation=raw_translation,
                            ))
                            _event_log(
                                "stream_final",
                                assessment_id=public.assessment_id,
                                session_id=public.session_id,
                                utterance_id=utterance_id,
                                language=public.language,
                            )
                        elif kind == "translation_session_ended" and closing:
                            return
                        elif kind == "translation_error":
                            await _send_error(socket, public, str(event.get("message") or "translation error"))
                        tasks.add(asyncio.create_task(next_translation()))
        finally:
            for task in tasks:
                task.cancel()


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


async def _probe(client: httpx.AsyncClient, name: str, url: str) -> tuple[str, dict[str, Any]]:
    """Return an intentionally small, secret-free upstream readiness result."""
    began = time.monotonic()
    try:
        response = await client.get(url)
        elapsed_ms = round((time.monotonic() - began) * 1000)
        detail: dict[str, Any] = {
            "ok": response.is_success,
            "http_status": response.status_code,
            "latency_ms": elapsed_ms,
        }
        if response.is_success:
            try:
                payload = response.json()
            except ValueError:
                payload = None
            if isinstance(payload, dict) and "status" in payload:
                detail["reported_status"] = payload["status"]
        else:
            detail["detail"] = response.text[:300]
        return name, detail
    except httpx.HTTPError as error:
        return name, {"ok": False, "error": type(error).__name__, "detail": str(error)[:300]}


def _url_origin(url: str) -> str:
    """The readiness paths live at each upstream's origin, not below /v1."""
    match = re.match(r"^(?:ws|http)s?://[^/]+", url)
    if not match:
        raise RuntimeError("invalid configured URL: " + url)
    return match.group(0).replace("ws://", "http://", 1).replace("wss://", "https://", 1)


@app.get("/readyz")
async def readyz() -> JSONResponse:
    """Readiness of everything required by the currently enabled gateway paths."""
    checks: list[tuple[str, str]] = [
        ("nemotron_orchestrator", _url_origin(SETTINGS.asr_ws_url) + "/ready"),
        ("translation_service", _url_origin(SETTINGS.translate_ws_url) + "/health"),
    ]
    if SETTINGS.bodhan_enabled:
        checks.append(("bodhan", SETTINGS.bodhan_url.rstrip("/") + "/readyz"))
    else:
        checks.append(("bodhan", {"ok": None, "state": "disabled"}))
    if SETTINGS.hi_enabled:
        checks.append(("hindi_batch_asr", SETTINGS.hi_asr_url.rsplit("/", 1)[0] + "/health"))
    else:
        checks.append(("hindi_batch_asr", {"ok": None, "state": "disabled"}))

    async with httpx.AsyncClient(timeout=5.0) as client:
        probes = await asyncio.gather(*(
            _probe(client, name, url) for name, url in checks if isinstance(url, str)
        ))
    services = dict(probes)
    for name, value in checks:
        if isinstance(value, dict):
            services[name] = value
    required_ok = all(
        services[name].get("ok") is True
        for name in ("nemotron_orchestrator", "translation_service")
    )
    return JSONResponse(
        {
            "status": "ready" if required_ok else "not_ready",
            "services": services,
        },
        status_code=200 if required_ok else 503,
    )


@app.websocket("/v1/asr")
async def asr_gateway(socket: WebSocket) -> None:
    await socket.accept()
    public: PublicSession | None = None
    spool: PcmSpool | None = None
    try:
        opening = await socket.receive_json()
        if opening.get("type") != "session.start":
            raise ProtocolError("the first message must be type=session.start")
        public = _start_session(opening)
        _event_log(
            "session_started",
            assessment_id=public.assessment_id,
            session_id=public.session_id,
            asr_type=public.asr_type,
            language=public.language,
        )
        await socket.send_json({
            "type": "session.started",
            "request_id": current_request_id(),
            "assessment_id": public.assessment_id,
            "session_id": public.session_id,
        })
        if public.asr_type == "nemotron-streaming":
            await _stream(socket, public)
            return

        spool = PcmSpool(SETTINGS, public.session_id)
        while True:
            incoming = await socket.receive()
            if incoming.get("type") == "websocket.disconnect":
                return
            if incoming.get("bytes") is not None:
                await asyncio.to_thread(spool.append, incoming["bytes"])
                public.active()
                continue
            raw = incoming.get("text")
            if not raw:
                continue
            control = json.loads(raw)
            if control.get("type") == "commit":
                await _run_batch(socket, public, spool)
                return
            if control.get("type") == "close":
                return
            await _send_error(socket, public, "expected binary PCM, commit, or close")
    except WebSocketDisconnect:
        return
    except (ProtocolError, json.JSONDecodeError) as error:
        await _send_error(socket, public, str(error))
    except Exception as error:
        LOG.exception("gateway failure")
        await _send_error(socket, public, "gateway processing failed: " + str(error))
    finally:
        if spool:
            spool.cleanup()
        if public:
            _event_log("session_closed", assessment_id=public.assessment_id, session_id=public.session_id)


if __name__ == "__main__":
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    uvicorn.run(app, host=SETTINGS.host, port=SETTINGS.port, access_log=False)
