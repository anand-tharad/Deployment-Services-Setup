# SPDX-License-Identifier: Apache-2.0
"""LocalAgreement-2 over successive translation hypotheses, for a stable display.

The rule in one line: a token is *stable* once two consecutive hypotheses for
the same utterance agree on it, counting from the start.

What this buys is not commitment -- the committed text is the translation of
the ASR's final transcript, decided elsewhere -- but *stability*. Without it
every update replaces the whole line: a real observed sequence went "in the
bag", then "pain in the bag", then "there is pain in the bag". With it, the
part that has settled is marked, and a client appends to it instead of
re-rendering the line on every update.

What LA-2 is *not*, since both are easy to implement by accident:

*It is not translating the same source twice.* The two hypotheses come from two
different (growing) Hindi sources. Agreement means the extra source did not
change the English that was already there -- which is the evidence that the
prefix has settled.

*It is not comparing a suffix against a whole hypothesis.* Both hypotheses are
complete translations of their own source. The comparison is whole against
whole; the stable prefix is whatever that agreement covers.

**The invariant that matters for display**: ``stable + pending`` always
reconstructs the newest hypothesis. The user is always looking at the whole of
what the model last said, never at a stale fragment with a fresh one glued to
it.

Holding that invariant is what makes a conflict meaningful. Hindi is verb-final
and English is not, so a longer source can produce an English sentence sharing
no prefix with the shorter one's -- the stable text turns out to have been
wrong. When that happens the prefix *shrinks* back to whatever still agrees and
the update is flagged ``resynced``. That is a rewrite, and it is allowed
precisely because none of this text is committed. The alternative -- freezing a
prefix the model has abandoned and appending the new tail to it -- leaves the
user reading a sentence the model never produced.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import tokens as tk


@dataclass
class AgreementUpdate:
    """What one new hypothesis changed."""

    stable: str
    pending: str
    #: Text that became stable in *this* update. Empty when the hypothesis
    #: agreed with nothing new -- the common case early in an utterance.
    newly_stable: str
    #: True when the stable prefix had to shrink because the newest hypothesis
    #: abandoned it. The client is rewriting, not appending.
    resynced: bool
    #: Whether anything a client would render actually changed.
    changed: bool


@dataclass
class LocalAgreement2:
    """Per-utterance agreement state. One instance per utterance, never shared."""

    previous: str = ""
    current: str = ""
    stable: str = ""
    pending: str = ""
    stable_tokens: int = 0

    # Metrics: how often a comparison extended the stable prefix, and how often
    # the prefix had to be given back. A high resync rate means the live text
    # is churning and may not be worth showing at all.
    comparisons: int = 0
    extensions: int = 0
    resyncs: int = 0

    _stable_norm: list[str] = field(default_factory=list, repr=False)

    @property
    def agreement_rate(self) -> float:
        """Fraction of hypothesis comparisons that extended the stable prefix."""
        return self.extensions / self.comparisons if self.comparisons else 0.0

    def update(self, hypothesis: str) -> AgreementUpdate:
        hypothesis = hypothesis.strip()
        current = tk.tokenize(hypothesis)
        current_norm = tk.normalized(current)

        if not self.previous:
            # Nothing to agree with yet. One hypothesis is a guess, not an
            # agreement, so the whole line is pending.
            self.previous = hypothesis
            self.current = hypothesis
            changed = self.pending != hypothesis
            self.pending = hypothesis
            return AgreementUpdate(self.stable, self.pending, "", False, changed)

        self.comparisons += 1
        previous = tk.tokenize(self.previous)
        agreed = tk.common_prefix_len(tk.normalized(previous), current_norm)

        # How much of what we already called stable survives in this hypothesis?
        kept = tk.common_prefix_len(self._stable_norm, current_norm)
        resynced = kept < self.stable_tokens
        newly_stable = ""

        if resynced:
            # The model abandoned the prefix. Give it back rather than show a
            # sentence it never produced; see the module docstring.
            self.resyncs += 1
            self.stable_tokens = kept
            self.stable = tk.prefix_text(hypothesis, current, kept)
            self._stable_norm = current_norm[:kept]
        elif agreed > self.stable_tokens:
            # Append only the newly agreed span, keeping the bytes already
            # published byte-for-byte. Re-slicing the whole prefix out of the
            # current hypothesis would be simpler and is wrong: comparison is
            # case-insensitive, so two hypotheses can "agree" while spelling
            # the shared prefix differently, and the greedy decode really does
            # vary -- an observed pair produced 'tell me' and then restated it
            # as 'Tell me the disease tell me the'. The text still only grew,
            # but a client that had already rendered the lowercase form would
            # have seen it rewritten underneath for no reason.
            start = current[self.stable_tokens - 1].end if self.stable_tokens else 0
            addition = hypothesis[start : current[agreed - 1].end]
            self.stable = self.stable + addition
            self.stable_tokens = agreed
            self._stable_norm = current_norm[:agreed]
            newly_stable = addition.strip()
            self.extensions += 1

        # The invariant: stable + pending reconstructs this hypothesis.
        self.pending = tk.suffix_text(hypothesis, current, self.stable_tokens)
        changed = bool(newly_stable) or resynced or self.current != hypothesis
        self.previous = hypothesis
        self.current = hypothesis
        return AgreementUpdate(
            self.stable, self.pending, newly_stable, resynced, changed
        )
