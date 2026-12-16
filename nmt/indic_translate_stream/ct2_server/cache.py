# SPDX-License-Identifier: Apache-2.0
"""Chunk translation cache: LRU of finished chunks plus sharing of chunks in flight.

A growing partial repeats its finished sentences on every update, and the final
repeats them once more. Previews and finals decode with the same settings, so a
chunk translated for a preview is reused by the next preview and by the final.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from typing import Awaitable, Callable, Hashable, Optional, Tuple


class ChunkCache:
    def __init__(self, size: int) -> None:
        self.size = max(0, size)
        self._done: "OrderedDict[Hashable, object]" = OrderedDict()
        self._inflight: dict[Hashable, asyncio.Future] = {}

    def __len__(self) -> int:
        return len(self._done)

    def get(self, key: Hashable) -> Optional[object]:
        value = self._done.get(key)
        if value is not None:
            self._done.move_to_end(key)
        return value

    def put(self, key: Hashable, value: object) -> None:
        if self.size == 0:
            return
        self._done[key] = value
        self._done.move_to_end(key)
        while len(self._done) > self.size:
            self._done.popitem(last=False)

    async def run(self, key: Hashable, compute: Callable[[], Awaitable[Tuple[object, object]]]):
        """-> (result, source): source is "hit", "shared" or what ``compute`` returned.

        ``compute`` returns (value, extra); value is cached. If the request a chunk
        is shared with fails or is abandoned, the waiter computes it itself.
        """
        if self.size == 0:
            return await compute()
        value = self.get(key)
        if value is not None:
            return value, "hit"
        pending = self._inflight.get(key)
        if pending is not None:
            try:
                return await asyncio.shield(pending), "shared"
            except Exception:
                pass  # leader failed or went away: do it ourselves
        future = asyncio.get_running_loop().create_future()
        future.add_done_callback(lambda f: f.cancelled() or f.exception())  # no "never retrieved" noise
        self._inflight[key] = future
        try:
            value, extra = await compute()
        except BaseException as error:
            if not future.done():
                future.set_exception(error if isinstance(error, Exception) else RuntimeError("cancelled"))
            raise
        finally:
            if self._inflight.get(key) is future:
                del self._inflight[key]
        self.put(key, value)
        if not future.done():
            future.set_result(value)
        return value, extra
