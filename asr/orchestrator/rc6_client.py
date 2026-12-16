# SPDX-License-Identifier: Apache-2.0
"""RC6 fallback client: an independent nemo-speech serve process over WebSocket.

Why WebSocket and not POST /v1/audio/transcriptions: the HTTP file endpoint
decodes through Recognizer::recognize, which routes normal-length audio to the
offline runner at the model's baked offline att_context_size. It ignores
asr.streaming.rnnt_right_context entirely, so an RC6 server reached that way
would not actually be running at right context 6. Only the realtime WebSocket
drives CacheStreamRunner.

Protocol (server/http/http_server.cpp:1100-1185):
  -> session.update              first message; config freezes once audio starts
  -> binary frames               raw PCM16 at the declared sample_rate
  -> input_audio_buffer.commit   flush the tail and finish the stream
  <- conversation.item.input_audio_transcription.delta      (incremental text)
  <- conversation.item.input_audio_transcription.completed  (final)
  <- input_audio_buffer.committed
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import time
from dataclasses import dataclass, field
from typing import List, Optional

try:
    import websockets
except ImportError:  # surfaced at startup, not mid-request
    websockets = None

# No client keepalive pings on the RC6 socket. websockets pings every 20 s and
# closes the connection if the pong takes longer than 20 s; an RC6 server that
# is busy (many concurrent streams) answers late, so the default turned "slow"
# into "stream dropped". Verified on spark-d341, 2026-12-10: 40 concurrent
# streams lost 6 to ConnectionClosedError with pings, none without. RC6 runs
# on localhost; a dead server still surfaces as a closed socket, and every
# wait on it is already bounded by its own timeout.
NO_KEEPALIVE_PING = None


class Rc6Unavailable(RuntimeError):
    """RC6 could not be reached, or the breaker is open. Not a client error."""


@dataclass
class Rc6Result:
    text: str
    elapsed_s: float
    finals: int = 0
    text_no_itn: Optional[str] = None


@dataclass
class CircuitBreaker:
    """Stops a dead RC6 from adding its full timeout to every empty-primary
    request. Opens after `threshold` consecutive failures, half-opens after
    `cooldown_s` so recovery needs no restart."""

    threshold: int = 5
    cooldown_s: float = 30.0
    _failures: int = field(default=0, init=False)
    _opened_at: float = field(default=0.0, init=False)

    @property
    def open(self) -> bool:
        if self._failures < self.threshold:
            return False
        if time.monotonic() - self._opened_at >= self.cooldown_s:
            return False  # half-open: allow one probe
        return True

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = 0.0

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.threshold:
            self._opened_at = time.monotonic()

    def state(self) -> str:
        if self.open:
            return "open"
        return "half-open" if self._failures >= self.threshold else "closed"


@dataclass
class Rc6Event:
    """One thing RC6 said: a revised partial, or a committed final."""

    is_final: bool
    text: str
    text_no_itn: Optional[str] = None


def join_pre_itn(parts: List[Optional[str]]) -> Optional[str]:
    if not parts or any(part is None for part in parts):
        return None
    return " ".join(part.strip() for part in parts if part).strip()


class Rc6LiveStream:
    """A persistent RC6 session fed incrementally.

    Rc6Client.transcribe posts a complete recording and waits; this keeps the
    socket open so audio can be pushed as it arrives and partials forwarded as
    they appear. Same protocol, different interaction mode -- which is the
    point: neither engine should be fixed to one or the other.

    Turn boundaries are the caller's, via commit(). RC6 is launched with its
    own endpointing disabled, and a forced boundary works regardless of that
    setting, so the caller's notion of a turn is the one that applies.
    """

    def __init__(self, url: str, sample_rate: int, language: str, frame_ms: int = 160,
                 request_id: str = ""):
        self.url = url
        self.sample_rate = sample_rate
        self.language = language
        self.frame_ms = frame_ms
        self.request_id = request_id
        self._socket = None
        self._reader = None
        self._events: "asyncio.Queue[Rc6Event]" = asyncio.Queue()
        self._partial = ""
        self._failure: Optional[str] = None

    async def open(self) -> None:
        if websockets is None:
            raise Rc6Unavailable("the websockets package is not installed")
        kwargs = {"max_size": None, "ping_interval": NO_KEEPALIVE_PING}
        # The header keyword was renamed across websockets releases.
        try:
            params = inspect.signature(websockets.connect).parameters
            name = ("additional_headers" if "additional_headers" in params
                    else "extra_headers" if "extra_headers" in params else None)
            if name:
                kwargs[name] = {"ngrok-skip-browser-warning": "true"}
        except (TypeError, ValueError):
            pass
        try:
            self._socket = await websockets.connect(self.url, **kwargs)
        except Exception as error:
            raise Rc6Unavailable("could not open RC6 stream: %s: %s"
                                 % (type(error).__name__, error))
        await self._socket.send(json.dumps({
            "type": "session.update",
            "session": {
                "sample_rate": self.sample_rate,
                "request_id": self.request_id,
                "language": self.language,
                "automatic_punctuation": True,
                "word_timestamps": False,
            },
        }))
        self._reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        try:
            async for raw in self._socket:
                if isinstance(raw, (bytes, bytearray)):
                    continue
                event = json.loads(raw)
                kind = event.get("type", "")
                if kind.endswith(".delta"):
                    # Deltas are incremental; with partial ITN the event also carries
                    # full snapshots (transcript = ITN, transcript_no_itn = spoken).
                    spoken = event.get("transcript_no_itn")
                    if isinstance(spoken, str):
                        self._partial = spoken
                        written = event.get("transcript") or spoken
                    else:
                        self._partial += event.get("delta", "")
                        written = self._partial
                    self._events.put_nowait(Rc6Event(False, written, self._partial))
                elif kind.endswith(".completed"):
                    self._partial = ""
                    self._events.put_nowait(
                        Rc6Event(True, (event.get("transcript") or "").strip(),
                                 event.get("transcript_no_itn")))
                elif kind == "error":
                    self._failure = (event.get("error") or {}).get("message", "RC6 error")
                    return
        except Exception as error:
            self._failure = "%s: %s" % (type(error).__name__, error)

    def _check(self) -> None:
        if self._failure:
            raise Rc6Unavailable(self._failure)

    async def push(self, pcm16: bytes) -> List[Rc6Event]:
        self._check()
        if not self._socket:
            raise Rc6Unavailable("RC6 stream is not open")
        frame = max(2, (self.sample_rate * self.frame_ms // 1000) * 2)
        for offset in range(0, len(pcm16), frame):
            await self._socket.send(pcm16[offset:offset + frame])
        return self.drain()

    def drain(self) -> List[Rc6Event]:
        out = []
        while not self._events.empty():
            out.append(self._events.get_nowait())
        return out

    async def commit(self, timeout: float = 10.0) -> List[Rc6Event]:
        """End the turn and wait for its final.

        RC6's commit resets its stream, so the next turn starts with fresh
        acoustic context. That is a real difference from the local recognizer,
        whose forced boundary keeps the encoder cache.
        """
        self._check()
        await self._socket.send(json.dumps({"type": "input_audio_buffer.commit"}))
        collected = []
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            self._check()
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise Rc6Unavailable("RC6 did not return a final within %.1fs" % timeout)
            try:
                event = await asyncio.wait_for(self._events.get(), timeout=remaining)
            except asyncio.TimeoutError:
                raise Rc6Unavailable("RC6 did not return a final within %.1fs" % timeout)
            collected.append(event)
            if event.is_final:
                return collected

    async def close(self) -> None:
        if self._reader and not self._reader.done():
            self._reader.cancel()
        if self._socket:
            with contextlib.suppress(Exception):
                await self._socket.close()
        self._socket = None


class Rc6Client:
    def __init__(self, config) -> None:
        self.config = config
        self.breaker = CircuitBreaker(
            threshold=config.breaker_threshold, cooldown_s=config.breaker_cooldown_s
        )
        self._slots = asyncio.Semaphore(max(1, config.max_concurrency))
        # config.url may list several RC6 instances, comma-separated. A
        # nemo-speech process decodes its streams one after another, so its
        # latency rises with streams-per-process long before the GPU is busy
        # (spark-d341, 2026-12-10: 20 streams on one process p95 1.59 s, the
        # same 20 split over two processes p95 0.22 s). Each new stream goes
        # to the instance with the fewest active streams.
        self.urls = [u.strip() for u in config.url.split(",") if u.strip()] or [config.url]
        self._active = {url: 0 for url in self.urls}

    def acquire_url(self) -> str:
        """Pick the least-loaded instance and count a stream against it."""
        url = min(self.urls, key=lambda u: self._active[u])
        self._active[url] += 1
        return url

    def release_url(self, url: str) -> None:
        if self._active.get(url, 0) > 0:
            self._active[url] -= 1

    def active_streams(self) -> dict:
        return dict(self._active)

    def _url(self, url: Optional[str] = None) -> str:
        url = url or self.urls[0]
        if url.startswith("https://"):
            url = "wss://" + url[len("https://"):]
        elif url.startswith("http://"):
            url = "ws://" + url[len("http://"):]
        if self.config.api_key:
            # Realtime routes accept the key as a query parameter; a WebSocket
            # handshake cannot carry an Authorization header from a browser,
            # and the server supports both.
            url += ("&" if "?" in url else "?") + "api_key=" + self.config.api_key
        return url

    async def transcribe(
        self, pcm16: bytes, sample_rate: int, language: str, request_id: str = ""
    ) -> Rc6Result:
        if websockets is None:
            raise Rc6Unavailable("the websockets package is not installed")
        if not self.config.enabled:
            raise Rc6Unavailable("RC6 is disabled by configuration")
        if self.breaker.open:
            raise Rc6Unavailable("RC6 circuit breaker is open")

        started = time.monotonic()
        try:
            async with self._slots:
                url = self.acquire_url()
                try:
                    text, finals, text_no_itn = await asyncio.wait_for(
                        self._run(pcm16, sample_rate, language, request_id, url),
                        timeout=self.config.timeout_s,
                    )
                finally:
                    self.release_url(url)
        except asyncio.TimeoutError:
            self.breaker.record_failure()
            raise Rc6Unavailable("RC6 timed out after %.1fs" % self.config.timeout_s)
        except Rc6Unavailable:
            self.breaker.record_failure()
            raise
        except Exception as error:
            self.breaker.record_failure()
            raise Rc6Unavailable("RC6 failed: %s: %s" % (type(error).__name__, error))

        self.breaker.record_success()
        return Rc6Result(text=text, elapsed_s=time.monotonic() - started, finals=finals,
                         text_no_itn=text_no_itn)

    async def _run(self, pcm16, sample_rate, language, request_id, url=None):
        frame_bytes = max(2, (sample_rate * self.config.frame_ms // 1000) * 2)
        finals: List[str] = []
        finals_no_itn: List[Optional[str]] = []
        partial = ""

        async with websockets.connect(self._url(url), max_size=None, ping_interval=NO_KEEPALIVE_PING) as socket:
            await socket.send(json.dumps({
                "type": "session.update",
                "session": {
                    "sample_rate": sample_rate,
                    "request_id": request_id,
                    "language": language,
                    "automatic_punctuation": True,
                    "word_timestamps": False,
                },
            }))

            async def receive() -> None:
                nonlocal partial
                async for raw in socket:
                    if isinstance(raw, (bytes, bytearray)):
                        continue
                    event = json.loads(raw)
                    kind = event.get("type", "")
                    if kind.endswith(".delta"):
                        # Deltas are incremental, not snapshots.
                        partial += event.get("delta", "")
                    elif kind.endswith(".completed"):
                        text = (event.get("transcript") or "").strip()
                        if text:
                            finals.append(text)
                            finals_no_itn.append(event.get("transcript_no_itn"))
                        partial = ""
                    elif kind == "input_audio_buffer.committed":
                        return
                    elif kind == "error":
                        message = (event.get("error") or {}).get("message", raw)
                        raise Rc6Unavailable("RC6 reported: %s" % message)

            reader = asyncio.create_task(receive())
            try:
                # Replay the recording as ordered frames. No pacing: RC6 is a
                # batch fallback, not a live microphone, and sleeping here would
                # add the clip's whole duration to the request.
                for offset in range(0, len(pcm16), frame_bytes):
                    if reader.done():
                        break
                    await socket.send(pcm16[offset:offset + frame_bytes])
                if not reader.done():
                    await socket.send(json.dumps({"type": "input_audio_buffer.commit"}))
                await reader
            finally:
                if not reader.done():
                    reader.cancel()

        return " ".join(finals).strip(), len(finals), join_pre_itn(finals_no_itn)

    def status(self) -> dict:
        return {
            "enabled": self.config.enabled,
            "mode": self.config.mode,
            "url": self.config.url,
            "breaker": self.breaker.state(),
        }
