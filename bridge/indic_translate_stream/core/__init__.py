# SPDX-License-Identifier: Apache-2.0
"""Session state, LA-2 agreement, scheduling, and the per-utterance engine.

Pure stdlib and pure asyncio: no HTTP, no WebSocket, no model. That is what
makes the functional matrix runnable without a GPU.
"""
