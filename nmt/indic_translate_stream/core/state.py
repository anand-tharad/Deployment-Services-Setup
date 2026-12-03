# SPDX-License-Identifier: Apache-2.0
"""Per-session and per-utterance state.

Identity first, because the ASR's identity scheme is not the client's. Partials
arrive with no utterance id at all, so an utterance is opened here the moment
the first partial of a turn arrives and is given a local 1-based index. When
``endpoint_detected`` or ``final_transcript`` later supplies the ASR's own
1-based index, the two are *bound*: the local index stays the client-facing id
(it is the one the partials were published under and cannot change
retroactively) and the ASR id is carried alongside. They normally coincide;
when they do not, the mismatch is recorded rather than papered over, because a
divergence means one side missed a turn boundary.

Nothing is shared between sessions. Two concurrent sessions touch no common
mutable state except the backend's concurrency gate.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

from .la2 import LocalAgreement2
from .preview import PreviewState

@dataclass
class SourceState:
    """The Hindi side. Hypotheses replace, never append."""

    current_hypothesis: str = ""
    final_transcript: Optional[str] = None
    #: Bumped on every *changed* hypothesis. The ordering authority for
    #: inference responses: a response tagged with an older revision than the
    #: one already applied is dropped, never merged.
    revision: int = 0
    #: When the newest hypothesis arrived. Drives the short-utterance grace
    #: window; the partial rate limit is measured from the last submission.
    updated_at: float = field(default_factory=time.monotonic)
    #: Hypotheses that replaced a prefix rather than extending one.
    revisions_rewriting: int = 0


@dataclass
class ProvisionalTranslationState:
    """The English shown while the utterance is still open.

    All of it is provisional. Nothing here is binding: the committed text is
    the translation of the ASR's final transcript, and it replaces whatever
    was on screen. What LA-2 buys is not commitment but *stability* -- the
    difference between a line that grows word by word and one that rewrites
    itself from the start on every update.

    So the live text comes in two parts:

    ``stable_text``   the prefix two consecutive hypotheses agreed on. It only
                      ever grows, and its bytes never change once published,
                      so a client appends to it rather than re-rendering.
    ``pending_text``  the rest of the newest hypothesis. Expect it to be
                      rewritten on the next update.

    Stable is not committed. A stable prefix can still be contradicted by the
    final translation, because half a Hindi sentence does not determine the
    English sentence frame.
    """

    previous_hypothesis: str = ""
    current_hypothesis: str = ""
    stable_text: str = ""
    pending_text: str = ""
    #: Source revision the newest applied hypothesis was translated from.
    applied_revision: int = -1
    #: Source text the newest applied hypothesis was translated from.
    applied_source: str = ""

    @property
    def displayed_text(self) -> str:
        """What the client currently has on screen, for the final comparison."""
        if not self.pending_text:
            return self.stable_text
        if not self.stable_text:
            return self.pending_text
        return f"{self.stable_text} {self.pending_text}"


@dataclass
class UtteranceStatus:
    endpoint_detected: bool = False
    final_transcript_received: bool = False
    translation_completed: bool = False
    #: Set when the authoritative translation differed from the last
    #: provisional text the client was shown. Recorded, not acted on: the
    #: final always replaces the provisional either way. The rate of this is
    #: how you tell whether partial translation is worth displaying.
    differed_from_provisional: bool = False
    #: Why live translation stopped for this utterance, if it did. Published
    #: once when it happens: a frozen line with no explanation is
    #: indistinguishable from a broken service.
    stalled_reason: Optional[str] = None


@dataclass
class UtteranceMetrics:
    partial_requests: int = 0
    partial_responses: int = 0
    partial_discarded_stale: int = 0
    partial_cancelled: int = 0
    partial_failed: int = 0
    #: Failures since the last success, for the circuit breaker.
    consecutive_failures: int = 0
    first_partial_at: Optional[float] = None
    first_translation_at: Optional[float] = None
    final_transcript_at: Optional[float] = None
    final_translation_at: Optional[float] = None

    @property
    def final_latency_s(self) -> Optional[float]:
        """From authoritative transcript to authoritative translation."""
        if self.final_transcript_at is None or self.final_translation_at is None:
            return None
        return self.final_translation_at - self.final_transcript_at

    @property
    def first_translation_latency_s(self) -> Optional[float]:
        """From the first partial transcript to the first English shown."""
        if self.first_partial_at is None or self.first_translation_at is None:
            return None
        return self.first_translation_at - self.first_partial_at


@dataclass
class UtteranceState:
    session_id: str
    #: Client-facing id: 1-based within the session, assigned on first partial.
    utterance_id: int
    #: The ASR's own id, once an endpoint or final has supplied it.
    asr_utterance_id: Optional[int] = None

    source: SourceState = field(default_factory=SourceState)
    provisional: ProvisionalTranslationState = field(
        default_factory=ProvisionalTranslationState
    )
    #: The authoritative translation of the final transcript. This is the
    #: committed text, and the only committed text there is.
    final_translation: Optional[str] = None
    status: UtteranceStatus = field(default_factory=UtteranceStatus)
    metrics: UtteranceMetrics = field(default_factory=UtteranceMetrics)
    #: The live preview: which part of the transcript has been previewed, the
    #: text settled so far, and the agreement over the window still open.
    #: Never decides what is committed -- the final transcript does that.
    preview: PreviewState = field(default_factory=PreviewState)

    started_at: float = field(default_factory=time.monotonic)
    #: Last source text actually submitted for inference, so an unchanged
    #: hypothesis is not translated twice.
    last_submitted_source: str = ""
    #: When that submission was made. The partial rate limit is measured from
    #: here rather than from the last source change, so that it bounds how
    #: often the model is asked rather than requiring the speaker to pause.
    last_submitted_at: float = 0.0

    def bind_asr_id(self, asr_utterance_id: Optional[int]) -> Optional[str]:
        """Attach the ASR's id. Returns a complaint if it contradicts an
        earlier binding, so the caller can log it."""
        if asr_utterance_id is None:
            return None
        if self.asr_utterance_id is None:
            self.asr_utterance_id = asr_utterance_id
            return None
        if self.asr_utterance_id != asr_utterance_id:
            return (
                f"utterance {self.utterance_id} was bound to ASR id "
                f"{self.asr_utterance_id}, now told {asr_utterance_id}"
            )
        return None

    def accept_source(self, text: str) -> bool:
        """Record a new cumulative hypothesis. False if nothing changed.

        A hypothesis that is not an extension of the previous one is a
        rewrite: the ASR revised a word it had already emitted. Counted,
        because a high rewrite rate is what makes committed partial output
        unreliable, and section 10 asks for that rate.
        """
        text = text.strip()
        if not text or text == self.source.current_hypothesis:
            return False
        if self.source.current_hypothesis and not text.startswith(
            self.source.current_hypothesis
        ):
            self.source.revisions_rewriting += 1
        self.source.current_hypothesis = text
        self.source.revision += 1
        self.source.updated_at = time.monotonic()
        if self.metrics.first_partial_at is None:
            self.metrics.first_partial_at = self.source.updated_at
        return True

    @property
    def authoritative_source(self) -> str:
        """What the final translation must be made from -- the ASR's final
        transcript, never the accumulated partial hypotheses."""
        return (self.source.final_transcript or "").strip()


@dataclass
class SessionState:
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    #: The ASR's session id, when the client forwarded one.
    asr_session_id: str = ""
    started_at: float = field(default_factory=time.monotonic)
    utterance_index: int = 0
    utterances: dict[int, UtteranceState] = field(default_factory=dict)
    active: Optional[UtteranceState] = None
    ended: bool = False
    #: Highest inbound ASR ``sequence`` seen, so a replayed or reordered event
    #: stream cannot walk the state backwards.
    last_sequence: int = -1

    def open_utterance(self) -> UtteranceState:
        self.utterance_index += 1
        utterance = UtteranceState(self.session_id, self.utterance_index)
        self.utterances[utterance.utterance_id] = utterance
        self.active = utterance
        return utterance

    def ensure_active(self) -> UtteranceState:
        """The utterance partials belong to, opening one if a turn just began."""
        if self.active is None:
            return self.open_utterance()
        return self.active

    def close_active(self) -> None:
        self.active = None

    def summary(self) -> dict:
        utterances = list(self.utterances.values())
        finals = [u for u in utterances if u.status.translation_completed]
        return {
            "session_id": self.session_id,
            "asr_session_id": self.asr_session_id,
            "duration_s": round(time.monotonic() - self.started_at, 3),
            "utterances": len(utterances),
            "finals": len(finals),
            "finals_differing_from_provisional": sum(
                1 for u in utterances if u.status.differed_from_provisional
            ),
            "partial_requests": sum(u.metrics.partial_requests for u in utterances),
            "partial_discarded_stale": sum(
                u.metrics.partial_discarded_stale for u in utterances
            ),
            "partial_cancelled": sum(u.metrics.partial_cancelled for u in utterances),
            "partial_failed": sum(u.metrics.partial_failed for u in utterances),
            "source_rewrites": sum(u.source.revisions_rewriting for u in utterances),
            "live_translation_stalled": sum(
                1 for u in utterances if u.status.stalled_reason
            ),
            "la2_comparisons": sum(u.preview.agreement.comparisons for u in utterances),
            "la2_stable_extensions": sum(
                u.preview.agreement.extensions for u in utterances
            ),
            "la2_resyncs": sum(u.preview.agreement.resyncs for u in utterances),
            "preview_windows_sealed": sum(
                u.preview.windows_sealed for u in utterances
            ),
        }
