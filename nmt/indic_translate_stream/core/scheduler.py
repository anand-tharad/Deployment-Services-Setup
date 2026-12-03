# SPDX-License-Identifier: Apache-2.0
"""Whether this hypothesis is worth an inference request, and if not, when to
look again.

Pure function of state, config and the clock, so the whole trigger policy is
testable without a timer, a socket or a model.

The tension it resolves: translating every partial burns GPU on hypotheses
that are about to be replaced, while waiting for a token threshold strands the
utterances that will never reach it -- a lone "haan" is a complete answer and
a client that shows nothing until the fifth word shows nothing at all. So two
independent paths open the gate: enough source to be worth translating, or
enough silence that this *is* the whole utterance.

The rate limit is measured from the last *submission*, not from the last
source change, and the difference is not cosmetic. A quiet-period rule
("translate once the source has held still for N ms") sounds like the right
way to coalesce a burst, but continuous speech delivers a new hypothesis every
200-300 ms and so never holds still: the rule fires only once the speaker
pauses, which is precisely when partial translation has stopped being useful.
Measured from the last submission it does what it is actually for -- bounding
how often the model is asked -- while still always translating the newest
hypothesis available at the moment it fires.

The quiet-period rule does apply to the short-utterance path, where it is the
right question: a sub-threshold source that has stopped growing probably *is*
the whole utterance.

Everything here is decided about the open preview *window*, not the whole
transcript (see core/preview.py). An utterance may run for minutes; the window
is the part of it not yet previewed, and it is what gets translated.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..config import PartialConfig
from . import tokens as tk
from .state import UtteranceState

#: Returned as the wait when nothing short of a new hypothesis can change the
#: answer. The pump sleeps on its event, not on a clock.
FOREVER = float("inf")


#: Reasons that mean live translation has stopped for this utterance rather
#: than merely being between requests. The client is told about these, because
#: a line that silently stops updating looks like a broken service.
STALLED_REASONS = frozenset(
    {"source_too_long", "request_budget_spent", "repeated_failures"}
)


@dataclass(frozen=True)
class Decision:
    fire: bool
    reason: str
    #: Seconds until the decision could change on its own.
    wait_s: float = FOREVER

    @property
    def stalled(self) -> bool:
        return not self.fire and self.reason in STALLED_REASONS


def decide(utterance: UtteranceState, config: PartialConfig, now: float) -> Decision:
    if not config.enabled:
        return Decision(False, "partials_disabled")
    if utterance.status.endpoint_detected or utterance.status.final_transcript_received:
        # The authoritative path has taken over. Section 5: stop scheduling.
        return Decision(False, "utterance_closed")

    window = utterance.preview.window(
        utterance.source.current_hypothesis, config.preview_window_chars
    )
    source = window.text
    if not source:
        return Decision(False, "no_source")

    # The stalled conditions come before source_unchanged deliberately. They
    # are properties of the utterance, not of this particular hypothesis, so
    # they are true the moment they are true -- and the client should hear
    # that live translation has stopped straight away, not whenever the next
    # hypothesis happens to arrive.
    if len(source) > config.max_source_chars:
        # The open window -- not the transcript -- is past what fits in the
        # live budget, so a request would time out. Windows normally seal well
        # before this. The committed translation still covers the whole
        # utterance in one request either way.
        return Decision(False, "source_too_long")
    if utterance.metrics.partial_requests >= config.max_requests_per_utterance:
        return Decision(False, "request_budget_spent")
    if utterance.metrics.consecutive_failures >= config.max_consecutive_failures:
        return Decision(False, "repeated_failures")

    if source == utterance.last_submitted_source:
        return Decision(False, "source_unchanged")

    idle = now - utterance.source.updated_at
    grace = config.short_grace_ms / 1000.0

    if tk.count(source) >= config.min_tokens:
        # The first submission of an utterance is never rate-limited: there is
        # nothing to coalesce yet and it sets the floor on how quickly any
        # English can appear.
        if utterance.last_submitted_at <= 0.0:
            return Decision(True, "threshold_met")
        interval = config.min_request_interval_ms / 1000.0
        since_request = now - utterance.last_submitted_at
        if since_request >= interval:
            return Decision(True, "threshold_met")
        return Decision(False, "rate_limited", interval - since_request)

    # Below the token threshold: only a pause makes it eligible.
    if idle >= grace:
        return Decision(True, "short_utterance_grace")
    return Decision(False, "below_threshold", grace - idle)
