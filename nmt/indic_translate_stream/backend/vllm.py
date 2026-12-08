# SPDX-License-Identifier: Apache-2.0
"""The vLLM-backed implementation, over the OpenAI-compatible chat API.

Streaming is on by default and not for display: nothing here renders tokens as
they arrive. It buys two things that matter to a live service.

*Time to first token.* Section 10 asks for TTFT, and a non-streaming call can
only report end-to-end. With streaming, the gap between submit and the first
delta is measured directly.

*Cancellation that reaches the GPU.* When a newer ASR hypothesis supersedes an
in-flight partial, dropping the asyncio task closes the HTTP response, and vLLM
aborts the sequence rather than decoding to completion for a result nobody will
read. On a Spark box shared with the ASR process that reclaimed capacity is the
whole point of cancelling.

Sampling is pinned to greedy by configuration (see Config.validate): LA-2 asks
whether two hypotheses agree, and under sampling they disagree for reasons that
have nothing to do with the source having stabilised.
"""

from __future__ import annotations

import asyncio
import json
import logging
from asr_observability import observe, payload_logging_enabled, trace_headers
from typing import Optional

from ..config import BackendConfig
from ..prompt import STOP_STRINGS, build_messages
from .base import BackendError, Stopwatch, TranslationResult

log = logging.getLogger("translate.backend.vllm")


class VllmBackend:
    def __init__(self, config: BackendConfig) -> None:
        try:
            import httpx
        except ImportError as error:  # pragma: no cover - deployment-only path
            raise BackendError(
                "pip install httpx -- required for the vLLM backend "
                "(the fake backend needs nothing)"
            ) from error

        self.config = config
        self._client = httpx.AsyncClient(
            base_url=config.url.rstrip("/"),
            timeout=httpx.Timeout(
                config.final_timeout_s, connect=config.connect_timeout_s
            ),
            headers={"Authorization": f"Bearer {config.api_key}"},
        )
        # Bounds in-flight requests across every session. vLLM queues happily,
        # but an unbounded queue turns one burst of partials into head-of-line
        # latency for the finals behind them.
        self._gate = asyncio.Semaphore(config.max_concurrency)

    # ------------------------------------------------------------- public --

    async def translate(
        self,
        text: str,
        *,
        target_language: str,
        max_new_tokens: int,
        timeout_s: float,
        request_id: str,
    ) -> TranslationResult:
        payload = {
            "model": self.config.model,
            "messages": build_messages(text, target_language),
            "temperature": self.config.temperature,
            "top_p": self.config.top_p,
            "seed": self.config.seed,
            "max_tokens": max_new_tokens,
            "stop": STOP_STRINGS,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        async with self._gate:
            try:
                return await asyncio.wait_for(
                    self._stream(payload, request_id), timeout=timeout_s
                )
            except asyncio.TimeoutError as error:
                raise BackendError(
                    f"translation timed out after {timeout_s}s (request {request_id})"
                ) from error

    async def health(self) -> bool:
        try:
            response = await self._client.get("/models", timeout=self.config.connect_timeout_s)
            response.raise_for_status()
            names = {entry.get("id") for entry in response.json().get("data", [])}
        except Exception:
            return False
        # Require OUR served-model-name: on a shared box the port could belong
        # to somebody else's server entirely.
        return self.config.model in names

    async def aclose(self) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------ internal --

    async def _stream(self, payload: dict, request_id: str) -> TranslationResult:
        watch = Stopwatch()
        ttft: Optional[float] = None
        chunks: list[str] = []
        prompt_tokens: Optional[int] = None
        completion_tokens: Optional[int] = None
        finish_reason: Optional[str] = None
        log_deltas = payload_logging_enabled()

        try:
            observe("translation.backend.request", backend="vllm", backend_request_id=request_id, payload=payload)
            async with self._client.stream(
                "POST", "/chat/completions", json=payload, headers=trace_headers()
            ) as response:
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", "replace")[:500]
                    raise BackendError(f"vLLM returned {response.status_code}: {body}")
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        event = json.loads(data)
                    except json.JSONDecodeError:
                        log.warning("undecodable stream chunk (request %s)", request_id)
                        continue
                    if log_deltas:
                        observe("translation.backend.delta", backend="vllm", backend_request_id=request_id, payload=event)
                    usage = event.get("usage")
                    if usage:
                        prompt_tokens = usage.get("prompt_tokens")
                        completion_tokens = usage.get("completion_tokens")
                    for choice in event.get("choices") or ():
                        piece = (choice.get("delta") or {}).get("content") or ""
                        if piece:
                            if ttft is None:
                                ttft = watch.elapsed
                            chunks.append(piece)
                        if choice.get("finish_reason"):
                            finish_reason = choice["finish_reason"]
        except asyncio.CancelledError:
            # Superseded. Let it propagate: the context manager closes the
            # response, which is what tells vLLM to abort the sequence.
            raise
        except BackendError:
            raise
        except Exception as error:
            raise BackendError(f"{type(error).__name__}: {error}") from error

        observe("translation.backend.response", backend="vllm", backend_request_id=request_id,
                duration_ms=round(watch.elapsed * 1000, 3), finish_reason=finish_reason)
        if finish_reason == "length":
            # Not an error -- but a truncated translation whose prefix LA-2
            # would happily commit, so it is worth seeing in the logs.
            log.warning(
                "translation hit max_tokens (request %s, %s chars in)",
                request_id,
                len(payload["messages"][0]["content"]),
            )
        return TranslationResult(
            text="".join(chunks).strip(),
            elapsed_s=watch.elapsed,
            ttft_s=ttft,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            truncated=finish_reason == "length",
        )
