# SPDX-License-Identifier: Apache-2.0
"""Model backends. Pick one with ``build``; everything above depends only on
the protocol in ``base``."""

from __future__ import annotations

from ..config import BackendConfig
from .base import BackendError, TranslationBackend, TranslationResult
from .fake import FakeBackend

__all__ = [
    "BackendError",
    "FakeBackend",
    "TranslationBackend",
    "TranslationResult",
    "build",
]


def build(config: BackendConfig) -> TranslationBackend:
    if config.kind == "fake":
        return FakeBackend(config)
    if config.kind == "vllm":
        # Imported lazily so the core and its tests need no httpx.
        from .vllm import VllmBackend

        return VllmBackend(config)
    if config.kind == "onnx":
        from .onnx import OnnxBackend

        return OnnxBackend(config)
    if config.kind == "ct2":
        from .onnx import Ct2Backend

        return Ct2Backend(config)
    raise ValueError(f"unknown backend kind {config.kind!r}")
