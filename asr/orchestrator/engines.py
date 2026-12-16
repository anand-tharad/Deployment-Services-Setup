# SPDX-License-Identifier: Apache-2.0
"""One interface over both recognizers, in either interaction mode.

Neither engine is fixed to streaming or batch. A "turn" is opened, fed audio,
and finished; what differs is whether partials appear while it is fed.

    stream   decode as audio arrives; partials are emitted during the turn
    batch    buffer the turn and decode once at the boundary; no partials

Two axes get confused, so to be explicit: this is the INTERACTION mode, not the
inference path. RC3 always decodes through the cache-aware streaming encoder
(nemo_speech_asr_streaming_recognize) and RC6 always through its realtime
WebSocket, in both modes. Neither ever uses the offline runner, which would
silently decode at the model's baked att_context_size and ignore the configured
right context. Batch here means "the caller hands over a whole turn", not
"the engine stops streaming internally".

Why keep batch at all when stream is strictly more informative: a batch turn
makes one decode call instead of one per audio chunk, which is cheaper per
turn, and it is the only sensible shape for a fallback, which is handed a turn
that has already ended.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, List, Optional

from rc6_client import Rc6LiveStream, Rc6Unavailable, join_pre_itn

STREAM = "stream"
BATCH = "batch"
MODES = (STREAM, BATCH)


@dataclass
class TurnResult:
    text: str = ""
    error: Optional[str] = None
    elapsed_s: float = 0.0
    # RC3 only: the encoder frames behind this turn, so a second decode at a
    # different penalty costs no encoder pass. None for RC6, whose frames live
    # in another process.
    prepared: object = None
    reused_encoding: bool = False
    text_no_itn: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def has_text(self) -> bool:
        return self.ok and bool(self.text.strip())


# --------------------------------------------------------------------- RC3


class Rc3Turn:
    """A turn on the in-process recognizer.

    `run` serialises every SDK call onto this session's single worker thread,
    because the C ABI documents a stream as driven by one caller thread.
    """

    def __init__(self, recognizer, run: Callable, options, mode: str,
                 sample_rate: int, capture: bool = True) -> None:
        self.recognizer = recognizer
        self._run = run
        self.options = options
        self.mode = mode
        self.sample_rate = sample_rate
        self.capture = capture
        self._stream = None
        self._buffer = bytearray()
        self._started = time.monotonic()

    async def open(self) -> None:
        if self.mode == STREAM:
            self._stream = await self._run(
                self.recognizer.open_live, self.options, self.capture)

    async def push(self, pcm16: bytes) -> Optional[str]:
        """Feed audio. Returns a revised partial, or None if unchanged."""
        if self.mode == BATCH:
            self._buffer.extend(pcm16)
            return None
        await self._run(self._stream.push, pcm16, self.sample_rate)
        finals, changed = await self._run(self._stream.drain)
        # Mid-turn finals only occur with server-side endpointing, which the
        # session disables when the client owns boundaries. Held rather than
        # dropped so nothing is silently lost if it is ever enabled.
        self._pending_finals = getattr(self, "_pending_finals", []) + finals
        return self._stream.partial if changed else None

    async def finish(self) -> TurnResult:
        began = time.monotonic()
        result = TurnResult()
        try:
            if self.mode == BATCH:
                samples = _to_float32(bytes(self._buffer))
                finals, prepared = await self._run(
                    self.recognizer.transcribe_capturing, samples, self.sample_rate,
                    self.options, 160, self.capture)
                result.text = " ".join(f.text for f in finals if f.text).strip()
                result.text_no_itn = join_pre_itn([f.text_no_itn for f in finals if f.text])
                result.prepared = prepared
            else:
                finals = await self._run(self._stream.finish)
                held = getattr(self, "_pending_finals", []) + list(finals)
                result.text = " ".join(
                    (h.text or "").strip() for h, _ in held if (h.text or "").strip())
                result.text_no_itn = join_pre_itn(
                    [h.text_no_itn for h, _ in held if (h.text or "").strip()])
                # Keep the last turn's encoding; earlier ones belong to finals
                # already emitted.
                for _, prepared in held:
                    if result.prepared is not None and prepared is not None:
                        result.prepared.close()
                    if prepared is not None:
                        result.prepared = prepared
        except Exception as error:
            result.error = "%s: %s" % (type(error).__name__, error)
        result.elapsed_s = time.monotonic() - began
        return result

    async def close(self) -> None:
        if self._stream is not None:
            await self._run(self._stream.close)
            self._stream = None


def _to_float32(pcm16: bytes):
    import ctypes

    count = len(pcm16) // 2
    samples = (ctypes.c_float * count)()
    ints = ctypes.cast(pcm16, ctypes.POINTER(ctypes.c_int16))
    for i in range(count):
        samples[i] = ints[i] / 32768.0
    return samples


# --------------------------------------------------------------------- RC6


class Rc6Turn:
    """A turn on the remote recognizer.

    No prepared encoding: RC6 runs in another process, so its encoder frames
    are not reachable. A second decode at a different penalty would mean
    encoding the audio again, which is why the penalty retry is always local.
    """

    def __init__(self, client, url: str, mode: str, sample_rate: int,
                 language: str, frame_ms: int = 160, timeout_s: float = 30.0,
                 request_id: str = "") -> None:
        self.client = client
        self.url = url
        self.mode = mode
        self.sample_rate = sample_rate
        self.language = language
        self.frame_ms = frame_ms
        self.timeout_s = timeout_s
        self.request_id = request_id
        self._live = None
        self._acquired = None
        self._buffer = bytearray()
        self._partial = ""
        self.partial_no_itn: Optional[str] = None

    async def open(self) -> None:
        if self.mode == STREAM:
            # One RC6 instance per turn, the least loaded when the turn starts;
            # released in close(). self.url may list several instances.
            acquire = getattr(self.client, "acquire_url", None)
            self._acquired = acquire() if acquire else None
            url = self._acquired or self.url
            self._live = Rc6LiveStream(
                url, self.sample_rate, self.language, self.frame_ms, request_id=self.request_id)
            try:
                await self._live.open()
            except BaseException:
                self._release()
                raise

    def _release(self) -> None:
        url, self._acquired = getattr(self, "_acquired", None), None
        if url is not None:
            self.client.release_url(url)

    async def push(self, pcm16: bytes) -> Optional[str]:
        if self.mode == BATCH:
            self._buffer.extend(pcm16)
            return None
        changed = None
        for event in await self._live.push(pcm16):
            if not event.is_final:
                self._partial = event.text
                self.partial_no_itn = event.text_no_itn
                changed = event.text
        return changed

    async def finish(self) -> TurnResult:
        began = time.monotonic()
        result = TurnResult()
        try:
            if self.mode == BATCH:
                remote = await self.client.transcribe(
                    bytes(self._buffer), self.sample_rate, self.language, request_id=self.request_id)
                result.text = remote.text
                result.text_no_itn = remote.text_no_itn
            else:
                events = await self._live.commit(timeout=self.timeout_s)
                result.text = " ".join(
                    e.text for e in events if e.is_final and e.text).strip()
                result.text_no_itn = join_pre_itn(
                    [e.text_no_itn for e in events if e.is_final and e.text])
        except Rc6Unavailable as error:
            result.error = str(error)
        except Exception as error:
            result.error = "%s: %s" % (type(error).__name__, error)
        result.elapsed_s = time.monotonic() - began
        return result

    async def close(self) -> None:
        try:
            if self._live is not None:
                await self._live.close()
        finally:
            self._release()
            self._live = None

    def buffered(self) -> bytes:
        """Audio seen this turn, for a fallback that needs the same input."""
        return bytes(self._buffer)
