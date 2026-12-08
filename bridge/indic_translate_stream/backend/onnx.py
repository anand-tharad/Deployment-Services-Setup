# SPDX-License-Identifier: Apache-2.0
"""The ONNX Runtime backed implementation, talking to onnx_server/app.py.

Unlike VllmBackend there is no SSE token stream over the wire: the server's
decode loop is ours (greedy, over three ONNX Runtime sessions with a KV
cache), so it measures a real time-to-first-token itself and reports it as a
plain field, rather than this backend inferring one from stream chunks.

Cancellation is weaker than VllmBackend's. There, closing the HTTP response
tells vLLM to abort the in-flight sequence. Here, closing the connection does
not stop the server's decode loop once dispatched -- ONNX Runtime calls are
synchronous C++ calls with no cancellation hook wired up on the server side.
Acceptable for this model: these are single-sentence partial/final
translations in the tens-to-low-hundreds of milliseconds, not vLLM's longer
generations, so a few stranded decodes cost little. cancel_superseded should
stay off for the same reason it is off by default for vLLM -- see
config.py:PartialConfig.cancel_superseded.
"""

from __future__ import annotations

import asyncio
import logging
from asr_observability import observe, trace_headers
from typing import Optional

from ..config import BackendConfig
from .base import BackendError, Stopwatch, TranslationResult

log = logging.getLogger("translate.backend.onnx")


class OnnxBackend:
    def __init__(self, config: BackendConfig) -> None:
        try:
            import httpx
        except ImportError as error:  # pragma: no cover - deployment-only path
            raise BackendError(
                "pip install httpx -- required for the onnx backend "
                "(the fake backend needs nothing)"
            ) from error

        self.config = config
        self._client = httpx.AsyncClient(
            base_url=config.url.rstrip("/"),
            timeout=httpx.Timeout(config.final_timeout_s, connect=config.connect_timeout_s),
        )
        # Same role as VllmBackend's gate: bounds in-flight requests across
        # every session so a burst of partials cannot queue ahead of a final.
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
            "text": text,
            "src_lang": self.config.source_language,
            "tgt_lang": target_language,
            "max_new_tokens": max_new_tokens,
        }
        watch = Stopwatch()
        async with self._gate:
            try:
                response = await asyncio.wait_for(
                    self._client.post("/translate", json=payload, headers=trace_headers()), timeout=timeout_s
                )
            except asyncio.TimeoutError as error:
                raise BackendError(
                    f"translation timed out after {timeout_s}s (request {request_id})"
                ) from error
            except asyncio.CancelledError:
                raise
            except Exception as error:
                raise BackendError(f"{type(error).__name__}: {error}") from error

        observe("translation.backend.response", backend="onnx", backend_request_id=request_id,
                status=response.status_code, duration_ms=round(watch.elapsed * 1000, 3))
        if response.status_code >= 400:
            body = response.text[:500]
            raise BackendError(
                f"onnx server returned {response.status_code} (request {request_id}): {body}"
            )

        data = response.json()
        return TranslationResult(
            text=data["text"],
            elapsed_s=watch.elapsed,
            ttft_s=data.get("ttft_s"),
            prompt_tokens=data.get("prompt_tokens"),
            completion_tokens=data.get("completion_tokens"),
            truncated=bool(data.get("truncated", False)),
        )

    async def health(self) -> bool:
        try:
            response = await self._client.get("/health", timeout=self.config.connect_timeout_s)
            return response.status_code == 200
        except Exception:
            return False

    async def aclose(self) -> None:
        await self._client.aclose()
