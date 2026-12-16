# SPDX-License-Identifier: Apache-2.0
"""One session's translation engine: ASR events in, translation events out.

Two paths, deliberately kept apart:

*The provisional path* is a per-utterance pump. It waits for a hypothesis to
become eligible (scheduler.py), submits it, and publishes the answer as live
text for the listener to read while the speaker is still talking. LA-2
(la2.py) splits that text in two: a stable prefix that two consecutive
hypotheses agreed on, which only grows and whose bytes never change, and a
pending tail that may be rewritten. That split is what lets a client append
instead of re-rendering the line on every update.

It translates the open *window* rather than the whole transcript
(preview.py), because an utterance here may run for minutes and
re-translating all of it on every update is quadratic -- measured, it stops
working past about 600 characters. Windows are a display device only: no
commit is sent, the audio is never cut, and the committed translation still
sees every word.

Stable is not committed. Nothing this path publishes is binding.

*The final path* starts when the ASR's authoritative transcript arrives. It
submits that complete transcript as one fresh request, and its answer is the
committed text: the only committed text there is. It never reads the live
text or any partial hypothesis (principle 5); it only *compares* against what
was last displayed, to record whether the two resembled each other.

Why commitment waits for the full transcript: a partial hypothesis translates
half a sentence, and Hindi is verb-final while English is not, so a growing
source routinely *prepends* English words rather than extending them --
measured, on real clips: "in the bag" then "pain in the bag" then "there is
pain in the bag". A stable prefix is still worth showing, because it stops the
line flickering, but it is not evidence that the sentence frame is right.

Two invariants hold it together:

1.  A response is applied only if its source revision is newer than the newest
    already applied. Out-of-order answers are dropped, not merged.
2.  The authoritative translation is always published and always replaces the
    provisional text, whether or not the two resemble each other.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable, Optional

from ..backend.base import BackendError, TranslationBackend
from ..config import Config
from .. import english_itn, postprocess
from . import events as ev
from . import scheduler
from . import tokens as tk
from .events import AsrEvent
from .preview import Window
from .state import SessionState, UtteranceState

log = logging.getLogger("translate.engine")

Emit = Callable[[dict], Awaitable[None]]


#: Said to the client, so the reason is actionable rather than a bare slug.
_STALL_DETAIL = {
    "source_too_long": (
        "the utterance is too long to translate inside the live budget; the "
        "full transcript will still be translated when the utterance ends. "
        "Enable the ASR's silence endpointing to get shorter utterances."
    ),
    "request_budget_spent": (
        "this utterance has used its live-translation request budget; the "
        "full transcript will still be translated when it ends"
    ),
    "repeated_failures": (
        "live translation kept failing or timing out, so it has been stopped "
        "for this utterance; the full transcript will still be translated"
    ),
}


def _compare(displayed: str, authoritative: str) -> tuple[bool, int]:
    """How much of the live text survived into the committed translation.

    Compared on normalised tokens: the model's greedy decode varies casing and
    punctuation between requests, and counting that as a difference would make
    this measure the decoder rather than the translation.
    """
    if not displayed:
        return False, 0
    displayed_tokens = tk.normalized(tk.tokenize(displayed))
    final_tokens = tk.normalized(tk.tokenize(authoritative))
    kept = tk.common_prefix_len(displayed_tokens, final_tokens)
    return kept != len(displayed_tokens), kept


class _Runtime:
    """Per-utterance asyncio plumbing, kept out of the serialisable state."""

    __slots__ = ("changed", "pump", "inflight", "revision_of", "closed")

    def __init__(self) -> None:
        self.changed = asyncio.Event()
        self.pump: Optional[asyncio.Task] = None
        self.inflight: set[asyncio.Task] = set()
        # Which source revision each in-flight request is translating, so the
        # oldest can be identified when a slot has to be reclaimed.
        self.revision_of: dict[asyncio.Task, int] = {}
        self.closed = False

    def wake(self) -> None:
        self.changed.set()

    def forget(self, task: asyncio.Task) -> None:
        self.inflight.discard(task)
        self.revision_of.pop(task, None)


class TranslationEngine:
    def __init__(
        self,
        config: Config,
        backend: TranslationBackend,
        emit: Emit,
        *,
        session_id: Optional[str] = None,
    ) -> None:
        self.config = config
        self.backend = backend
        self._emit = emit
        self.state = SessionState()
        if session_id:
            self.state.session_id = session_id
        self._runtimes: dict[int, _Runtime] = {}
        self._final_tasks: set[asyncio.Task] = set()
        self._sequence = 0

    # ----------------------------------------------------------- ingress --

    async def handle(self, event: AsrEvent) -> None:
        """Apply one inbound ASR event. Never blocks on inference."""
        if event.sequence is not None:
            if event.sequence <= self.state.last_sequence:
                # A replayed or reordered transcript event. Dropping it is the
                # only safe move: applying it would walk the source backwards.
                log.warning(
                    "dropping out-of-order ASR event seq=%s (seen %s) session=%s",
                    event.sequence,
                    self.state.last_sequence,
                    self.state.session_id,
                )
                return
            self.state.last_sequence = event.sequence

        if event.type == ev.SESSION_STARTED:
            self.state.asr_session_id = event.session_id
            log.info(
                "session %s bound to ASR session %s",
                self.state.session_id,
                event.session_id or "(none)",
            )
        elif event.type == ev.PARTIAL_TRANSCRIPT:
            await self._on_partial(event)
        elif event.type == ev.ENDPOINT_DETECTED:
            await self._on_endpoint(event)
        elif event.type == ev.FINAL_TRANSCRIPT:
            await self._on_final(event)
        elif event.type == ev.SESSION_ENDED:
            await self.finish()
        elif event.type == ev.ASR_ERROR:
            log.warning(
                "ASR reported an error on session %s: %s",
                self.state.session_id,
                event.raw.get("message"),
            )

    async def _on_partial(self, event: AsrEvent) -> None:
        utterance = self.state.ensure_active()
        runtime = self._runtime(utterance)
        if not utterance.accept_source(event.text):
            return
        runtime.wake()
        if runtime.pump is None and self.config.partial.enabled:
            runtime.pump = asyncio.create_task(
                self._pump(utterance, runtime),
                name=f"pump-{self.state.session_id}-{utterance.utterance_id}",
            )

    async def _on_endpoint(self, event: AsrEvent) -> None:
        utterance = self.state.active
        if utterance is None:
            # Endpoint with no partials: a turn whose audio produced nothing
            # until the final. Open the utterance so the final has a home.
            utterance = self.state.open_utterance()
        utterance.status.endpoint_detected = True
        complaint = utterance.bind_asr_id(event.utterance_id)
        if complaint:
            log.warning("%s (session %s)", complaint, self.state.session_id)
        # Section 5: stop scheduling, invalidate what is queued or running.
        # The final is seconds away and wants the GPU.
        await self._stop_partials(utterance, cancel_inflight=True)

    async def _on_final(self, event: AsrEvent) -> None:
        utterance = self.state.active
        if utterance is None or utterance.status.final_transcript_received:
            utterance = self.state.open_utterance()
        complaint = utterance.bind_asr_id(event.utterance_id)
        if complaint:
            log.warning("%s (session %s)", complaint, self.state.session_id)

        utterance.source.final_transcript = event.text
        utterance.status.final_transcript_received = True
        utterance.status.endpoint_detected = True
        utterance.metrics.final_transcript_at = time.monotonic()
        await self._stop_partials(utterance, cancel_inflight=True)

        # The next partial belongs to the next turn, and the authoritative
        # translation must not hold up the socket while it runs.
        self.state.close_active()
        task = asyncio.create_task(
            self._translate_final(utterance),
            name=f"final-{self.state.session_id}-{utterance.utterance_id}",
        )
        self._final_tasks.add(task)
        task.add_done_callback(self._final_tasks.discard)

    # ------------------------------------------------------ partial path --

    async def _pump(self, utterance: UtteranceState, runtime: _Runtime) -> None:
        """Schedule and submit. One of these per open utterance.

        The pump never waits on an answer; each request applies itself when it
        lands (``_run_partial``). That is what lets a newer hypothesis be
        submitted the instant it becomes eligible instead of queueing behind
        an answer that is already obsolete -- and it is why out-of-order
        responses are a real case here rather than a theoretical one, which is
        what the revision guard in ``_apply_partial`` exists for.
        """
        partial = self.config.partial
        try:
            while not runtime.closed:
                # A window can become sealable without any new request; do
                # that before asking whether to spend one.
                if await self._seal_ready_window(utterance):
                    continue
                decision = scheduler.decide(utterance, partial, time.monotonic())
                if not decision.fire:
                    if decision.reason in ("utterance_closed", "partials_disabled"):
                        return
                    if decision.stalled:
                        await self._report_stall(utterance, decision.reason)
                    await self._sleep_until_change(runtime, decision.wait_s)
                    continue
                # Firing again means whatever stalled us has cleared.
                utterance.status.stalled_reason = None
                if not await self._make_room(utterance, runtime):
                    continue
                self._submit_partial(utterance, runtime)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "partial pump failed (session %s utterance %s)",
                self.state.session_id,
                utterance.utterance_id,
            )

    async def _make_room(self, utterance: UtteranceState, runtime: _Runtime) -> bool:
        """Ensure a request slot is free. False if the caller should re-decide.

        At capacity there are two honest options, and which is right depends
        on whether the source is still moving. Cancelling the oldest hands the
        decode slot straight back -- a closed vLLM response aborts the
        sequence -- at the cost of a hypothesis LA-2 could have compared
        against. Waiting keeps that hypothesis but lets the newest source sit
        unqueried. Default is to cancel, because while someone is still
        speaking the newest source is the only one worth spending on.
        """
        partial = self.config.partial
        while len(runtime.inflight) >= partial.max_in_flight and not runtime.closed:
            if partial.cancel_superseded:
                oldest = min(runtime.inflight, key=lambda task: runtime.revision_of[task])
                runtime.inflight.discard(oldest)
                oldest.cancel()
                utterance.metrics.partial_cancelled += 1
                await asyncio.gather(oldest, return_exceptions=True)
                return True
            done, _ = await asyncio.wait(
                set(runtime.inflight), return_when=asyncio.FIRST_COMPLETED
            )
            runtime.inflight.difference_update(done)
            return False
        return not runtime.closed

    def _submit_partial(self, utterance: UtteranceState, runtime: _Runtime) -> None:
        revision = utterance.source.revision
        # Only the part of the transcript not previewed yet. The committed
        # path still translates the whole thing; see preview.py.
        window = utterance.preview.window(
            utterance.source.current_hypothesis,
            self.config.partial.preview_window_chars,
        )
        utterance.last_submitted_source = window.text
        utterance.last_submitted_at = time.monotonic()
        utterance.metrics.partial_requests += 1
        request_id = f"{self.state.session_id}:{utterance.utterance_id}:p{revision}"
        task = asyncio.create_task(
            self._run_partial(utterance, runtime, window, revision, request_id),
            name=request_id,
        )
        runtime.inflight.add(task)
        runtime.revision_of[task] = revision
        task.add_done_callback(runtime.forget)

    async def _run_partial(
        self,
        utterance: UtteranceState,
        runtime: _Runtime,
        window: Window,
        revision: int,
        request_id: str,
    ) -> None:
        try:
            result = await self.backend.translate(
                window.text,
                target_language=self.config.language.target,
                max_new_tokens=self.config.backend.max_new_tokens,
                timeout_s=self.config.backend.partial_timeout_s,
                request_id=request_id,
            )
        except asyncio.CancelledError:
            raise
        except BackendError as error:
            utterance.metrics.partial_failed += 1
            utterance.metrics.consecutive_failures += 1
            # A partial is disposable: log it, keep the utterance alive, and
            # let the final carry it. But a *run* of these means the source
            # has outgrown the partial budget, and the circuit breaker in the
            # scheduler stops us burning one timeout after another.
            log.warning(
                "partial translation failed (session %s utterance %s, %s in a row): %s",
                self.state.session_id,
                utterance.utterance_id,
                utterance.metrics.consecutive_failures,
                error,
            )
            runtime.wake()
            return
        await self._apply_partial(utterance, window, revision, result.text)
        # A finished request frees a slot; the pump may now have work to do.
        runtime.wake()

    async def _sleep_until_change(self, runtime: _Runtime, wait_s: float) -> None:
        runtime.changed.clear()
        if wait_s == scheduler.FOREVER:
            await runtime.changed.wait()
            return
        try:
            await asyncio.wait_for(runtime.changed.wait(), timeout=max(wait_s, 0.0))
        except asyncio.TimeoutError:
            return

    async def _apply_partial(
        self, utterance: UtteranceState, window: Window, revision: int, hypothesis: str
    ) -> None:
        provisional = utterance.provisional
        preview = utterance.preview
        utterance.metrics.partial_responses += 1

        log.debug(
            "partial translate (session %s utterance %s revision %s): %r -> %r",
            self.state.session_id,
            utterance.utterance_id,
            revision,
            window.text,
            hypothesis,
        )

        if revision <= provisional.applied_revision:
            # Invariant 1. An older answer that overtook a newer one.
            utterance.metrics.partial_discarded_stale += 1
            log.info(
                "discarding stale partial revision %s (applied %s) session %s utterance %s",
                revision,
                provisional.applied_revision,
                self.state.session_id,
                utterance.utterance_id,
            )
            return
        if utterance.status.endpoint_detected:
            # The authoritative path owns this utterance now. Publishing more
            # live text would be a backwards step for the client.
            utterance.metrics.partial_discarded_stale += 1
            return

        if preview.settled_chars > window.start:
            # A seal moved past this window while its request was in flight,
            # so the answer describes source that is already settled and
            # applying it would duplicate text.
            #
            # The comparison is "has the cursor moved past where this window
            # began", not "does the cursor equal that offset": a window's
            # start skips leading whitespace, so it sits one character past
            # the cursor for every window after the first, and an equality
            # check here discards every one of them.
            utterance.metrics.partial_discarded_stale += 1
            return

        utterance.metrics.consecutive_failures = 0
        provisional.applied_revision = revision
        provisional.applied_source = window.text
        provisional.previous_hypothesis = provisional.current_hypothesis
        provisional.current_hypothesis = hypothesis

        sealed = preview.should_seal(window)
        if sealed:
            # Append this window's own translation and open a fresh one. The
            # text already on screen does not change: what was pending is
            # promoted to stable.
            preview.seal(window, hypothesis)
            stable, pending, resynced = preview.settled_text, "", False
            log.info(
                "preview window sealed (session %s utterance %s): %s chars of "
                "source settled, %s windows so far",
                self.state.session_id,
                utterance.utterance_id,
                preview.settled_chars,
                preview.windows_sealed,
            )
        else:
            previous_stable = preview.agreement.stable
            update = preview.agreement.update(hypothesis)
            stable = preview.stable_text(update.stable)
            pending, resynced = update.pending, update.resynced
            if resynced:
                # The model abandoned a prefix we had marked stable. The line
                # is rewritten rather than appended; the client is told so.
                log.info(
                    "stable prefix resynced (session %s utterance %s revision %s): "
                    "%r -> %r",
                    self.state.session_id,
                    utterance.utterance_id,
                    revision,
                    previous_stable,
                    update.stable,
                )
            elif update.newly_stable:
                log.debug(
                    "stable prefix extended (session %s utterance %s revision %s): "
                    "+%r (now %r)",
                    self.state.session_id,
                    utterance.utterance_id,
                    revision,
                    update.newly_stable,
                    update.stable,
                )
            if not update.changed:
                return

        provisional.stable_text = stable
        provisional.pending_text = pending

        if utterance.metrics.first_translation_at is None:
            utterance.metrics.first_translation_at = time.monotonic()
        await self._publish(
            ev.TRANSLATION_PARTIAL,
            utterance,
            revision=revision,
            source_text=window.text,
            stable_text=stable,
            pending_text=pending,
            resynced=resynced,
            window_sealed=sealed,
            settled_chars=preview.settled_chars,
            is_final=False,
        )

    async def _seal_ready_window(self, utterance: UtteranceState) -> bool:
        """Seal the open window when its translation is already in hand.

        A window submitted while it was still the live edge becomes truncated
        later, once enough source arrives behind it to hit the cap -- and the
        capped window is then byte-identical to what was already submitted.
        The scheduler correctly declines to resubmit unchanged source, and
        sealing used to happen only when a response landed, so the preview
        wedged there permanently: no new request, therefore no seal, therefore
        no new window, forever.

        Sealing here costs nothing: the translation of exactly this window is
        the one most recently applied.
        """
        preview = utterance.preview
        provisional = utterance.provisional
        window = preview.window(
            utterance.source.current_hypothesis,
            self.config.partial.preview_window_chars,
        )
        if not window.truncated or not window.text:
            return False
        if provisional.applied_source != window.text:
            return False
        translation = provisional.current_hypothesis
        if not translation:
            return False

        preview.seal(window, translation)
        log.info(
            "preview window sealed without a new request (session %s utterance "
            "%s): %s chars settled, %s windows",
            self.state.session_id,
            utterance.utterance_id,
            preview.settled_chars,
            preview.windows_sealed,
        )
        provisional.stable_text = preview.settled_text
        provisional.pending_text = ""
        await self._publish(
            ev.TRANSLATION_PARTIAL,
            utterance,
            revision=utterance.source.revision,
            source_text=window.text,
            stable_text=preview.settled_text,
            pending_text="",
            resynced=False,
            window_sealed=True,
            settled_chars=preview.settled_chars,
            is_final=False,
        )
        return True

    async def _report_stall(self, utterance: UtteranceState, reason: str) -> None:
        """Say once that live translation has stopped, and why.

        Without this the client watches a frozen English line while the
        transcript keeps growing, which is indistinguishable from the service
        having died. The utterance is not lost -- the final transcript is
        still translated in full -- so this is a notice, not an error.
        """
        if utterance.status.stalled_reason == reason:
            return
        utterance.status.stalled_reason = reason
        log.info(
            "live translation stalled (session %s utterance %s): %s",
            self.state.session_id,
            utterance.utterance_id,
            reason,
        )
        await self._publish(
            ev.TRANSLATION_STALLED,
            utterance,
            reason=reason,
            source_chars=len(utterance.source.current_hypothesis),
            partial_requests=utterance.metrics.partial_requests,
            detail=_STALL_DETAIL.get(reason, ""),
            is_final=False,
        )

    def _final_output(self, text: str) -> str:
        """English ITN, finals only (partials go out as the model wrote them)."""
        language = self.config.language
        return english_itn.load(language.english_itn_far)(text) if language.english_itn else text

    # -------------------------------------------------------- final path --

    async def _translate_final(self, utterance: UtteranceState) -> None:
        """The committed text. Built from the final transcript and nothing else."""
        source = utterance.authoritative_source
        displayed = utterance.provisional.displayed_text

        if not source:
            # An empty final is a real outcome (silence, a dropped turn), not
            # an error. Publish it so the client can clear the live text
            # rather than leaving a guess on screen.
            utterance.final_translation = ""
            utterance.status.translation_completed = True
            utterance.metrics.final_translation_at = time.monotonic()
            await self._publish_final(
                utterance, "", "", displayed, raw_text="", raw_translation="", empty_source=True
            )
            return

        # ASR owns source ITN and punctuation.
        display_source = source

        attempts = self.config.final.retries + 1
        last_error: Optional[Exception] = None
        for attempt in range(attempts):
            request_id = f"{self.state.session_id}:{utterance.utterance_id}:final{attempt}"
            try:
                result = await self.backend.translate(
                    display_source,
                    target_language=self.config.language.target,
                    max_new_tokens=self.config.backend.final_max_new_tokens,
                    timeout_s=self.config.backend.final_timeout_s,
                    request_id=request_id,
                )
            except asyncio.CancelledError:
                raise
            except BackendError as error:
                last_error = error
                log.warning(
                    "final translation attempt %s/%s failed (session %s utterance %s): %s",
                    attempt + 1,
                    attempts,
                    self.state.session_id,
                    utterance.utterance_id,
                    error,
                )
                if attempt + 1 < attempts:
                    await asyncio.sleep(self.config.final.retry_backoff_s)
                continue

            log.info(
                "final translate (session %s utterance %s): elapsed_s=%.4f",
                self.state.session_id,
                utterance.utterance_id,
                result.elapsed_s,
            )
            final_translation = await postprocess.apply_post_translation(
                self._final_output(result.text), display_source, self.config.postprocess
            )
            utterance.final_translation = final_translation
            utterance.status.translation_completed = True
            utterance.metrics.final_translation_at = time.monotonic()
            await self._publish_final(
                utterance,
                final_translation,
                display_source,
                displayed,
                raw_text=source,
                raw_translation=result.text,
                ttft_s=result.ttft_s,
            )
            return

        await self._publish(
            ev.TRANSLATION_ERROR,
            utterance,
            message=f"final translation failed: {last_error}",
            source_text=source,
            is_final=True,
        )

    async def _publish_final(
        self,
        utterance: UtteranceState,
        translation: str,
        source: str,
        displayed: str,
        *,
        raw_text: str,
        raw_translation: str,
        empty_source: bool = False,
        ttft_s: Optional[float] = None,
    ) -> None:
        """Publish the committed text, and say what it replaced.

        This event is always a replacement: whatever live text the client had
        on screen for this utterance is superseded by ``translation``, whether
        or not the two resemble each other. The comparison fields are there to
        be measured, not acted on -- a client replaces either way. A high rate
        of ``differs_from_displayed`` is the signal that showing live text is
        costing more in churn than it is buying in responsiveness.
        """
        differs, kept = _compare(displayed, translation)
        utterance.status.differed_from_provisional = differs
        if differs and displayed:
            log.info(
                "final differs from displayed text (session %s utterance %s): "
                "%r -> %r",
                self.state.session_id,
                utterance.utterance_id,
                displayed,
                translation,
            )
        fields = {
            "source_text": source,
            "translation": translation,
            "raw_text": raw_text,
            "raw_translation": raw_translation,
            "is_final": True,
            "replaces_displayed_text": True,
            "previous_displayed_text": displayed,
            "differs_from_displayed": differs,
            "displayed_prefix_kept_tokens": kept,
        }
        if empty_source:
            fields["empty_source"] = True
        else:
            fields["latency_s"] = round(utterance.metrics.final_latency_s or 0.0, 3)
            if ttft_s is not None:
                fields["ttft_s"] = round(ttft_s, 4)
        await self._publish(ev.TRANSLATION_FINAL, utterance, **fields)

    # ------------------------------------------------------- lifecycle ----

    def _runtime(self, utterance: UtteranceState) -> _Runtime:
        runtime = self._runtimes.get(utterance.utterance_id)
        if runtime is None:
            runtime = _Runtime()
            self._runtimes[utterance.utterance_id] = runtime
        return runtime

    async def _stop_partials(
        self, utterance: UtteranceState, *, cancel_inflight: bool
    ) -> None:
        runtime = self._runtimes.get(utterance.utterance_id)
        if runtime is None:
            return
        runtime.closed = True
        runtime.wake()
        tasks: list[asyncio.Task] = []
        if runtime.pump is not None:
            runtime.pump.cancel()
            tasks.append(runtime.pump)
            runtime.pump = None
        if cancel_inflight:
            for task in list(runtime.inflight):
                task.cancel()
                tasks.append(task)
                utterance.metrics.partial_cancelled += 1
            runtime.inflight.clear()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def finish(self, *, timeout_s: Optional[float] = None) -> dict:
        """Drain in-flight finals, then report. Called on session_ended.

        The wait has to outlast a translation, not merely be "generous". This
        was hardcoded to 30 s, which is shorter than the time the backend is
        allowed to take (final_timeout_s), so a long utterance queued behind
        another one was abandoned here and the session closed with its
        committed translation still running -- the deliverable, dropped by the
        innermost deadline in the chain. Caught on a 1273-character clip at
        concurrency 2, where translations of 16-19 s were normal.
        """
        if self.state.ended:
            return self.state.summary()
        self.state.ended = True
        if timeout_s is None:
            # Outlast the backend, plus room for queueing behind other
            # sessions' finals.
            timeout_s = self.config.backend.final_timeout_s + 30.0
        for utterance in list(self.state.utterances.values()):
            await self._stop_partials(utterance, cancel_inflight=True)
        if self._final_tasks:
            # A final in flight is the one thing worth waiting for at the end
            # of a session: it is the deliverable.
            pending = set(self._final_tasks)
            _, still_running = await asyncio.wait(pending, timeout=timeout_s)
            if still_running:
                log.warning(
                    "session %s ended with %d committed translation(s) still "
                    "running after %ss; they will not be delivered",
                    self.state.session_id,
                    len(still_running),
                    timeout_s,
                )
        summary = self.state.summary()
        await self._emit(
            {
                "type": ev.TRANSLATION_SESSION_ENDED,
                "session_id": self.state.session_id,
                "sequence": self._next_sequence(),
                **summary,
            }
        )
        return summary

    async def aclose(self) -> None:
        """Hard stop: drop everything without waiting. The socket is gone."""
        self.state.ended = True
        tasks: list[asyncio.Task] = list(self._final_tasks)
        for runtime in self._runtimes.values():
            runtime.closed = True
            runtime.wake()
            if runtime.pump is not None:
                runtime.pump.cancel()
                tasks.append(runtime.pump)
            tasks.extend(runtime.inflight)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._runtimes.clear()
        self._final_tasks.clear()
        self.state.utterances.clear()
        self.state.active = None

    # --------------------------------------------------------- egress -----

    def _next_sequence(self) -> int:
        self._sequence += 1
        return self._sequence

    async def _publish(self, kind: str, utterance: UtteranceState, **fields) -> None:
        event = {
            "type": kind,
            "session_id": self.state.session_id,
            "utterance_id": utterance.utterance_id,
            "sequence": self._next_sequence(),
            "t": round(time.monotonic() - self.state.started_at, 3),
        }
        if utterance.asr_utterance_id is not None:
            event["asr_utterance_id"] = utterance.asr_utterance_id
        event.update(fields)
        await self._emit(event)
