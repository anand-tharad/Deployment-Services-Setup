# SPDX-License-Identifier: Apache-2.0
"""The two event vocabularies: transcripts in, translations out.

Inbound names are the ASR service's own (``orchestrator/live_session.py`` in
the nemotron deployment), so an ASR event can be forwarded to this service
byte-for-byte with no translation layer in between, and so a recorded ASR
session replays as a test fixture without being rewritten.

What the ASR actually sends, and what this service must cope with:

* ``partial_transcript`` carries ``text`` and no ``utterance_id``. Partials
  belong to "the utterance in progress", which is why utterance identity is
  assigned here and only *bound* to the ASR's id when one arrives.
* ``partial_transcript.text`` is the complete hypothesis so far, not a delta.
  The ASR's own websocket layer accumulates deltas before emitting. Appending
  them again would duplicate every word.
* ``endpoint_detected`` and ``final_transcript`` carry ``utterance_id`` as a
  1-based integer index within the session, not a uuid.
* ``endpoint_detected`` is emitted immediately before ``final_transcript``
  from the same code path, so the window between them is normally ~0 and at
  most the ASR's retry deadline. Design for both, expect zero.
* Every event carries ``session_id``, a monotonic ``sequence``, and ``t``.
  ``sequence`` is the ordering authority -- not arrival order.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

# ------------------------------------------------------------- inbound ----

SESSION_STARTED = "session_started"
PARTIAL_TRANSCRIPT = "partial_transcript"
ENDPOINT_DETECTED = "endpoint_detected"
FINAL_TRANSCRIPT = "final_transcript"
SESSION_ENDED = "session_ended"
ASR_ERROR = "error"

INBOUND = frozenset(
    {
        SESSION_STARTED,
        PARTIAL_TRANSCRIPT,
        ENDPOINT_DETECTED,
        FINAL_TRANSCRIPT,
        SESSION_ENDED,
        ASR_ERROR,
    }
)

# ------------------------------------------------------------ outbound ----

TRANSLATION_PARTIAL = "translation_partial"
TRANSLATION_FINAL = "translation_final"
TRANSLATION_STALLED = "translation_stalled"
TRANSLATION_ERROR = "translation_error"
TRANSLATION_SESSION_ENDED = "translation_session_ended"


@dataclass(frozen=True)
class AsrEvent:
    """One inbound transcript event, after validation."""

    type: str
    session_id: str = ""
    sequence: Optional[int] = None
    text: str = ""
    utterance_id: Optional[int] = None
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def parse(cls, payload: dict[str, Any]) -> "AsrEvent":
        kind = str(payload.get("type") or "")
        if kind not in INBOUND:
            raise ValueError(f"unsupported event type {kind!r}")
        raw_utterance = payload.get("utterance_id")
        utterance_id: Optional[int]
        try:
            utterance_id = int(raw_utterance) if raw_utterance is not None else None
        except (TypeError, ValueError):
            # The ASR sends an int; a client replaying a log might not. Keep
            # the event rather than dropping a final over its id format.
            utterance_id = None
        sequence = payload.get("sequence")
        return cls(
            type=kind,
            session_id=str(payload.get("session_id") or ""),
            sequence=int(sequence) if isinstance(sequence, (int, float)) else None,
            text=str(payload.get("text") or ""),
            utterance_id=utterance_id,
            raw=payload,
        )
