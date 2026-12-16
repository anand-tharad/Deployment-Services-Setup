# SPDX-License-Identifier: Apache-2.0
"""Length-routed dynamic batching for the CTranslate2 model server.

CTranslate2 cannot add a sequence to a batch that is already decoding, so
true continuous batching is not available. What this does instead:

* Lanes by source length. Every request is routed by its source token count
  to the first lane whose ``max_tokens`` covers it. Each lane has its own
  queue and its own workers, so a short preview never waits behind a long
  final that happened to arrive first. A lane with nothing to do may take
  work from *shorter* lanes (short requests are cheap), never from longer
  ones (that would reintroduce the blocking the lanes exist to prevent).
* Dynamic batching inside a lane. A worker takes the oldest eligible request
  and gathers more of the same kind for up to ``max_wait_s``, never past
  ``max_batch_size``. Only requests that decode identically can share a
  ``translate_batch`` call, so finals and previews never mix.
* Finals first, previews not starved. A waiting final is taken before a
  waiting preview, but after ``max_finals_while_preview_waits`` finals in a
  row the oldest preview gets a turn.
* Abandoned requests cost nothing while queued. A job whose caller has gone
  (cancelled future) is dropped when a worker reaches it.

Pure asyncio with no CTranslate2 import, so it is testable without a model.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Optional


class QueueFull(Exception):
    """Admission refused: too many requests already waiting."""


@dataclass
class Job:
    text: str
    preview: bool
    beam_size: int
    max_new_tokens: int
    #: Source pieces after preprocessing + tokenization (what CTranslate2 eats).
    tokens: list = field(default_factory=list)
    #: The per-request IndicProcessor holding this request's placeholder map.
    processor: Any = None
    input_truncated: bool = False
    future: Optional[asyncio.Future] = None
    loop: Optional[asyncio.AbstractEventLoop] = None
    #: Set from any thread when the caller goes away; read by the decode loop.
    cancelled: threading.Event = field(default_factory=threading.Event)
    enqueued_at: float = field(default_factory=time.monotonic)
    lane: str = ""

    @property
    def batch_key(self) -> tuple:
        return (self.preview, self.beam_size)

    @property
    def abandoned(self) -> bool:
        return self.cancelled.is_set() or (self.future is not None and self.future.done())

    def cancel(self) -> None:
        self.cancelled.set()
        if self.future is not None and not self.future.done():
            self.future.cancel()

    def resolve(self, value=None, error: Optional[BaseException] = None) -> None:
        """Deliver the outcome. Safe from any thread, and only the first call counts."""

        def deliver():
            if self.future is None or self.future.done():
                return
            if error is not None:
                self.future.set_exception(error)
            else:
                self.future.set_result(value)

        if self.loop is None:
            deliver()
        else:
            self.loop.call_soon_threadsafe(deliver)


@dataclass
class LaneSpec:
    name: str
    #: Largest source token count routed here. The last lane takes everything.
    max_tokens: int
    workers: int


def parse_lanes(spec: str) -> list[LaneSpec]:
    """``"short:64:1,long:256:1"`` -> lanes ordered by max_tokens."""
    lanes = []
    for part in (p.strip() for p in spec.split(",") if p.strip()):
        try:
            name, max_tokens, workers = part.split(":")
            lane = LaneSpec(name.strip(), int(max_tokens), int(workers))
        except ValueError:
            raise ValueError(f"bad lane {part!r}: expected name:max_tokens:workers") from None
        if not lane.name or lane.max_tokens < 1 or lane.workers < 1:
            raise ValueError(f"bad lane {part!r}: needs a name, max_tokens >= 1 and workers >= 1")
        lanes.append(lane)
    if not lanes:
        raise ValueError("at least one lane is required")
    if len({lane.name for lane in lanes}) != len(lanes):
        raise ValueError("lane names must be unique")
    return sorted(lanes, key=lambda lane: lane.max_tokens)


class _LaneQueue:
    def __init__(self, spec: LaneSpec) -> None:
        self.spec = spec
        self.finals: deque[Job] = deque()
        self.previews: deque[Job] = deque()
        self.finals_since_preview = 0

    def prune(self) -> None:
        for queue in (self.finals, self.previews):
            while queue and queue[0].abandoned:
                queue.popleft()

    def __len__(self) -> int:
        return len(self.finals) + len(self.previews)


class Scheduler:
    MAX_FINALS_WHILE_PREVIEW_WAITS = 2

    def __init__(
        self,
        lanes: list[LaneSpec],
        *,
        max_batch_size: int = 8,
        max_wait_s: float = 0.010,
        max_queue: int = 256,
    ) -> None:
        if max_batch_size < 1 or max_wait_s < 0 or max_queue < 1:
            raise ValueError("max_batch_size >= 1, max_wait_s >= 0, max_queue >= 1")
        self.lanes = [_LaneQueue(spec) for spec in sorted(lanes, key=lambda s: s.max_tokens)]
        self.max_batch_size = max_batch_size
        self.max_wait_s = max_wait_s
        self.max_queue = max_queue
        self._changed = asyncio.Condition()

    # ----------------------------------------------------------- admission --

    def route(self, token_count: int) -> _LaneQueue:
        for lane in self.lanes:
            if token_count <= lane.spec.max_tokens:
                return lane
        return self.lanes[-1]

    def depth(self) -> int:
        return sum(len(lane) for lane in self.lanes)

    async def submit(self, job: Job) -> None:
        async with self._changed:
            for lane in self.lanes:
                lane.prune()
            if self.depth() >= self.max_queue:
                raise QueueFull(f"{self.depth()} requests already queued")
            lane = self.route(len(job.tokens))
            job.lane = lane.spec.name
            job.enqueued_at = time.monotonic()
            (lane.previews if job.preview else lane.finals).append(job)
            self._changed.notify_all()

    async def wake(self) -> None:
        async with self._changed:
            self._changed.notify_all()

    # --------------------------------------------------------- dispatching --

    def _eligible(self, home: int) -> list[_LaneQueue]:
        """The home lane first, then shorter lanes it may help, longest first."""
        return [self.lanes[home], *reversed(self.lanes[:home])]

    def _pick(self, home: int) -> Optional[tuple[_LaneQueue, deque]]:
        for lane in self._eligible(home):
            lane.prune()
            if not lane.finals and not lane.previews:
                continue
            take_preview = lane.previews and (
                not lane.finals
                or lane.finals_since_preview >= self.MAX_FINALS_WHILE_PREVIEW_WAITS
            )
            return lane, (lane.previews if take_preview else lane.finals)
        return None

    def _take(self, lane: _LaneQueue, queue: deque, batch: list[Job]) -> None:
        """Move matching, live jobs from ``queue`` into ``batch`` (oldest first)."""
        key = batch[0].batch_key if batch else None
        kept = deque()
        while queue and len(batch) < self.max_batch_size:
            job = queue.popleft()
            if job.abandoned:
                continue
            if key is None:
                key = job.batch_key
            if job.batch_key == key:
                batch.append(job)
            else:
                kept.append(job)
        queue.extendleft(reversed(kept))

    async def next_batch(self, home_lane: str) -> list[Job]:
        """Wait for work for a worker of ``home_lane``; return a batch of one kind."""
        home = next(i for i, lane in enumerate(self.lanes) if lane.spec.name == home_lane)
        async with self._changed:
            batch: list[Job] = []
            while not batch:
                picked = self._pick(home)
                if picked is None:
                    await self._changed.wait()
                    continue
                lane, queue = picked
                self._take(lane, queue, batch)
            # Gather more of the same kind until the oldest has waited max_wait_s.
            deadline = batch[0].enqueued_at + self.max_wait_s
            while len(batch) < self.max_batch_size:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait_for(self._changed.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    break
                self._take(lane, queue, batch)
            batch = [job for job in batch if not job.abandoned]
            if batch:
                if batch[0].preview:
                    lane.finals_since_preview = 0
                elif lane.previews:
                    lane.finals_since_preview += 1
                else:
                    lane.finals_since_preview = 0
            return batch

    def snapshot(self) -> dict:
        return {
            lane.spec.name: {
                "max_tokens": lane.spec.max_tokens,
                "workers": lane.spec.workers,
                "queued_finals": len(lane.finals),
                "queued_previews": len(lane.previews),
            }
            for lane in self.lanes
        }
