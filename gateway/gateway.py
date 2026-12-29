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
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import websockets
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from asr_observability import TransportObservability, connect_traced, current_request_id, observe, trace_headers
import dss_logging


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
    max_active_sessions: int = int(os.getenv("GATEWAY_MAX_ACTIVE_SESSIONS", "0"))
    # Sessions over max_active_sessions wait, first come first served, up to
    # queue_timeout_s; what they send meanwhile is kept and replayed once they
    # are admitted. 0: no queue, a session over the cap is rejected at once.
    max_queued_sessions: int = int(os.getenv("GATEWAY_MAX_QUEUED_SESSIONS", "0"))
    queue_timeout_s: float = float(os.getenv("GATEWAY_QUEUE_TIMEOUT_S", "30"))
    # How long a streaming final transcript waits for its translation before
    # the gateway sends it anyway, with an empty translation and
    # translation_status "timeout". The transcript must never be held hostage
    # by a slow or stuck translator.
    final_translation_timeout_s: float = float(os.getenv("GATEWAY_FINAL_TRANSLATION_TIMEOUT_S", "5"))
    # Hard cap on the whole close handshake, from the client's "close" to the
    # gateway ending the session. Normally the session ends as soon as ASR has
    # finished and every final has gone out; this only bounds a stuck ASR.
    close_drain_timeout_s: float = float(os.getenv("GATEWAY_CLOSE_DRAIN_TIMEOUT_S", "10"))
    # The same budget for batch sessions, whose single utterance can be a whole
    # recording and so legitimately take longer to translate.
    batch_translation_timeout_s: float = float(os.getenv("GATEWAY_BATCH_TRANSLATION_TIMEOUT_S", "180"))
    # What a final carries as its translation when there is none: ASR heard
    # nothing, the model returned nothing, or translation failed / timed out.
    # translation_status says which. Partials are unaffected.
    no_translation_text: str = os.getenv("GATEWAY_NO_TRANSLATION_TEXT", "N/A")


SETTINGS = Settings()
if SETTINGS.max_active_sessions < 0 or SETTINGS.max_queued_sessions < 0:
    raise ValueError("GATEWAY_MAX_ACTIVE_SESSIONS and GATEWAY_MAX_QUEUED_SESSIONS must be >= 0")
if SETTINGS.queue_timeout_s <= 0:
    raise ValueError("GATEWAY_QUEUE_TIMEOUT_S must be > 0")
if min(SETTINGS.final_translation_timeout_s, SETTINGS.batch_translation_timeout_s,
       SETTINGS.close_drain_timeout_s) <= 0:
    raise ValueError("GATEWAY_FINAL_TRANSLATION_TIMEOUT_S, GATEWAY_BATCH_TRANSLATION_TIMEOUT_S and "
                     "GATEWAY_CLOSE_DRAIN_TIMEOUT_S must be > 0")
# What one queued session may send before it is admitted (about 8 min of PCM16).
QUEUE_HOLD_BYTES = 16 * 1024 * 1024


class Admission:
    """Session cap with a first-come-first-served wait queue (one event loop, no locks)."""

    def __init__(self, limit: int, max_queued: int) -> None:
        self.limit = limit
        self.max_queued = max_queued if limit else 0
        self.active = 0
        self.waiting: deque[asyncio.Future] = deque()

    def try_enter(self) -> bool:
        if not self.limit or (self.active < self.limit and not self.waiting):
            self.active += 1
            return True
        return False

    def can_queue(self) -> bool:
        return len(self.waiting) < self.max_queued

    def enqueue(self) -> asyncio.Future:
        ticket = asyncio.get_running_loop().create_future()
        self.waiting.append(ticket)
        return ticket

    def leave(self, ticket: asyncio.Future) -> None:
        """A queued session gives up. A slot granted to it meanwhile is passed on."""
        if ticket.done() and not ticket.cancelled():
            self.release()
            return
        ticket.cancel()
        try:
            self.waiting.remove(ticket)
        except ValueError:
            pass

    def release(self) -> None:
        self.active -= 1
        while self.waiting and self.active < self.limit:
            ticket = self.waiting.popleft()
            if not ticket.done():
                self.active += 1
                ticket.set_result(None)


ADMISSION = Admission(SETTINGS.max_active_sessions, SETTINGS.max_queued_sessions)


class QueuedSocket:
    """The client socket, replaying first what arrived while the session was queued."""

    def __init__(self, socket: WebSocket, held: deque, pending: asyncio.Task | None) -> None:
        self._socket = socket
        self._held = held
        self._pending = pending

    async def receive(self) -> dict[str, Any]:
        if self._held:
            return self._held.popleft()
        if self._pending is not None:
            pending, self._pending = self._pending, None
            return await pending
        return await self._socket.receive()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._socket, name)


async def _wait_in_queue(socket: WebSocket) -> tuple[str, deque, asyncio.Task | None]:
    """Wait for a session slot while keeping what the client sends.

    Returns ("admitted", held messages, a receive still in flight), or
    ("timeout" | "hold_full" | "gone", ...) after leaving the queue.
    """
    ticket = ADMISSION.enqueue()
    held: deque = deque()
    held_bytes = 0
    receive: asyncio.Task | None = None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SETTINGS.queue_timeout_s
    outcome = "timeout"
    try:
        while True:
            if receive is None:
                receive = asyncio.ensure_future(socket.receive())
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            done, _ = await asyncio.wait({ticket, receive}, timeout=remaining,
                                         return_when=asyncio.FIRST_COMPLETED)
            if receive in done:
                try:
                    message = receive.result()
                except Exception:
                    message = {"type": "websocket.disconnect"}
                receive = None
                if message.get("type") == "websocket.disconnect":
                    outcome = "gone"
                    break
                held.append(message)
                held_bytes += len(message.get("bytes") or b"") + len(message.get("text") or "")
                if held_bytes > QUEUE_HOLD_BYTES:
                    outcome = "hold_full"
                    break
            if ticket in done:
                return "admitted", held, receive
    except asyncio.CancelledError:
        ADMISSION.leave(ticket)
        raise
    ADMISSION.leave(ticket)
    if receive is not None:
        receive.cancel()
    return outcome, held, None
# Sockets to the ASR and translation services: no client keepalive pings.
# websockets' default (ping every 20 s, close if no pong within 20 s) drops a
# live session whenever an upstream is busy rather than dead; seen on
# spark-d341 with nemo-speech under 40 concurrent streams. Both upstreams are
# local, a dead one still closes the socket, and finals have their own deadline.
UPSTREAM_WS = {"max_size": None, "ping_interval": None}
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
    observe(event, main=True, **fields)


# The app opens one session per utterance, so utterance_id is 1 in each; this counts the
# sessions of an assessment (since the gateway started; entries idle a day are dropped).
_ASSESSMENT_UTTERANCES: dict[str, tuple[int, float]] = {}


def _next_assessment_utterance(assessment_id: str) -> int:
    now = time.monotonic()
    for key, (_, seen) in list(_ASSESSMENT_UTTERANCES.items()):
        if now - seen > 86_400:
            del _ASSESSMENT_UTTERANCES[key]
    count = _ASSESSMENT_UTTERANCES.get(assessment_id, (0, 0.0))[0] + 1
    _ASSESSMENT_UTTERANCES[assessment_id] = (count, now)
    return count


class SessionLog:
    """Main-log lines of one session, named by stream so each can be grepped on its own:
    asr.* what came from ASR (Hindi, only when it changes; asr.no_change per stretch without new text),
    nmt.* what came from translation (English, only when it changes),
    kiosk.* what the kiosk received (text + translation, only when either changes; one kiosk.final
    per utterance), session.* and error lines as before. Each error message is logged once."""

    def __init__(self) -> None:
        self.started = time.monotonic()
        self.span: dict[int, list[Any]] = {}  # utterance -> [text, from_t, to_t, repeats]
        self.partials = self.quiet = self.finals = self.nmt_partials = self.kiosk_partials = 0
        self.errors: dict[str, int] = {}
        self.asr_final: dict[int, dict[str, Any]] = {}
        self.last_t: dict[int, Any] = {}  # utterance -> audio time of the latest ASR partial
        self.nmt_last: dict[int, str] = {}
        self.kiosk_last: dict[int, tuple[str, str]] = {}

    def partial(self, utterance_id: int, t: Any, text: str) -> None:
        self.last_t[utterance_id] = t
        span = self.span.get(utterance_id)
        if span is not None and span[0] == text:
            span[2], span[3] = t, span[3] + 1
            return
        self.close_span(utterance_id)
        self.span[utterance_id] = [text, t, t, 0]
        if text:
            self.partials += 1
            _event_log("asr.partial", utterance_id=utterance_id, t=t, text=text)

    def close_span(self, utterance_id: int) -> None:
        span = self.span.pop(utterance_id, None)
        if span is not None and (span[3] or not span[0]):
            self.quiet += 1
            _event_log("asr.no_change", utterance_id=utterance_id, from_t=span[1], to_t=span[2],
                       partials=span[3] + 1, text=span[0])

    def nmt_partial(self, utterance_id: int, translation: str) -> None:
        if translation and translation != self.nmt_last.get(utterance_id):
            self.nmt_last[utterance_id] = translation
            self.nmt_partials += 1
            _event_log("nmt.partial", utterance_id=utterance_id, t=self.last_t.get(utterance_id), translation=translation)

    def kiosk_partial(self, utterance_id: int, body: dict[str, Any]) -> None:
        shown = (str(body.get("text") or ""), str(body.get("translation") or ""))
        if any(shown) and shown != self.kiosk_last.get(utterance_id):
            self.kiosk_last[utterance_id] = shown
            self.kiosk_partials += 1
            _event_log("kiosk.partial", utterance_id=utterance_id, t=self.last_t.get(utterance_id),
                       text=shown[0], translation=shown[1])

    def final_from_asr(self, utterance_id: int, event: dict[str, Any]) -> None:
        self.close_span(utterance_id)
        self.asr_final[utterance_id] = {
            "t": event.get("t"), "source": event.get("source"), "retried": event.get("retried"),
            "received": time.monotonic(),
        }

    def final(self, utterance_id: int, body: dict[str, Any], *, tail_after_close: bool) -> None:
        self.finals += 1
        asr = self.asr_final.pop(utterance_id, {})
        received = asr.pop("received", None)
        fields = {k: body.get(k) for k in ("text", "raw_text", "translation", "translation_status", "translation_error")}
        _event_log("kiosk.final", utterance_id=utterance_id, **fields, **asr,
                   translation_ms=round((time.monotonic() - received) * 1000) if received else None,
                   **({"tail_after_close": True} if tail_after_close else {}))

    def error(self, message: str) -> None:
        self.errors[message] = self.errors.get(message, 0) + 1
        if self.errors[message] == 1:
            observe("error", main=True, message=message)

    def end(self, utterances: int) -> None:
        for span in list(self.span):
            self.close_span(span)
        for message, count in self.errors.items():
            if count > 1:
                observe("error_repeated", main=True, message=message, count=count)
        _event_log("session.end", utterances=utterances, finals=self.finals, partials_logged=self.partials,
                   no_change_spans=self.quiet, nmt_partials=self.nmt_partials, kiosk_partials=self.kiosk_partials,
                   errors=sum(self.errors.values()),
                   duration_s=round(time.monotonic() - self.started, 3))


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
    log: SessionLog | None = None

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


def _final_translation(translation: str, source: str, status: str) -> tuple[str, str]:
    """A final never goes out with an empty translation.

    Returns (translation, status). An empty translation becomes
    SETTINGS.no_translation_text; an otherwise-"ok" status says why it was
    empty: "no_input" when ASR produced no text, "empty" when the model
    returned nothing. Failure statuses (timeout, error, unavailable) are kept.
    """
    if not source.strip():
        # Nothing was said: whatever the translator produced is not a translation.
        return SETTINGS.no_translation_text, "no_input" if status == "ok" else status
    if translation.strip():
        return translation, status
    if status == "ok":
        status = "empty"
    return SETTINGS.no_translation_text, status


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
    async with connect_traced(websockets.connect, SETTINGS.asr_ws_url, **UPSTREAM_WS) as asr:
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
        status, error_detail = "ok", None
        try:
            display_text, translation, raw_text, raw_translation = await asyncio.wait_for(
                _translate_once(text, public), SETTINGS.batch_translation_timeout_s
            )
        except Exception as error:
            # The transcript is still worth returning without its translation.
            status = "timeout" if isinstance(error, asyncio.TimeoutError) else "error"
            error_detail = f"{type(error).__name__}: {error}"[:300]
            observe("gateway.translation_fallback", mode="batch", translation_status=status, error=error_detail)
            display_text, translation, raw_text, raw_translation = text, "", text, ""
        translation, status = _final_translation(translation, text, status)
        body = public.result(
            utterance_id, display_text, translation, True,
            raw_text=asr_raw_text if asr_raw_text is not None else raw_text, raw_translation=raw_translation,
        )
        body["translation_status"] = status
        if error_detail:
            body["translation_error"] = error_detail
        await socket.send_json(body)
        _event_log(
            "kiosk.final",
            utterance_id=utterance_id,
            asr_type=public.asr_type,
            text=body.get("text"),
            raw_text=body.get("raw_text"),
            translation=translation,
            translation_status=status,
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
    # Every final transcript produces exactly one final result for the client:
    # from translation_final, or from the fallback below when the translation
    # times out, fails, or the translation socket is gone.
    finalized: set[int] = set()
    deadlines: dict[int, asyncio.Task] = {}
    translation_up = True

    async with connect_traced(websockets.connect, SETTINGS.asr_ws_url, **UPSTREAM_WS) as asr, connect_traced(
        websockets.connect, SETTINGS.translate_ws_url, **UPSTREAM_WS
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
            try:
                event = json.loads(await translator.recv())
            except (websockets.ConnectionClosed, OSError) as error:
                return "translation_down", f"{type(error).__name__}: {error}"[:300]
            observe("upstream.websocket.receive", upstream="translation", payload=event)
            return "translation", event

        async def final_deadline(utterance_id: int) -> tuple[str, Any]:
            await asyncio.sleep(SETTINGS.final_translation_timeout_s)
            return "deadline", utterance_id

        async def deliver_final(
            utterance_id: int,
            translation: str,
            status: str,
            *,
            text: str | None = None,
            raw_text: str | None = None,
            raw_translation: str = "",
            error: str | None = None,
        ) -> None:
            if utterance_id in finalized:
                if status == "ok":
                    # The fallback already went out; one final per utterance.
                    observe("gateway.translation_late", main=True, utterance_id=utterance_id)
                return
            finalized.add(utterance_id)
            timer = deadlines.pop(utterance_id, None)
            if timer is not None:
                timer.cancel()
                tasks.discard(timer)
            if text is None:
                text = source_text.get(utterance_id, "")
            if raw_text is None:
                raw_text = raw_source_text.get(utterance_id, text)
            translation, status = _final_translation(translation, text, status)
            body = public.result(
                utterance_id, text, translation, True, raw_text=raw_text, raw_translation=raw_translation
            )
            body["translation_status"] = status
            if error:
                body["translation_error"] = error
            await socket.send_json(body)
            if status != "ok":
                observe("gateway.translation_fallback", main=status != "no_input", mode="stream",
                        utterance_id=utterance_id, translation_status=status, error=error)
            if public.log:
                public.log.final(utterance_id, body, tail_after_close=closing and not body.get("text"))

        async def flush_pending(status: str, reason: str) -> None:
            for utterance_id in list(deadlines):
                await deliver_final(utterance_id, "", status, error=reason)

        async def mark_translation_down(reason: str) -> None:
            nonlocal translation_up
            if not translation_up:
                return
            translation_up = False
            observe("gateway.translation_down", main=True, error=reason)
            await flush_pending("unavailable", reason)

        async def to_translator(message: dict[str, Any]) -> None:
            if not translation_up:
                return
            try:
                await translator.send(json.dumps(message, ensure_ascii=False))
            except (websockets.ConnectionClosed, OSError) as error:
                await mark_translation_down(f"{type(error).__name__}: {error}"[:300])

        tasks = {
            asyncio.create_task(next_client()),
            asyncio.create_task(next_asr()),
            asyncio.create_task(next_translation()),
        }
        closing = False
        asr_ended = False
        loop = asyncio.get_running_loop()
        drain_until = 0.0
        try:
            while tasks:
                # ASR has sent its last final and each has had its answer (or
                # its deadline): nothing is left to wait for, so do not wait on
                # the translator's own session_ended, which a stuck one never sends.
                if closing and asr_ended and not deadlines:
                    return
                if closing and not drain_until:
                    drain_until = loop.time() + SETTINGS.close_drain_timeout_s
                done, _ = await asyncio.wait(
                    tasks,
                    timeout=max(0.0, drain_until - loop.time()) if closing else None,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    observe("gateway.drain_timeout", main=True)
                    await flush_pending("timeout", "translation did not finish before the session closed")
                    return
                for task in done:
                    # A deadline timer can be discarded by deliver_final while
                    # it is already in this done set.
                    if task not in tasks:
                        continue
                    tasks.remove(task)
                    origin, event = await task
                    if origin == "deadline":
                        await deliver_final(
                            event, "", "timeout",
                            error=f"no translation within {SETTINGS.final_translation_timeout_s:g}s",
                        )
                        continue
                    if origin == "translation_down":
                        await mark_translation_down(event)
                        if closing:
                            return
                        continue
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
                            await to_translator(event)
                        if kind == "partial_transcript":
                            utterance_id = public.active()
                            text = str(event.get("text") or "")
                            source_text[utterance_id] = text
                            if public.log:
                                public.log.partial(utterance_id, event.get("t"), text)
                            body = public.result(utterance_id, text, translation_text.get(utterance_id, ""), False)
                            await socket.send_json(body)
                            if public.log:
                                public.log.kiosk_partial(utterance_id, body)
                        elif kind == "final_transcript":
                            upstream_id = int(event.get("utterance_id", 0))
                            utterance_id = public.finish_active()
                            upstream_to_public[upstream_id] = utterance_id
                            if public.log:
                                public.log.final_from_asr(utterance_id, event)
                            source_text[utterance_id] = str(event.get("text") or "")
                            if isinstance(event.get("text_no_itn"), str):
                                raw_source_text[utterance_id] = event["text_no_itn"]
                            if translation_up:
                                timer = asyncio.create_task(final_deadline(utterance_id))
                                deadlines[utterance_id] = timer
                                tasks.add(timer)
                            else:
                                await deliver_final(
                                    utterance_id, "", "unavailable", error="translation service unavailable"
                                )
                        elif kind == "error":
                            message = str(event.get("message") or "Nemotron error")
                            if public.log:
                                public.log.error(message)
                            await _send_error(socket, public, message)
                        elif kind == "session_ended" and closing:
                            asr_ended = True
                            if not translation_up:
                                return
                            await to_translator(event)
                            if not translation_up:
                                return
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
                        if kind == "translation_partial" and utterance_id in finalized:
                            pass  # its final already went out; a preview now would regress it
                        elif kind == "translation_partial":
                            translation_text[utterance_id] = _join_translation(event)
                            if public.log:
                                public.log.nmt_partial(utterance_id, translation_text[utterance_id])
                            body = public.result(
                                utterance_id,
                                source_text.get(utterance_id, str(event.get("source_text") or "")),
                                translation_text[utterance_id],
                                False,
                            )
                            await socket.send_json(body)
                            if public.log:
                                public.log.kiosk_partial(utterance_id, body)
                        elif kind == "translation_final":
                            text = str(event.get("source_text") or source_text.get(utterance_id, ""))
                            translation = str(event.get("translation") or "")
                            raw_text = raw_source_text.get(
                                utterance_id, str(event.get("raw_text") or source_text.get(utterance_id, ""))
                            )
                            raw_translation = str(event.get("raw_translation") or "")
                            await deliver_final(
                                utterance_id, translation, "ok",
                                text=text, raw_text=raw_text, raw_translation=raw_translation,
                            )
                        elif kind == "translation_session_ended" and closing:
                            await flush_pending("error", "translation session ended without a final")
                            return
                        elif kind == "translation_error":
                            message = str(event.get("message") or "translation error")
                            # The engine tags a failed final with its utterance;
                            # answer that utterance now instead of waiting out
                            # the deadline. Session-level errors carry no id.
                            if (upstream_id is not None and event.get("is_final") is not False
                                    and utterance_id in deadlines):
                                await deliver_final(utterance_id, "", "error", error=message)
                            else:
                                await _send_error(socket, public, message)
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
            "sessions": {
                "active": ADMISSION.active,
                "queued": len(ADMISSION.waiting),
                "max_active": ADMISSION.limit,
                "max_queued": ADMISSION.max_queued,
                "queue_timeout_s": SETTINGS.queue_timeout_s,
            },
        },
        status_code=200 if required_ok else 503,
    )


@app.websocket("/v1/asr")
async def asr_gateway(socket: WebSocket) -> None:
    await socket.accept()
    public: PublicSession | None = None
    spool: PcmSpool | None = None
    admitted = False
    try:
        opening = await socket.receive_json()
        if opening.get("type") != "session.start":
            raise ProtocolError("the first message must be type=session.start")
        public = _start_session(opening)
        dss_logging.bind(assessment_id=public.assessment_id, session_id=public.session_id,
                         language=public.language)
        if not ADMISSION.try_enter():
            outcome = "queue_full"
            queued_at = time.monotonic()
            if ADMISSION.can_queue():
                observe("gateway.session_queued", main=True, position=len(ADMISSION.waiting) + 1,
                        active_sessions=ADMISSION.active, session_id=public.session_id)
                outcome, held, pending = await _wait_in_queue(socket)
            waited_ms = round((time.monotonic() - queued_at) * 1000)
            if outcome == "gone":
                observe("gateway.session_left_queue", main=True, waited_ms=waited_ms, session_id=public.session_id)
                return
            if outcome != "admitted":
                observe("gateway.session_rejected", main=True, reason=outcome, waited_ms=waited_ms,
                        active_sessions=ADMISSION.active, queued_sessions=len(ADMISSION.waiting),
                        max_active_sessions=ADMISSION.limit, max_queued_sessions=ADMISSION.max_queued)
                await socket.send_json({
                    "type": "error", "code": "server_busy", "message": "Gateway is at session capacity",
                    "request_id": current_request_id(),
                })
                await socket.close(code=1013)
                return
            observe("gateway.session_admitted", main=True, waited_ms=waited_ms, session_id=public.session_id)
            socket = QueuedSocket(socket, held, pending)  # type: ignore[assignment]
        admitted = True
        public.log = SessionLog()
        dss_logging.bind(assessment_utterance=_next_assessment_utterance(public.assessment_id))
        _event_log("session.start", asr_type=public.asr_type, endpointing=public.endpointing,
                   active_sessions=ADMISSION.active)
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
        if admitted:
            ADMISSION.release()
        if spool:
            spool.cleanup()
        if admitted and public:
            if public.log:
                public.log.end(public.next_utterance_id - 1)
            else:
                _event_log("session.end")


if __name__ == "__main__":
    import uvicorn

    dss_logging.setup("gateway")
    uvicorn.run(app, host=SETTINGS.host, port=SETTINGS.port, access_log=False, log_config=None)
