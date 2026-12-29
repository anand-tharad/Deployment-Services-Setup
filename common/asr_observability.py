"""Transport tracing shared by the gateway, bridge, and translation services.

This module is imported by the services. Run its tests from the deployment root:

    python3 -m unittest discover -s common -p test_asr_observability.py

Use TRACE_LOG_PAYLOADS=1 on a service to include JSON message bodies. With dss_logging
(common/dss_logging.py) these lines go to the trace log; main=True ones also to the main log.
"""

import inspect
import json
import logging
import os
import re
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone

try:
    import dss_logging
except ImportError:  # images that copy only this file (bridge)
    dss_logging = None

# Session fields the gateway passes on, so ASR and translation lines carry them too.
CONTEXT_HEADERS = {"assessment_id": "X-Assessment-ID", "session_id": "X-Gateway-Session",
                   "language": "X-Language", "assessment_utterance": "X-Assessment-Utterance"}


@dataclass(frozen=True)
class Trace:
    request_id: str
    received_at: str
    started_at: float
    service: str


_trace = ContextVar("request_trace", default=None)
_logger = logging.getLogger("service.observability")
_identifier = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_health_paths = {"/health", "/ready", "/healthz", "/readyz"}


def trace_headers():
    trace = _trace.get()
    if trace is None:
        return {}
    headers = {"X-Request-ID": trace.request_id, "X-Request-Received-At": trace.received_at}
    if dss_logging is not None:
        for key, header in CONTEXT_HEADERS.items():
            value = dss_logging.context().get(key)
            if value is not None and _identifier.fullmatch(str(value)):
                headers[header] = str(value)
    return headers


def connect_traced(connect, url, **kwargs):
    headers = trace_headers()
    if headers:
        header_arg = "additional_headers" if "additional_headers" in inspect.signature(connect).parameters else "extra_headers"
        kwargs[header_arg] = headers
    return connect(url, **kwargs)


def current_request_id():
    trace = _trace.get()
    return trace.request_id if trace else ""


def payload_logging_enabled():
    return os.environ.get("TRACE_LOG_PAYLOADS") == "1"


def observe(event, *, payload=None, main=False, **fields):
    """A transport line; the full message goes in when payloads are on, or always with dss_logging
    (its trace file is the place for them)."""
    trace = _trace.get()
    if trace is None:
        return
    record = {
        "event": event,
        "service": trace.service,
        "request_id": trace.request_id,
        "elapsed_ms": round((time.monotonic() - trace.started_at) * 1000, 3),
        **fields,
    }
    if dss_logging is not None:
        # session_id in every line is the gateway session; a service's own id keeps its own name.
        own = record.get("session_id")
        bound = dss_logging.context().get("session_id")
        if own is not None and bound is not None and own != bound:
            record["service_session_id"] = record.pop("session_id")
    else:
        record["request_received_at"] = trace.received_at
        record["timestamp"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    if payload is not None and (payload_logging_enabled() or dss_logging is not None):
        record["payload"] = payload
    _logger.info("%s", event if dss_logging else json.dumps(record, ensure_ascii=False),
                 extra={"observation": record, "channel": "main" if main else "trace"})


def _decode_json(data):
    try:
        return json.loads(data)
    except (ValueError, UnicodeError):
        return None


class TransportObservability:
    def __init__(self, app, *, service, perimeter=False, main_types=()):
        self.app = app
        self.service = service
        self.perimeter = perimeter
        # Outgoing message types that also get a compact line in the main log: {type: event name},
        # or a list of types (event = type with its first "_" as ".").
        self.main_types = dict(main_types) if isinstance(main_types, dict) else {
            kind: kind.replace("_", ".", 1) for kind in main_types}

    async def __call__(self, scope, receive, send):
        protocol = scope["type"]
        path = scope.get("path", "")
        if protocol not in ("http", "websocket") or path in _health_paths:
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        incoming_id = headers.get(b"x-request-id", b"").decode("ascii", "ignore")
        request_id = incoming_id if not self.perimeter and _identifier.fullmatch(incoming_id) else uuid.uuid4().hex
        received_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        if not self.perimeter and request_id == incoming_id:
            try:
                upstream = datetime.fromisoformat(headers.get(b"x-request-received-at", b"").decode("ascii"))
                if upstream.tzinfo is not None:
                    received_at = upstream.astimezone(timezone.utc).isoformat(timespec="milliseconds")
            except (ValueError, UnicodeError):
                pass
        token = _trace.set(Trace(request_id, received_at, time.monotonic(), self.service))
        if dss_logging is not None:
            dss_logging.bind(request_id=request_id)
            if not self.perimeter:
                dss_logging.bind(**{key: headers.get(header.lower().encode(), b"").decode("utf-8", "ignore") or None
                                    for key, header in CONTEXT_HEADERS.items()})
        log_payloads = payload_logging_enabled() or dss_logging is not None
        json_request = b"application/json" in headers.get(b"content-type", b"")
        request_body = bytearray()
        response_body = bytearray()
        json_response = False
        audio_bytes = audio_frames = 0
        status = None
        close_code = None

        async def traced_receive():
            nonlocal audio_bytes, audio_frames, close_code
            message = await receive()
            kind = message["type"]
            if kind == "websocket.receive":
                if message.get("bytes") is not None:
                    audio_bytes += len(message["bytes"])
                    audio_frames += 1
                elif message.get("text") is not None:
                    payload = _decode_json(message["text"])
                    observe("websocket.receive", payload=payload,
                            message_type=payload.get("type") if log_payloads and isinstance(payload, dict) else None)
            elif kind == "websocket.disconnect":
                close_code = message.get("code")
                observe("websocket.disconnect", close_code=close_code)
            elif kind == "http.request" and log_payloads and json_request:
                request_body.extend(message.get("body", b""))
                if not message.get("more_body"):
                    observe("http.request", payload=_decode_json(request_body))
            return message

        async def traced_send(message):
            nonlocal status, json_response, close_code
            kind = message["type"]
            if kind in ("websocket.accept", "http.response.start"):
                response_headers = [
                    (key, value) for key, value in message.get("headers", []) if key.lower() != b"x-request-id"
                ]
                response_headers.append((b"x-request-id", request_id.encode("ascii")))
                message = {**message, "headers": response_headers}
                if kind == "http.response.start":
                    status = message["status"]
                    json_response = b"application/json" in dict(response_headers).get(b"content-type", b"")
            await send(message)
            if kind == "websocket.send" and message.get("text") is not None:
                payload = _decode_json(message["text"])
                fields = (
                    {key: payload[key] for key in ("type", "session_id", "sequence", "utterance_id", "is_final")
                     if key in payload and isinstance(payload[key], (str, int, bool))}
                    if isinstance(payload, dict) else {}
                )
                observe("websocket.send", payload=payload, **fields)
                if isinstance(payload, dict) and payload.get("type") in self.main_types:
                    observe(self.main_types[payload["type"]], main=True,
                            **{k: v for k, v in payload.items()
                               if k not in ("type", "session_id", "sequence") and isinstance(v, (str, int, float, bool))})
            elif kind == "websocket.close":
                close_code = message.get("code", close_code)
            elif kind == "http.response.body" and log_payloads and json_response:
                response_body.extend(message.get("body", b""))
                if not message.get("more_body"):
                    observe("http.response", payload=_decode_json(response_body), status=status)

        observe(f"{protocol}.start", path=path, method=scope.get("method"))
        try:
            await self.app(scope, traced_receive, traced_send)
        except Exception as error:
            observe(f"{protocol}.error", error_type=type(error).__name__)
            raise
        finally:
            observe(f"{protocol}.end", path=path, status=status, close_code=close_code,
                    audio_bytes=audio_bytes, audio_frames=audio_frames)
            _trace.reset(token)
