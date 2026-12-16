# SPDX-License-Identifier: Apache-2.0
"""One live recognition session: audio in, transcript events out.

Neither recognizer is fixed to an interaction mode. Whichever is primary is
opened as a turn (engines.py) in whatever mode it is configured for, fed audio,
and finished at a boundary. Partials appear during the turn when that engine is
in stream mode and not when it is in batch mode; everything else is identical.

The retry applies to finals only. A partial is a revisable guess that the next
one replaces; re-decoding every update would redo work about to be discarded
and rewrite text the user has already read. A final is committed, so it is the
only place where "this came back empty" is a question worth answering.

Per turn:

    partial, partial, ... -> final
                               |
                 empty? -- no --> emit it
                               |
                              yes
                               |
    primary rc6: RC3 encodes once, then bp0 and bp1 share those frames
    primary rc3: the penalty retry reuses the primary's frames (~4ms) while
                 RC6 runs concurrently
                               |
                    select one, emit it as the final

Which fallbacks exist follows from which engine answered first. The local
penalty retry is always the one that can reuse an encoding; RC6 runs in another
process, so its frames are unreachable and a second opinion from it always
costs a full pass.

Threading: the C ABI documents a stream as driven by a single caller thread, so
each session owns a one-worker executor and every SDK call goes through it.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from engines import BATCH, STREAM, Rc3Turn, Rc6Turn, TurnResult
from rc6_client import Rc6Unavailable

log = logging.getLogger("orchestrator.live")

# Event names are the ones the service contract specifies.
SESSION_STARTED = "session_started"
PARTIAL = "partial_transcript"
FINAL = "final_transcript"
ENDPOINT = "endpoint_detected"
SESSION_ENDED = "session_ended"
ERROR = "error"


@dataclass
class LiveConfig:
    language: str = "hi-IN"
    sample_rate: int = 16000
    primary_blank_penalty: float = 0.0
    retry_blank_penalty: float = 1.0

    # Who decides a turn has ended.
    #
    # False (default): the client does, by sending commit (boundary, session
    #   continues) or close (boundary, session ends). That suits a caller whose
    #   turn-taking already lives outside -- a mic button, or its own VAD --
    #   and it is the whole span between boundaries that gets retried if it
    #   comes back empty. A forced boundary fires regardless of this flag.
    #
    # True: the server also cuts on trailing silence of endpointing_ms.
    endpointing: bool = False
    endpointing_ms: int = 800

    # Which engine answers first, and how each is driven. Nothing is fixed to
    # one interaction mode; see engines.py.
    primary: str = "rc6"
    rc3_mode: str = STREAM
    rc6_mode: str = STREAM

    prefer: str = "rc3_bp1"
    rc6_enabled: bool = True
    # Bounds how long a retry may delay a final. Past it the primary's empty
    # result is emitted as-is rather than holding the turn open.
    retry_deadline_s: float = 5.0
    word_timestamps: bool = False

    # PCM zeros around each turn's audio; see asr/STREAM_PADDING.md.
    # Word timestamps include the start pad.
    pad_start_ms: int = 160
    pad_end_ms: int = 80


@dataclass
class Session:
    """Per-connection state. Utterance ids and the sequence number are both
    monotonic so a client can order events and group them by turn even if it
    buffers or reorders delivery."""

    session_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    utterance_index: int = 0
    sequence: int = 0
    started_at: float = field(default_factory=time.monotonic)

    def next_sequence(self) -> int:
        self.sequence += 1
        return self.sequence


class LiveSession:
    def __init__(self, recognizer, rc6, config: LiveConfig,
                 emit: Callable[[dict], "asyncio.Future"], request_id: str = "") -> None:
        self.recognizer = recognizer
        self.rc6 = rc6
        self.config = config
        self._emit = emit
        self.state = Session()
        self.request_id = request_id or self.state.session_id
        self._turn = None
        # One worker: the stream must be driven by a single thread.
        self._worker = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="live-" + self.state.session_id
        )
        self._closed = False
        # Audio of the turn in progress, so a fallback decodes exactly what the
        # primary saw. Cleared at every boundary, so it never grows with
        # session length.
        self._utterance_pcm = bytearray()
        # True once the current turn has received audio (and its start pad).
        self._turn_has_audio = False

    def _silence(self, ms: int) -> bytes:
        return bytes(2 * (self.config.sample_rate * ms // 1000))

    # ------------------------------------------------------------- plumbing

    async def _run(self, fn, *args):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._worker, fn, *args)

    async def _send(self, kind: str, **fields) -> None:
        event = {
            "type": kind,
            "session_id": self.state.session_id,
            "sequence": self.state.next_sequence(),
            "t": round(time.monotonic() - self.state.started_at, 3),
        }
        event.update(fields)
        await self._emit(event)

    # ---------------------------------------------------------------- turns

    def _rc3_options(self, penalty: float):
        """Per-request, because the same recognizer also serves the batch
        endpoint, which wants endpointing off and a different penalty."""
        return self.recognizer.options(
            language=self.config.language,
            blank_penalty=penalty,
            word_timestamps=self.config.word_timestamps,
            request_id=self.request_id,
            endpointing=self.config.endpointing,
            endpointing_ms=self.config.endpointing_ms,
        )

    def _make_rc3_turn(self, penalty: float, mode: str) -> Rc3Turn:
        return Rc3Turn(self.recognizer, self._run, self._rc3_options(penalty),
                       mode, self.config.sample_rate, capture=True)

    def _make_rc6_turn(self, mode: str) -> Rc6Turn:
        return Rc6Turn(self.rc6, self.rc6.config.url, mode,
                       self.config.sample_rate, self.config.language,
                       self.rc6.config.frame_ms, self.rc6.config.timeout_s,
                       request_id=self.request_id)

    async def _open_primary(self):
        if self.config.primary == "rc6":
            turn = self._make_rc6_turn(self.config.rc6_mode)
        else:
            turn = self._make_rc3_turn(
                self.config.primary_blank_penalty, self.config.rc3_mode)
        await turn.open()
        return turn

    # ------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        self._turn = await self._open_primary()
        mode = (self.config.rc6_mode if self.config.primary == "rc6"
                else self.config.rc3_mode)
        await self._send(
            SESSION_STARTED,
            sample_rate=self.config.sample_rate,
            language=self.config.language,
            primary=self.config.primary,
            mode=mode,
            endpointing="server" if self.config.endpointing else "client",
            endpointing_ms=self.config.endpointing_ms if self.config.endpointing else None,
        )

    async def push(self, pcm16: bytes) -> None:
        if self._closed or self._turn is None:
            return
        if not self._turn_has_audio:
            self._turn_has_audio = True
            pcm16 = self._silence(self.config.pad_start_ms) + pcm16
        self._utterance_pcm.extend(pcm16)
        try:
            partial = await self._turn.push(pcm16)
        except Rc6Unavailable as error:
            await self.error("primary stream failed: %s" % error)
            return
        if partial:
            # Partials are forwarded untouched and never retried. Same text fields as
            # finals: text/text_itn carry ITN when the engine applies it (no punctuation).
            no_itn = getattr(self._turn, "partial_no_itn", None) or partial
            await self._send(PARTIAL, text=partial, text_itn=partial, text_no_itn=no_itn, is_final=False)

    async def commit(self) -> None:
        """Client-forced turn boundary; the session stays open.

        Everything since the last boundary becomes one final, and if that final
        is empty it is the whole span that gets retried.
        """
        if self._closed or self._turn is None:
            return
        await self._close_turn()
        self._turn = await self._open_primary()

    async def finish(self) -> None:
        if self._closed or self._turn is None:
            return
        await self._close_turn()
        self._turn = None
        await self._send(SESSION_ENDED,
                         utterances=self.state.utterance_index,
                         duration_s=round(time.monotonic() - self.state.started_at, 3))

    async def _close_turn(self) -> None:
        if self._turn_has_audio and self.config.pad_end_ms > 0:
            tail = self._silence(self.config.pad_end_ms)
            self._utterance_pcm.extend(tail)
            try:
                await self._turn.push(tail)  # its partial, if any, is superseded by the final
            except Rc6Unavailable as error:
                log.warning("end pad not sent (session %s): %s", self.state.session_id, error)
        self._turn_has_audio = False
        result = await self._turn.finish()
        audio = bytes(self._utterance_pcm)
        self._utterance_pcm.clear()
        try:
            await self._turn.close()
        except Exception:
            log.exception("closing turn (session %s)", self.state.session_id)
        await self._handle_final(result, audio)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._turn is not None:
                await self._turn.close()
        except Exception:
            pass
        finally:
            self._worker.shutdown(wait=False)

    # --------------------------------------------------------------- policy

    async def _handle_final(self, primary: TurnResult, audio: bytes) -> None:
        self.state.utterance_index += 1
        utterance_id = self.state.utterance_index
        primary_source = "rc6_bp0" if self.config.primary == "rc6" else "rc3_bp0"
        await self._send(ENDPOINT, utterance_id=utterance_id)

        attempts = [self._as_attempt(primary_source, primary)]
        if primary.has_text:
            if primary.prepared:
                primary.prepared.close()
            await self._emit_final(utterance_id, primary.text.strip(),
                                   primary_source, False, attempts, text_no_itn=primary.text_no_itn)
            return

        began = time.monotonic()
        try:
            fallbacks = await asyncio.wait_for(
                self._fallbacks(primary, audio),
                timeout=self.config.retry_deadline_s,
            )
        except asyncio.TimeoutError:
            fallbacks = [("deadline", TurnResult(error="retry deadline exceeded"))]
        finally:
            if primary.prepared:
                primary.prepared.close()
                primary.prepared = None

        attempts.extend(self._as_attempt(name, r) for name, r in fallbacks)
        chosen_name, chosen = self._choose(fallbacks)
        await self._emit_final(
            utterance_id, chosen.text.strip(), chosen_name, True, attempts,
            retry_s=round(time.monotonic() - began, 3), text_no_itn=chosen.text_no_itn)

    async def _fallbacks(self, primary: TurnResult, audio: bytes):
        """Whichever engines did not answer first."""
        if self.config.primary == "rc6":
            # RC6 runs in another process, so its frames are unreachable and
            # RC3 must encode. The two penalties then share that single pass:
            # bp0 captures the encoding, bp1 re-decodes it for a few ms.
            # Dispatching them as parallel tasks would encode twice for nothing.
            bp0 = await self._run_rc3_once(self.config.primary_blank_penalty, audio)
            bp1 = await self._redecode(bp0.prepared, self.config.retry_blank_penalty)
            if bp0.prepared:
                bp0.prepared.close()
                bp0.prepared = None
            return [("rc3_bp0", bp0), ("rc3_bp1", bp1)]

        # RC3 answered, so its frames are already captured: the penalty retry
        # costs no encoder pass, and RC6 runs concurrently with it.
        results = await asyncio.gather(
            self._redecode(primary.prepared, self.config.retry_blank_penalty),
            self._run_rc6_once(audio),
        )
        return [("rc3_bp1", results[0]), ("rc6_bp0", results[1])]

    async def _run_rc3_once(self, penalty: float, audio: bytes) -> TurnResult:
        turn = self._make_rc3_turn(penalty, BATCH)
        await turn.open()
        await turn.push(audio)
        return await turn.finish()

    async def _run_rc6_once(self, audio: bytes) -> TurnResult:
        if not self.config.rc6_enabled:
            return TurnResult(error="rc6 disabled")
        turn = self._make_rc6_turn(BATCH)
        await turn.open()
        await turn.push(audio)
        try:
            return await turn.finish()
        finally:
            await turn.close()

    async def _redecode(self, prepared, penalty: float) -> TurnResult:
        out = TurnResult(reused_encoding=True)
        if prepared is None:
            out.error = "no captured encoding"
            out.reused_encoding = False
            return out
        began = time.monotonic()
        try:
            result = await self._run(
                self.recognizer.decode_prepared, prepared, self._rc3_options(penalty))
            out.text = (result.text or "").strip()
            out.text_no_itn = result.text_no_itn
        except Exception as error:
            out.error = "%s: %s" % (type(error).__name__, error)
            log.exception("re-decode failed (session %s)", self.state.session_id)
        out.elapsed_s = time.monotonic() - began
        return out

    @staticmethod
    def _as_attempt(source: str, result: TurnResult) -> Dict:
        return {
            "source": source,
            "text": result.text_no_itn,
            "error": result.error,
            "reused_encoding": result.reused_encoding,
            "elapsed_s": round(result.elapsed_s, 4),
        }

    def _choose(self, fallbacks):
        """Preferred source wins a tie; otherwise whichever produced text.

        Not score-based: RNNT scores are not comparable across right contexts
        or penalties without calibration. Not length-based either: a longer
        transcript from a high penalty is often hallucinated repetition rather
        than recovered speech.
        """
        ordered = sorted(fallbacks, key=lambda item: item[0] != self.config.prefer)
        for name, result in ordered:
            if result.has_text:
                return name, result
        for name, result in ordered:
            if result.ok:
                return name, result
        return ordered[0]

    async def _emit_final(self, utterance_id: int, text: str, source: str,
                          retried: bool, attempts: List[Dict], retry_s: float = 0.0,
                          text_no_itn: Optional[str] = None) -> None:
        await self._send(
            FINAL,
            utterance_id=utterance_id,
            text=text,
            text_no_itn=text_no_itn,
            text_itn=text,
            is_final=True,
            source=source,
            retried=retried,
            retry_s=retry_s,
            attempts=attempts,
        )

    async def error(self, message: str) -> None:
        await self._send(ERROR, message=message)
