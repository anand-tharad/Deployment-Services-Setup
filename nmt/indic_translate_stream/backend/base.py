# SPDX-License-Identifier: Apache-2.0
"""What the rest of the service is allowed to know about the model.

One method: text in, text out, cancellable. Everything above this line -- the
scheduler, LA-2, reconciliation -- is pure state machine, which is why the
whole of section 10's functional list runs against FakeBackend with no GPU.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional, Protocol


class BackendError(RuntimeError):
    """The model did not answer. Carries no partial text: a truncated
    translation is worse than none, because LA-2 would commit its prefix."""


@dataclass(frozen=True)
class TranslationResult:
    text: str
    # Wall time from submit to complete, for the latency metrics in section 10.
    elapsed_s: float
    # Set when the server reports it; None when the backend cannot measure it.
    ttft_s: Optional[float] = None
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    #: The model stopped because it hit max_new_tokens, not because it was
    #: finished. The text is a prefix of the real translation, and nothing
    #: downstream can tell that by looking at it -- so it is carried here
    #: rather than left to a log line nobody reads.
    truncated: bool = False


class TranslationBackend(Protocol):
    """Implemented by VllmBackend and FakeBackend."""

    async def translate(
        self,
        text: str,
        *,
        target_language: str,
        max_new_tokens: int,
        timeout_s: float,
        request_id: str,
    ) -> TranslationResult:
        """Translate one complete source text.

        Must raise :class:`BackendError` on failure and
        :class:`asyncio.CancelledError` when the caller cancels -- the
        scheduler cancels superseded partials, and a backend that swallowed
        cancellation would keep the GPU busy on a hypothesis nobody wants.
        """

    async def health(self) -> bool:
        """Cheap readiness probe. False rather than raising."""

    async def aclose(self) -> None:
        ...


class Stopwatch:
    """Monotonic timer, so a clock step cannot produce a negative latency."""

    __slots__ = ("_start",)

    def __init__(self) -> None:
        self._start = time.monotonic()

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self._start
