# SPDX-License-Identifier: Apache-2.0
"""The standalone bridge for relaying ASR and translation events.

Why a bridge at all, rather than a listener on the ASR socket: an ASR session
belongs to whoever opened it and is driven by the audio pushed into it. There
is no transcript bus and no way to subscribe to somebody else's session, so a
process that merely connects to the ASR port gets an empty session of its own
and waits forever. Transcripts come out of the socket the audio went in.

So this process sits in the path. It relays audio up to the ASR unchanged,
relays the ASR's events back down unchanged, and *additionally* forwards the
transcript events sideways to the translation service and relays its answers
down the same socket. A client that pointed at the ASR port gets everything it
used to get by pointing here instead, plus translation events it can ignore.

What this process does not do: interpret transcripts, hold translation state,
or run LA-2. All of that lives in the translation service, which is reachable
and testable without it.

From the deployment root, enable bridge.enabled in config.yaml and run
python3 deploy.py. With both upstreams ready, test with:

    python3 tests/test_bridge.py --config config.yaml --wav sample.wav

For direct development with the requirements installed:

    PYTHONPATH="$PWD/common:$PWD/bridge" \
      TRANSLATE_ORCHESTRATOR_ASR_URL=ws://127.0.0.1:9413/v1/realtime \
      TRANSLATE_ORCHESTRATOR_TRANSLATION_URL=ws://127.0.0.1:9414/v1/translation \
      TRANSLATE_ORCHESTRATOR_PORT=9415 python3 -m indic_translate_stream.orchestrator.app
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
import time
from typing import Any, Optional

try:
    from fastapi import FastAPI, WebSocket, WebSocketDisconnect
    from fastapi.responses import JSONResponse
    import uvicorn
except ImportError:  # pragma: no cover - deployment-only path
    sys.exit("pip install -r requirements.txt")

from ..config import Config
from ..core import events as ev
from asr_observability import TransportObservability

from ..logging_setup import configure as configure_logging
from .clients import AsrConnection, TranslationConnection, UpstreamUnavailable
from .combine import Combiner

log = logging.getLogger("translate.bridge")

app = FastAPI(title="indic-translate-stream bridge", version="0.1.0")
app.add_middleware(TransportObservability, service="bridge")
_state: dict[str, Any] = {"config": None}

#: Transcript events worth forwarding to the translation service. Everything
#: else the ASR emits is still relayed to the client, just not translated.
FORWARDED = frozenset(
    {
        ev.SESSION_STARTED,
        ev.PARTIAL_TRANSCRIPT,
        ev.ENDPOINT_DETECTED,
        ev.FINAL_TRANSCRIPT,
        ev.SESSION_ENDED,
    }
)


def _config() -> Config:
    config = _state["config"]
    if config is None:  # pragma: no cover
        config = Config.load()
        _state["config"] = config
    return config


@app.get("/health")
async def health() -> JSONResponse:
    config = _config()
    return JSONResponse(
        {
            "status": "ok",
            "asr_url": config.orchestrator.asr_url,
            "translation_url": config.orchestrator.translation_url,
        }
    )


@app.websocket("/v1/realtime")
async def realtime(socket: WebSocket) -> None:
    """PCM16 in; ASR events and translation events out.

    Client -> server
      {"type":"session.update","session":{...}}   optional, must precede audio
      binary frames                               raw PCM16 at sample_rate
      {"type":"commit"}                           force an utterance boundary
      {"type":"close"}                            flush the tail and end

    Everything the ASR sends is relayed verbatim, so this is a drop-in
    replacement for pointing at the ASR port directly.

    Send {"output": "combined"} in session.update to get one object per update
    carrying both the transcript and the translation, instead of the two
    streams relayed separately. See orchestrator/combine.py.
    """
    config = _config()
    await socket.accept()
    bridge = _Bridge(config, socket)
    try:
        await bridge.run()
    except WebSocketDisconnect:
        log.info("bridge client disconnected")
    except Exception:
        log.exception("bridge session failed")
        with contextlib.suppress(Exception):
            await socket.send_json({"type": "error", "message": "session failed"})
    finally:
        await bridge.aclose()
        with contextlib.suppress(Exception):
            await socket.close()


class _Bridge:
    def __init__(self, config: Config, client: WebSocket) -> None:
        self.config = config
        self.client = client
        self.asr: Optional[AsrConnection] = None
        self.translation: Optional[TranslationConnection] = None
        self._tasks: list[asyncio.Task] = []
        self._send_lock = asyncio.Lock()
        self._started_at = time.monotonic()
        self._session_overrides: dict = {}
        self.output_mode = config.orchestrator.output_mode
        self.combiner: Optional[Combiner] = None
        self._overdue_task: Optional[asyncio.Task] = None

    # ------------------------------------------------------------- relay --

    async def _to_client(self, event: dict) -> None:
        async with self._send_lock:
            await self.client.send_json(event)

    async def run(self) -> None:
        while True:
            message = await self.client.receive()
            if message.get("type") == "websocket.disconnect":
                return

            data = message.get("bytes")
            if data is not None:
                if self.asr is None:
                    # Audio before any session.update: open with the configured
                    # defaults rather than dropping the opening frames.
                    await self._open()
                await self.asr.send_audio(data)
                continue

            text = message.get("text")
            if not text:
                continue
            try:
                event = json.loads(text)
            except json.JSONDecodeError:
                await self._to_client({"type": "error", "message": "invalid JSON"})
                continue

            kind = event.get("type", "")
            if kind in ("session.update", "config"):
                if self.asr is not None:
                    await self._to_client(
                        {
                            "type": "error",
                            "message": "session configuration cannot change after audio starts",
                        }
                    )
                    continue
                self._session_overrides = event.get("session") or {}
                requested = self._session_overrides.get("output")
                if requested in ("events", "combined", "both"):
                    self.output_mode = requested
                elif requested is not None:
                    await self._to_client(
                        {
                            "type": "error",
                            "message": "output must be events, combined or both",
                        }
                    )
                    continue
                await self._open()
            elif kind in ("commit", "input_audio_buffer.commit"):
                if self.asr is not None:
                    await self.asr.send_control({"type": "commit"})
            elif kind in ("close", "session.close"):
                # The tail of the session is the part that matters: close is
                # what makes the ASR emit the last final, and that final is
                # what the authoritative translation is made from. Returning
                # here would cancel the relay before any of it arrived.
                if self.asr is not None:
                    await self.asr.send_control({"type": "close"})
                    await self._drain()
                return
            else:
                await self._to_client(
                    {"type": "error", "message": "unsupported event: " + kind}
                )

    # -------------------------------------------------------- lifecycle ---

    async def _open(self) -> None:
        settings = self.config.orchestrator
        overrides = self._session_overrides
        self.asr = AsrConnection(
            settings.asr_url,
            language=overrides.get("language") or settings.asr_language,
            sample_rate=int(overrides.get("sample_rate") or settings.asr_sample_rate),
            endpointing=bool(overrides.get("endpointing", settings.asr_endpointing)),
            endpointing_ms=int(
                overrides.get("endpointing_ms") or settings.asr_endpointing_ms
            ),
        )
        await self.asr.open()
        if self.output_mode in ("combined", "both"):
            self.combiner = Combiner()
            self._overdue_task = asyncio.create_task(
                self._watch_overdue(), name="combined-overdue"
            )
        # Translation is connected before the ASR relay starts. The ASR sends
        # session_started the moment it is configured, and a relay running
        # against a half-built translation connection would tear that
        # connection down on the very first event.
        await self._open_translation(overrides)
        self._tasks.append(asyncio.create_task(self._pump_asr(), name="pump-asr"))

    async def _open_translation(self, overrides: dict) -> None:
        settings = self.config.orchestrator
        session = {
            "target_language": overrides.get("target_language")
            or self.config.language.target,
        }
        for key in ("partials", "min_tokens", "min_request_interval_ms"):
            if key in overrides:
                session[key] = overrides[key]
        connection = TranslationConnection(
            settings.translation_url,
            session=session,
            open_timeout_s=settings.translation_connect_timeout_s,
        )
        try:
            # Opened before it is published, so nothing can relay into a
            # connection that has no socket yet.
            await connection.open()
        except UpstreamUnavailable as error:
            if not settings.degrade_without_translation:
                raise
            # Transcription still works. Say so once, loudly, rather than
            # failing a session the user could still have used.
            log.error("translation unavailable, continuing without it: %s", error)
            await self._to_client(
                {
                    "type": ev.TRANSLATION_ERROR,
                    "message": "translation service unavailable; transcription continues",
                    "recoverable": True,
                }
            )
            return
        self.translation = connection
        self._tasks.append(
            asyncio.create_task(self._pump_translation(), name="pump-translation")
        )

    # ------------------------------------------------------------ pumps ---

    async def _pump_asr(self) -> None:
        """ASR events: down to the client verbatim, sideways to translation."""
        assert self.asr is not None
        try:
            async for event in self.asr.events():
                if self._relay_raw:
                    await self._to_client(event)
                if self.combiner is not None:
                    combined = self.combiner.on_asr(event)
                    if combined is not None:
                        await self._to_client(combined)
                    # Deliberately no flush on session_ended: the ASR closes
                    # the session as soon as it has emitted the final
                    # transcript, and the translation of that transcript is
                    # still a few hundred milliseconds out. Flushing here
                    # would deliver every last utterance with a null
                    # translation. The flush belongs at the end of the drain,
                    # once the translation relay has finished too.
                if event.get("type") in FORWARDED and self.translation is not None:
                    try:
                        await self.translation.send(event)
                    except Exception as error:
                        # Translation died mid-session. Keep transcribing.
                        log.error("translation send failed: %s", error)
                        await self._drop_translation()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.error("ASR stream ended: %s", error)
            with contextlib.suppress(Exception):
                await self._to_client(
                    {"type": "error", "message": f"ASR stream ended: {error}"}
                )

    async def _pump_translation(self) -> None:
        assert self.translation is not None
        try:
            async for event in self.translation.events():
                if self._relay_raw:
                    await self._to_client(event)
                if self.combiner is not None:
                    combined = self.combiner.on_translation(event)
                    if combined is not None:
                        await self._to_client(combined)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.error("translation stream ended: %s", error)
            await self._drop_translation()

    async def _drain(self) -> None:
        """Wait for the tail: the ASR's last final, and its translation.

        The ASR pump ends when the ASR closes its side, which it does after
        ``session_ended``. The translation pump ends when the translation
        service closes after its own session summary. Bounded, because a
        wedged upstream must not hold the client's socket open forever.
        """
        settings = self.config.orchestrator
        pending = [task for task in self._tasks if not task.done()]
        if not pending:
            return
        done, still_running = await asyncio.wait(
            set(pending), timeout=settings.drain_timeout_s
        )
        if self.combiner is not None:
            for event in self.combiner.flush():
                await self._to_client(event)
        if still_running:
            log.warning(
                "drain timed out after %ss with %d relay task(s) still running",
                settings.drain_timeout_s,
                len(still_running),
            )

    @property
    def _relay_raw(self) -> bool:
        """Whether the client still wants the underlying events.

        In combined mode it does not: it asked for one object per update, and
        interleaving the raw events it was built from would make the stream
        ambiguous about which to render.
        """
        if self.output_mode == "combined":
            return False
        return self.config.orchestrator.forward_asr_events

    async def _watch_overdue(self) -> None:
        """Deliver final objects whose translation never arrived.

        A combined final cannot be sent in halves, so a translation that never
        lands would otherwise swallow the transcript with it.
        """
        timeout = self.config.orchestrator.combined_final_timeout_s
        try:
            while True:
                await asyncio.sleep(1.0)
                if self.combiner is None:
                    return
                for event in self.combiner.overdue(timeout):
                    await self._to_client(event)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("overdue watcher failed")

    async def _drop_translation(self) -> None:
        if self.translation is None:
            return
        connection, self.translation = self.translation, None
        await connection.aclose()
        if self.combiner is not None:
            # Nothing is coming for the held transcripts now.
            for event in self.combiner.overdue(0.0):
                await self._to_client(event)
        with contextlib.suppress(Exception):
            await self._to_client(
                {
                    "type": ev.TRANSLATION_ERROR,
                    "message": "translation service disconnected; transcription continues",
                    "recoverable": True,
                }
            )

    async def aclose(self) -> None:
        if self._overdue_task is not None:
            self._overdue_task.cancel()
            await asyncio.gather(self._overdue_task, return_exceptions=True)
            self._overdue_task = None
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        if self.translation is not None:
            await self.translation.aclose()
            self.translation = None
        if self.asr is not None:
            await self.asr.aclose()
            self.asr = None
        log.info("bridge session closed after %.1fs", time.monotonic() - self._started_at)


def main(argv: Optional[list[str]] = None) -> int:
    config = Config.load(
        argv if argv is not None else sys.argv[1:], section="orchestrator"
    )
    configure_logging(config.orchestrator.log_level, config.orchestrator.json_logs)
    _state["config"] = config
    log.info("effective configuration %s", json.dumps(config.describe(), ensure_ascii=False))
    uvicorn.run(
        app,
        host=config.orchestrator.host,
        port=config.orchestrator.port,
        log_config=None,
        access_log=False,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
