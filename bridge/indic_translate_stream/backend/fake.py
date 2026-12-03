# SPDX-License-Identifier: Apache-2.0
"""A deterministic stand-in for the model, so the state machine is testable.

Everything section 10 asks of the orchestration -- source revisions, short
utterances, out-of-order responses, a final that disagrees with the committed
partial, cleanup -- is a property of the scheduler, LA-2 and the reconciliation
policy, none of which involve the GPU. Those tests run here, on a laptop, in
milliseconds, and deterministically, which is the only way the out-of-order
case is testable at all: with a real backend you cannot reliably make response
two overtake response one.

Three knobs matter:

``script``      exact source text -> exact translation, for the cases where
                the point of the test is a specific disagreement.
``latency_for`` source text -> seconds, which is how a test makes an older
                request land after a newer one.
``fail_for``    source text -> exception, for the backend-error paths.

Absent a script entry it glosses word by word through a tiny Hindi lexicon.
That output is deliberately prefix-stable as the source grows, which makes it
the "LA-2 agrees and commits" baseline; a test that wants disagreement scripts
it explicitly rather than hoping the gloss misbehaves.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Callable, Optional

from ..config import BackendConfig
from .base import BackendError, Stopwatch, TranslationResult

#: Enough Hindi to write readable fixtures. Not a translation system.
GLOSS: dict[str, str] = {
    "हेलो": "hello",
    "नमस्ते": "hello",
    "हाँ": "yes",
    "हां": "yes",
    "नहीं": "no",
    "डॉक्टर": "doctor",
    "मुझे": "I",
    "चार": "four",
    "दिन": "days",
    "से": "for",
    "बुखार": "fever",
    "है": "have",
    "सिर": "head",
    "दर्द": "ache",
    "पेट": "stomach",
    "में": "in",
    "दवा": "medicine",
    "ले": "take",
    "रहा": "am",
    "हूँ": "I",
    "आप": "you",
    "कैसे": "how",
    "हो": "are",
    "वेलो": "vello",
    "वे": "ve",
}


@dataclass
class FakeCall:
    """One request as the service made it, for assertions about scheduling."""

    request_id: str
    text: str
    target_language: str
    max_new_tokens: int


@dataclass
class FakeBackend:
    config: BackendConfig
    script: dict[str, str] = field(default_factory=dict)
    latency_for: Optional[Callable[[str], float]] = None
    fail_for: Optional[Callable[[str], Optional[Exception]]] = None
    healthy: bool = True

    calls: list[FakeCall] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)

    async def translate(
        self,
        text: str,
        *,
        target_language: str,
        max_new_tokens: int,
        timeout_s: float,
        request_id: str,
    ) -> TranslationResult:
        self.calls.append(FakeCall(request_id, text, target_language, max_new_tokens))
        watch = Stopwatch()

        delay = self.config.fake_latency_ms / 1000.0
        if self.latency_for is not None:
            delay = self.latency_for(text)
        if delay > 0:
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                # Recorded so a test can assert that superseding actually
                # cancelled the obsolete request rather than leaking it.
                self.cancelled.append(request_id)
                raise

        if self.fail_for is not None:
            error = self.fail_for(text)
            if error is not None:
                raise BackendError(str(error)) from error

        output = self.script.get(text.strip())
        if output is None:
            output = gloss(text)
        return TranslationResult(
            text=output,
            elapsed_s=watch.elapsed,
            ttft_s=min(delay, watch.elapsed),
            prompt_tokens=len(text.split()),
            completion_tokens=len(output.split()),
        )

    async def health(self) -> bool:
        return self.healthy

    async def aclose(self) -> None:
        return None

    # ------------------------------------------------------------ helpers --

    def calls_for(self, substring: str) -> list[FakeCall]:
        return [call for call in self.calls if substring in call.text]


def gloss(text: str) -> str:
    """Word-by-word lookup, unknown tokens passed through unchanged."""
    words = [GLOSS.get(token, token) for token in text.split()]
    return " ".join(words).strip()
