# SPDX-License-Identifier: Apache-2.0
"""Upstream connections: the ASR service, and the translation service.

Both are plain WebSocket clients. The ASR one is deliberately thin -- it sends
what it is told and yields what comes back, with no interpretation. Anything
cleverer here would be this project modifying ASR behaviour by the back door,
which it is not allowed to do.
"""

from __future__ import annotations

import json
import logging
from asr_observability import connect_traced, observe
from typing import Any, AsyncIterator, Optional

try:
    from websockets.asyncio.client import connect as ws_connect
except ImportError:  # pragma: no cover - older websockets
    from websockets.client import connect as ws_connect  # type: ignore

log = logging.getLogger("translate.upstream")


class UpstreamUnavailable(RuntimeError):
    """The upstream could not be reached or went away mid-session."""


class AsrConnection:
    """A session on the existing ASR service. Unmodified protocol.

    The ``session.update`` sent on open is not optional. The ASR model is
    prompt-conditioned and has no server-side default language: an empty tag
    resolves to the "auto" prompt slot, which is a different set of weights
    than the hi-IN fine-tune. Configuration also freezes the moment audio
    starts, so it has to go first.
    """

    def __init__(
        self,
        url: str,
        *,
        language: str,
        sample_rate: int,
        endpointing: bool,
        endpointing_ms: int,
        open_timeout_s: float = 10.0,
    ) -> None:
        self.url = url
        self._session = {
            "language": language,
            "sample_rate": sample_rate,
            "endpointing": endpointing,
            "endpointing_ms": endpointing_ms,
        }
        self._open_timeout_s = open_timeout_s
        self._socket: Optional[Any] = None

    async def open(self) -> None:
        try:
            self._socket = await connect_traced(ws_connect, self.url, open_timeout=self._open_timeout_s)
            await self._socket.send(
                json.dumps({"type": "session.update", "session": self._session})
            )
        except Exception as error:
            raise UpstreamUnavailable(f"ASR at {self.url}: {error}") from error
        log.info("ASR session opened at %s (%s)", self.url, self._session["language"])

    async def send_audio(self, pcm16: bytes) -> None:
        if self._socket is None:
            raise UpstreamUnavailable("ASR connection is not open")
        await self._socket.send(pcm16)

    async def send_control(self, event: dict) -> None:
        """Forward a client control event unchanged (commit, close)."""
        if self._socket is None:
            raise UpstreamUnavailable("ASR connection is not open")
        await self._socket.send(json.dumps(event))

    async def events(self) -> AsyncIterator[dict]:
        if self._socket is None:
            raise UpstreamUnavailable("ASR connection is not open")
        async for message in self._socket:
            if isinstance(message, bytes):
                # The transcription protocol has no binary server events.
                continue
            try:
                payload = json.loads(message)
            except json.JSONDecodeError:
                log.warning("undecodable ASR message")
                continue
            if isinstance(payload, dict):
                observe("upstream.websocket.receive", upstream="asr", payload=payload)
                yield payload

    async def aclose(self) -> None:
        if self._socket is not None:
            try:
                await self._socket.close()
            finally:
                self._socket = None


class TranslationConnection:
    """A session on the translation service.

    Optional by design: when it is down, the bridge keeps relaying audio and
    ASR events. Transcription is the part of this service a user cannot work
    around; losing translation degrades the product, losing ASR breaks it.
    """

    def __init__(self, url: str, *, session: dict, open_timeout_s: float = 5.0) -> None:
        self.url = url
        self._session = session
        self._open_timeout_s = open_timeout_s
        self._socket: Optional[Any] = None

    @property
    def connected(self) -> bool:
        return self._socket is not None

    async def open(self) -> None:
        try:
            self._socket = await connect_traced(ws_connect, self.url, open_timeout=self._open_timeout_s)
            await self._socket.send(
                json.dumps({"type": "session.update", "session": self._session})
            )
        except Exception as error:
            self._socket = None
            raise UpstreamUnavailable(f"translation at {self.url}: {error}") from error
        log.info("translation session opened at %s", self.url)

    async def send(self, event: dict) -> None:
        if self._socket is None:
            raise UpstreamUnavailable("translation connection is not open")
        await self._socket.send(json.dumps(event, ensure_ascii=False))

    async def events(self) -> AsyncIterator[dict]:
        if self._socket is None:
            raise UpstreamUnavailable("translation connection is not open")
        async for message in self._socket:
            if isinstance(message, bytes):
                continue
            try:
                payload = json.loads(message)
            except json.JSONDecodeError:
                log.warning("undecodable translation message")
                continue
            if isinstance(payload, dict):
                observe("upstream.websocket.receive", upstream="translation", payload=payload)
                yield payload

    async def aclose(self) -> None:
        if self._socket is not None:
            try:
                await self._socket.close()
            finally:
                self._socket = None
