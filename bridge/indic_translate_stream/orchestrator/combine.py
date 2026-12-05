# SPDX-License-Identifier: Apache-2.0
"""Merge the two event streams into one object per update.

The bridge normally relays ASR events and translation events separately, which
keeps it a drop-in replacement for the ASR port. A client that just wants "the
current state of this utterance" has to join the two streams itself, and the
join is fiddly in ways that are easy to get wrong: transcript partials carry no
utterance id, the two sides number utterances independently, and the
authoritative translation lands a beat *after* the transcript it came from.

So this does the join once, here, and emits a single object:

    {"type": "utterance", "utterance_id": 1, "is_final": false,
     "transcript":  {"text": "बैग में दर्द", "is_final": false},
     "translation": {"text": "pain in the bag", "stable": "", "pending": "...",
                     "is_final": false}}

Two rules make the result honest.

*An update is emitted whenever either side changes*, carrying the latest of
both. The transcript moves far more often than the translation, so most
objects repeat a translation the client has already seen; that is the point --
each object is a complete snapshot, not a delta, so a client renders the
newest one and needs no state of its own.

*The final object waits for both halves.* The ASR's final transcript arrives
first and its translation follows, so emitting on the transcript alone would
send an `is_final` object whose translation was still provisional. It is held
until the committed translation lands, or until the wait times out -- in which
case the object goes out with the transcript, a null translation and a reason,
because a final transcript with no translation is still worth delivering.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Optional

from ..core import events as ev


@dataclass
class _Utterance:
    utterance_id: int
    transcript: str = ""
    transcript_final: bool = False
    stable: str = ""
    pending: str = ""
    translation_final: Optional[str] = None
    translation_latency_s: Optional[float] = None
    replaced_live_text: bool = False
    error: Optional[str] = None
    #: The unprocessed ASR text and unprocessed backend translation, kept
    #: alongside the (possibly ITN'd/post-processed) values above -- set only
    #: once the committed translation event arrives, same as translation_final.
    raw_transcript: str = ""
    raw_translation_text: str = ""
    #: Set while live translation has stopped for this utterance. The
    #: transcript keeps moving, so without this the client sees an English
    #: line frozen against a growing Hindi one and no reason why.
    stalled: Optional[str] = None
    stalled_detail: str = ""
    #: When the ASR's final transcript arrived, so a stuck translation can be
    #: given up on rather than holding the utterance open forever.
    final_at: Optional[float] = None
    emitted_final: bool = False

    @property
    def live_translation(self) -> str:
        return " ".join(part for part in (self.stable, self.pending) if part)


class Combiner:
    """Per-session join. Not shared between sessions."""

    def __init__(self, session_id: str = "") -> None:
        self.session_id = session_id
        self._utterances: dict[int, _Utterance] = {}
        #: Which utterance incoming transcript partials belong to. Partials
        #: carry no id of their own; they belong to the turn in progress.
        self._current = 1
        self._sequence = 0

    # ------------------------------------------------------------- input --

    def on_asr(self, event: dict) -> Optional[dict]:
        """Apply an ASR event. Returns an object to send, or None."""
        kind = event.get("type")
        if kind == ev.SESSION_STARTED:
            self.session_id = self.session_id or str(event.get("session_id") or "")
            return None

        if kind == ev.PARTIAL_TRANSCRIPT:
            utterance = self._get(self._current)
            text = str(event.get("text") or "")
            if text == utterance.transcript:
                return None
            utterance.transcript = text
            return self._snapshot(utterance)

        if kind == ev.FINAL_TRANSCRIPT:
            identifier = _int_or(event.get("utterance_id"), self._current)
            utterance = self._get(identifier)
            utterance.transcript = str(event.get("text") or "")
            utterance.transcript_final = True
            utterance.final_at = time.monotonic()
            # Partials from here belong to the next turn.
            self._current = identifier + 1
            # Held: the committed translation has not arrived yet.
            return None

        return None

    def _translation_utterance(self, event: dict) -> "_Utterance":
        """Which utterance a translation event belongs to.

        The ASR's id is preferred when the translation service has bound one,
        because the transcript side of the join is keyed by it. The service's
        own index is a fallback: it counts turns independently, and while the
        two normally coincide, joining on the wrong one would pair a
        translation with somebody else's transcript.
        """
        identifier = event.get("asr_utterance_id")
        if identifier is None:
            identifier = event.get("utterance_id")
        return self._get(_int_or(identifier, self._current))

    def on_translation(self, event: dict) -> Optional[dict]:
        """Apply a translation-service event. Returns an object to send."""
        kind = event.get("type")

        if kind == ev.TRANSLATION_STALLED:
            utterance = self._translation_utterance(event)
            utterance.stalled = str(event.get("reason") or "stalled")
            utterance.stalled_detail = str(event.get("detail") or "")
            if utterance.transcript_final:
                return None
            return self._snapshot(utterance)

        if kind == ev.TRANSLATION_PARTIAL:
            utterance = self._translation_utterance(event)
            utterance.stable = str(event.get("stable_text") or "")
            utterance.pending = str(event.get("pending_text") or "")
            # A new live update means it is moving again.
            utterance.stalled = None
            utterance.stalled_detail = ""
            if utterance.transcript_final:
                # The transcript already closed; this is live text for an
                # utterance whose committed translation is on its way. Nothing
                # to show that the final object will not say better.
                return None
            return self._snapshot(utterance)

        if kind == ev.TRANSLATION_FINAL:
            utterance = self._translation_utterance(event)
            utterance.translation_final = str(event.get("translation") or "")
            utterance.translation_latency_s = event.get("latency_s")
            utterance.replaced_live_text = bool(event.get("differs_from_displayed"))
            utterance.raw_transcript = str(event.get("raw_text") or "")
            utterance.raw_translation_text = str(event.get("raw_translation") or "")
            if not utterance.transcript_final and event.get("source_text"):
                # The translation service saw the final transcript before the
                # relay did. Trust it: it is the same text.
                utterance.transcript = str(event.get("source_text"))
                utterance.transcript_final = True
            return self._final(utterance)

        if kind == ev.TRANSLATION_ERROR:
            identifier = event.get("utterance_id")
            if identifier is None:
                # A session-level failure, e.g. the service being unreachable.
                # Nothing to attach it to; the bridge reports it separately.
                return None
            utterance = self._translation_utterance(event)
            utterance.error = str(event.get("message") or "translation failed")
            return self._final(utterance)

        return None

    def overdue(self, timeout_s: float) -> list[dict]:
        """Final objects whose translation never arrived. Call periodically."""
        now = time.monotonic()
        out = []
        for utterance in self._utterances.values():
            if utterance.emitted_final or utterance.final_at is None:
                continue
            if now - utterance.final_at >= timeout_s:
                utterance.error = utterance.error or (
                    f"no translation within {timeout_s:g}s"
                )
                out.append(self._final(utterance))
        return [event for event in out if event is not None]

    def flush(self) -> list[dict]:
        """Anything still held when the session ends."""
        out = []
        for utterance in self._utterances.values():
            if utterance.transcript_final and not utterance.emitted_final:
                utterance.error = utterance.error or "session ended before translation"
                event = self._final(utterance)
                if event is not None:
                    out.append(event)
        return out

    # ------------------------------------------------------------ output --

    def _get(self, identifier: int) -> _Utterance:
        utterance = self._utterances.get(identifier)
        if utterance is None:
            utterance = _Utterance(identifier)
            self._utterances[identifier] = utterance
        return utterance

    def _envelope(self, utterance: _Utterance, is_final: bool) -> dict:
        self._sequence += 1
        return {
            "type": "utterance",
            "session_id": self.session_id,
            "utterance_id": utterance.utterance_id,
            "sequence": self._sequence,
            "is_final": is_final,
        }

    def _snapshot(self, utterance: _Utterance) -> dict:
        event = self._envelope(utterance, False)
        event["transcript"] = {
            "text": utterance.transcript,
            "is_final": utterance.transcript_final,
        }
        translation = {
            "text": utterance.live_translation,
            "stable": utterance.stable,
            "pending": utterance.pending,
            "is_final": False,
        }
        if utterance.stalled:
            translation["stalled"] = utterance.stalled
            translation["stalled_detail"] = utterance.stalled_detail
        event["translation"] = translation
        return event

    def _final(self, utterance: _Utterance) -> Optional[dict]:
        if utterance.emitted_final:
            return None
        utterance.emitted_final = True
        event = self._envelope(utterance, True)
        event["transcript"] = {
            "text": utterance.transcript,
            "is_final": True,
        }
        event["transcript"]["raw_text"] = utterance.raw_transcript or utterance.transcript
        if utterance.error is not None and utterance.translation_final is None:
            event["translation"] = None
            event["error"] = utterance.error
            return event
        event["translation"] = {
            "text": utterance.translation_final or "",
            "is_final": True,
            "replaced_live_text": utterance.replaced_live_text,
            "raw_translation": utterance.raw_translation_text or "",
        }
        if utterance.translation_latency_s is not None:
            event["translation"]["latency_s"] = utterance.translation_latency_s
        return event


def _int_or(value, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback
