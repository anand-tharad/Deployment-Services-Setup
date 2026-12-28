# SPDX-License-Identifier: Apache-2.0
"""Adaptive transcription pipeline.

Every retry and selection decision lives here. NeMo-Speech.cpp provides generic
inference primitives (per-request blank penalty, cache-aware streaming at a
chosen right context); nothing in this file leaks back into it, and
scripts/deploy.py stays a generic process manager that knows none of it.

Flow:
  1. canonicalize the upload once (caller's job; audio.py)
  2. RC3 cache-aware streaming at primary blank penalty
  3. non-empty -> return immediately, never second-guessed
  4. empty -> run RC3-BP1 (local, second decode) and RC6-BP0 (remote) CONCURRENTLY
  5. select one hypothesis by explicit policy
  6. return exactly one transcript

The local retry reuses the primary's encoder output rather than re-encoding the
same audio: the encoding is captured during the primary decode and re-decoded
under the retry penalty against a fresh prediction-network state. Measured at
23x cheaper than a second full pass (25ms vs 574ms on a 27.9s clip), so the
retry is effectively free and the encoder runs exactly once per request.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import nemo_sdk
from audio import CanonicalAudio
from rc6_client import Rc6Client, Rc6Unavailable

log = logging.getLogger("orchestrator.pipeline")


def _itn_model_dir() -> str:
    # Same grammar choice as entrypoint.sh, so RC3 retries also keep spoken decimals.
    base = os.environ.get("NEMOTRON_ITN_MODEL_DIR", "")
    if base and os.environ.get("NEMOTRON_ITN_KEEP_DECIMAL_WORDS", "0") == "1":
        return os.path.join(base, "keep_decimal_words")
    return base

SOURCE_RC3_BP0 = "rc3_bp0"
SOURCE_RC3_BP1 = "rc3_bp1"
SOURCE_RC6 = "rc6_bp0"

# Kept for callers that imported the old names.
SOURCE_PRIMARY = SOURCE_RC3_BP0
SOURCE_LOCAL_RETRY = SOURCE_RC3_BP1
SOURCE_REMOTE = SOURCE_RC6


@dataclass
class Attempt:
    """One decode attempt. Recorded whether or not it is selected, so the
    diagnostics needed to tune the policy later are always captured."""

    source: str
    text: str = ""
    elapsed_s: float = 0.0
    error: Optional[str] = None
    # Encoder output captured by this attempt, for a later re-decode. Owned by
    # the pipeline and released once the request is done.
    prepared: object = None
    # Whether this attempt reused a previous encoding instead of encoding.
    reused_encoding: bool = False

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def has_text(self) -> bool:
        return self.ok and bool(self.text.strip())


@dataclass
class Outcome:
    request_id: str
    text: str
    source: str
    duration_s: float
    total_s: float
    retried: bool
    attempts: List[Attempt] = field(default_factory=list)

    def diagnostics(self) -> Dict:
        return {
            "request_id": self.request_id,
            "selected": self.source,
            "retried": self.retried,
            "audio_s": round(self.duration_s, 3),
            "total_s": round(self.total_s, 3),
            "attempts": [
                {
                    "source": a.source,
                    "chars": len(a.text.strip()),
                    "elapsed_s": round(a.elapsed_s, 3),
                    "reused_encoding": a.reused_encoding,
                    "error": a.error,
                }
                for a in self.attempts
            ],
        }


class Pipeline:
    def __init__(self, config) -> None:
        self.config = config
        self.language = config.server.language

        log.info("loading RC3 model: %s", config.rc3.model_path)
        started = time.monotonic()
        self.recognizer = nemo_sdk.Recognizer(
            model_path=config.rc3.model_path,
            gpu=config.rc3.gpu,
            right_context=config.rc3.right_context,
            endpointing=False,  # one final per upload; this is a batch endpoint
            legacy_first_chunk=config.rc3.legacy_first_chunk,
            # Batching mixes concurrent streams (see docker/entrypoint.sh); retries must not.
            batching=False,
            state_arena_slots=config.rc3.state_arena_slots,
            itn_model_dir=_itn_model_dir(),
        )
        log.info("RC3 ready in %.2fs (lazy mmap; first decode builds graphs)",
                 time.monotonic() - started)

        # SDK calls are blocking C. They run on a bounded pool so the event loop
        # stays responsive and in-flight decodes never exceed the cache-aware
        # state arena, which throws rather than queueing when exhausted.
        self._pool = ThreadPoolExecutor(
            max_workers=config.rc3.max_concurrency, thread_name_prefix="rc3"
        )
        # Admission control. Bounds concurrent work before it reaches the pool,
        # so backpressure shows up as a 503 rather than an unbounded queue.
        self._admission = asyncio.Semaphore(config.rc3.max_concurrency)
        self.rc6 = Rc6Client(config.rc6)
        self._warmed = False

    # ---------------------------------------------------------------- RC3

    def _decode_sync(self, audio: CanonicalAudio, penalty: float, request_id: str):
        """Primary decode. Captures the encoder output so the retry, if it
        happens, does not re-encode. Returns (text, prepared)."""
        options = self.recognizer.options(
            language=self.language, blank_penalty=penalty, request_id=request_id
        )
        finals, prepared = self.recognizer.transcribe_capturing(
            audio.samples, audio.sample_rate, options, capture_encoding=True
        )
        return " ".join(f.text for f in finals if f.text).strip(), prepared

    def _redecode_sync(self, prepared, penalty: float, request_id: str) -> str:
        """Retry decode over the primary's frames. No encoder pass."""
        options = self.recognizer.options(
            language=self.language, blank_penalty=penalty, request_id=request_id
        )
        return self.recognizer.decode_prepared(prepared, options).text.strip()

    async def _rc3(
        self, audio: CanonicalAudio, penalty: float, source: str, request_id: str,
        prepared=None,
    ) -> Attempt:
        """Run RC3. With `prepared`, decode those frames instead of encoding
        again; the attempt records which path it took."""
        attempt = Attempt(source=source)
        attempt.reused_encoding = prepared is not None
        started = time.monotonic()
        loop = asyncio.get_running_loop()
        try:
            if prepared is not None:
                attempt.text = await asyncio.wait_for(
                    loop.run_in_executor(
                        self._pool, self._redecode_sync, prepared, penalty, request_id
                    ),
                    timeout=self.config.rc3.timeout_s,
                )
            else:
                text, captured = await asyncio.wait_for(
                    loop.run_in_executor(
                        self._pool, self._decode_sync, audio, penalty, request_id
                    ),
                    timeout=self.config.rc3.timeout_s,
                )
                attempt.text = text
                attempt.prepared = captured
        except asyncio.TimeoutError:
            attempt.error = "timeout after %.1fs" % self.config.rc3.timeout_s
        except Exception as error:  # a failed branch must not fail the request
            attempt.error = "%s: %s" % (type(error).__name__, error)
            log.exception("%s failed (request %s)", source, request_id)
        attempt.elapsed_s = time.monotonic() - started
        return attempt

    # ---------------------------------------------------------------- RC6

    async def _rc6(self, audio: CanonicalAudio, request_id: str) -> Attempt:
        attempt = Attempt(source=SOURCE_REMOTE)
        started = time.monotonic()
        try:
            result = await self.rc6.transcribe(
                audio.pcm16, audio.sample_rate, self.language, request_id
            )
            attempt.text = result.text
        except Rc6Unavailable as error:
            attempt.error = str(error)
        except Exception as error:
            attempt.error = "%s: %s" % (type(error).__name__, error)
            log.exception("RC6 failed (request %s)", request_id)
        attempt.elapsed_s = time.monotonic() - started
        return attempt

    # ------------------------------------------------------------ policy

    def _pick(self, preferred: Attempt, other: Attempt) -> Attempt:
        """Choose between two fallbacks, `preferred` winning a tie.

        Deliberately not score-based: RNNT scores are not comparable across
        right contexts or blank penalties without calibration. Deliberately
        not length-based either: a longer transcript from a high penalty is
        often hallucinated repetition rather than recovered speech.
        """
        if preferred.has_text:
            return preferred
        if other.has_text:
            return other
        # Both empty. Prefer a clean empty over an errored one, so the source
        # reported is honest about what actually happened.
        return preferred if preferred.ok else other

    def _select(self, local: Attempt, remote: Attempt) -> Attempt:
        """Choose between the two fallbacks.

        Deliberately not score-based: RNNT scores are not comparable across
        different right contexts without calibration. Deliberately not
        length-based either: a longer transcript from a high blank penalty is
        often hallucinated repetition, not recovered speech.
        """
        if local.has_text and remote.has_text:
            preferred = remote if self.config.policy.prefer == "rc6" else local
            return preferred
        if remote.has_text:
            return remote
        if local.has_text:
            return local
        # Both empty, or one errored and the other came back empty. Prefer a
        # successful empty over an errored one so the source is honest.
        return local if local.ok else remote

    # ----------------------------------------------------------- entrypoint

    async def transcribe(self, audio: CanonicalAudio, request_id: str = "") -> Outcome:
        request_id = request_id or uuid.uuid4().hex[:12]
        started = time.monotonic()
        if self.config.policy.primary == "rc6":
            return await self._rc6_first(audio, request_id, started)
        return await self._rc3_first(audio, request_id, started)

    def _outcome(self, request_id, chosen, audio, started, retried, attempts) -> Outcome:
        return Outcome(
            request_id=request_id,
            text=chosen.text.strip(),
            source=chosen.source,
            duration_s=audio.duration_s,
            total_s=time.monotonic() - started,
            retried=retried,
            attempts=attempts,
        )

    # ------------------------------------------------------- rc6 primary

    async def _rc6_first(self, audio, request_id, started) -> Outcome:
        """RC6 answers; on an empty answer RC3 decodes at both penalties.

        The two RC3 attempts share ONE encoder pass: the bp0 decode captures
        the encoding and bp1 re-decodes those same frames. Running them as
        genuinely parallel tasks would encode the audio twice for no benefit,
        since decoding is the cheap half.
        """
        primary = await self._rc6(audio, request_id)
        attempts: List[Attempt] = [primary]
        if primary.has_text or not self.config.policy.retry_on_empty_only:
            return self._outcome(request_id, primary, audio, started, False, attempts)

        prepared = None
        try:
            async with self._admission:
                bp0 = await self._rc3(
                    audio, self.config.rc3.primary_blank_penalty, SOURCE_RC3_BP0, request_id)
                prepared, bp0.prepared = bp0.prepared, None
                bp1 = await self._rc3(
                    audio, self.config.rc3.retry_blank_penalty, SOURCE_RC3_BP1,
                    request_id, prepared=prepared)
        finally:
            if prepared is not None:
                prepared.close()

        attempts.extend([bp0, bp1])
        preferred, other = ((bp1, bp0) if self.config.policy.prefer == SOURCE_RC3_BP1
                            else (bp0, bp1))
        chosen = self._pick(preferred, other)
        return self._outcome(request_id, chosen, audio, started, True, attempts)

    # ------------------------------------------------------- rc3 primary

    async def _rc3_first(self, audio, request_id, started) -> Outcome:
        """RC3 answers; on an empty answer the local penalty retry races RC6."""
        async with self._admission:
            primary = await self._rc3(
                audio, self.config.rc3.primary_blank_penalty, SOURCE_RC3_BP0, request_id)
        attempts: List[Attempt] = [primary]
        prepared, primary.prepared = primary.prepared, None
        try:
            if primary.has_text or not self.config.policy.retry_on_empty_only:
                return self._outcome(request_id, primary, audio, started, False, attempts)

            async def local_branch() -> Attempt:
                async with self._admission:
                    # Reuse the primary's frames; fall back to a full pass if
                    # capture was unavailable, so the retry degrades rather
                    # than disappears.
                    return await self._rc3(
                        audio, self.config.rc3.retry_blank_penalty, SOURCE_RC3_BP1,
                        request_id, prepared=prepared)

            try:
                local, remote = await asyncio.wait_for(
                    asyncio.gather(local_branch(), self._rc6(audio, request_id)),
                    timeout=self.config.policy.fallback_deadline_s,
                )
            except asyncio.TimeoutError:
                local = Attempt(source=SOURCE_RC3_BP1, error="fallback deadline exceeded")
                remote = Attempt(source=SOURCE_RC6, error="fallback deadline exceeded")

            attempts.extend([local, remote])
            preferred, other = ((remote, local) if self.config.policy.prefer == SOURCE_RC6
                                else (local, remote))
            chosen = self._pick(preferred, other)
            return self._outcome(request_id, chosen, audio, started, True, attempts)
        finally:
            if prepared is not None:
                prepared.close()

    # ------------------------------------------------------------ lifecycle

    async def warmup(self, seconds: float = 0.5) -> None:
        """Build the encoder graphs before the first real request, so its
        latency is not charged graph construction (measured ~0.7s vs ~0.3s)."""
        if self._warmed:
            return
        import ctypes

        n = int(seconds * 16000)
        silence = (ctypes.c_float * n)()
        audio = CanonicalAudio(
            pcm16=b"\x00\x00" * n, samples=silence, sample_rate=16000, duration_s=seconds
        )
        await self._rc3(audio, self.config.rc3.primary_blank_penalty, "warmup", "warmup")
        self._warmed = True
        log.info("RC3 warmup complete")

    def close(self) -> None:
        self._pool.shutdown(wait=True, cancel_futures=False)
        self.recognizer.close()

    def status(self) -> dict:
        return {
            "rc3": {
                "model": self.config.rc3.model_path,
                "right_context": self.config.rc3.right_context,
                "mode": self.config.rc3.mode,
                "legacy_first_chunk": self.config.rc3.legacy_first_chunk,
                "max_concurrency": self.config.rc3.max_concurrency,
                "warmed": self._warmed,
            },
            "rc6": self.rc6.status(),
            "policy": {
                "primary": self.config.policy.primary,
                "prefer": self.config.policy.prefer,
                "primary_bp": self.config.rc3.primary_blank_penalty,
                "retry_bp": self.config.rc3.retry_blank_penalty,
            },
        }
