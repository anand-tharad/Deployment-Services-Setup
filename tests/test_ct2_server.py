"""CTranslate2 model server: scheduling, batching, isolation and cancellation.

Needs neither CTranslate2 nor the model -- a fake translator and tokenizer
stand in. From the deployment root:

    python3 tests/test_ct2_server.py
"""

import asyncio
import contextlib
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "nmt"), str(ROOT / "common")]

from indic_translate_stream.ct2_server.scheduler import (  # noqa: E402
    Job, LaneSpec, QueueFull, Scheduler, parse_lanes,
)
from indic_translate_stream.ct2_server.engine import Engine, EngineSettings  # noqa: E402

EOS = "</s>"


# ------------------------------------------------------------------ fakes --

class FakeTokenizer:
    eos_token = EOS

    def __init__(self):
        words = [f"w{i}" for i in range(400)] + ["POISON", "hin_Deva", "eng_Latn", "।"]
        self.src_encoder = {EOS: 2, **{w: i + 10 for i, w in enumerate(words)}}
        self.tgt_encoder = {EOS: 2, **{w.upper(): i + 10 for i, w in enumerate(words)}}
        self._tgt_ids = {v: k for k, v in self.tgt_encoder.items()}
        self.calls = 0

    def __call__(self, texts, **_):
        self.calls += 1
        return {"input_ids": [[self.src_encoder[w] for w in texts[0].split()] + [2]]}

    @contextlib.contextmanager
    def as_target_tokenizer(self):
        yield

    def decode(self, ids, **_):
        return " ".join(self._tgt_ids[i] for i in ids)


class FakeProcessor:
    def preprocess_batch(self, texts, **_):
        return texts

    def postprocess_batch(self, texts, **_):
        return texts


class FakeTranslator:
    """Translates each source piece to its upper-case form, one piece per step.

    Items finish after len(source) steps, so in a batch the shortest finishes
    first. A source containing POISON makes the whole call raise, the way a
    bad input fails a real batch.
    """

    compute_type = "fake"

    def __init__(self, step_s=0.0):
        self.step_s = step_s
        self.calls = []

    def translate_batch(self, sources, callback=None, beam_size=1, max_decoding_length=256, **_):
        self.calls.append(([list(s) for s in sources], beam_size))
        if any("POISON" in s for s in sources):
            raise RuntimeError("poisoned batch")
        if callback is not None and beam_size > 1:
            raise ValueError("callback needs beam_size 1")
        outputs = [[p.upper() for p in s if p != EOS][:max_decoding_length] for s in sources]
        stopped = set()
        if callback is not None:
            longest = max(len(o) for o in outputs) + 1
            for step in range(longest):
                time.sleep(self.step_s)
                for i, out in enumerate(outputs):
                    if i in stopped or step > len(out):
                        continue
                    capped = len(out) == max_decoding_length
                    if step == len(out):
                        if capped:
                            continue
                        token, last = EOS, True
                    else:
                        token = out[step]
                        last = capped and step == len(out) - 1
                    if callback(SimpleNamespace(batch_id=i, step=step, token=token, is_last=last)):
                        stopped.add(i)
        else:
            time.sleep(self.step_s * (max(len(o) for o in outputs) + 1))
        return [SimpleNamespace(hypotheses=[out]) for out in outputs]


def make_engine(step_s=0.0, max_input_length=256):
    settings = EngineSettings(model_dir="m", tokenizer_dir="t", max_input_length=max_input_length,
                              max_decoding_length=256)
    return Engine(settings, translator=FakeTranslator(step_s), tokenizer=FakeTokenizer(),
                  processor_factory=FakeProcessor)


def text(n, start=0):
    return " ".join(f"w{i}" for i in range(start, start + n))


def job(n_tokens, preview=False, beam=5):
    return Job(text="", preview=preview, beam_size=beam, max_new_tokens=256,
               tokens=["x"] * n_tokens)


# ---------------------------------------------------------------- tests --

class ParseLanesTest(unittest.TestCase):
    def test_parses_and_sorts(self):
        lanes = parse_lanes("long:256:2, short:64:1")
        self.assertEqual([(l.name, l.max_tokens, l.workers) for l in lanes],
                         [("short", 64, 1), ("long", 256, 2)])

    def test_rejects_bad_specs(self):
        for spec in ("", "short:64", "short:0:1", "short:64:0", "a:1:1,a:2:1", "x:y:z"):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                parse_lanes(spec)


class SchedulerTest(unittest.IsolatedAsyncioTestCase):
    def scheduler(self, **kw):
        lanes = [LaneSpec("short", 64, 1), LaneSpec("long", 256, 1)]
        return Scheduler(lanes, **{"max_batch_size": 8, "max_wait_s": 0.0, **kw})

    async def test_routes_by_length_and_overlong_goes_to_last_lane(self):
        s = self.scheduler()
        jobs = [job(10), job(64), job(65), job(900)]
        for j in jobs:
            await s.submit(j)
        self.assertEqual([j.lane for j in jobs], ["short", "short", "long", "long"])

    async def test_short_lane_never_takes_long_work(self):
        s = self.scheduler()
        await s.submit(job(200))
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(s.next_batch("short"), timeout=0.05)
        batch = await s.next_batch("long")
        self.assertEqual(len(batch), 1)

    async def test_idle_long_lane_helps_short_lane(self):
        s = self.scheduler()
        await s.submit(job(5))
        batch = await asyncio.wait_for(s.next_batch("long"), timeout=1)
        self.assertEqual(batch[0].lane, "short")

    async def test_batches_only_matching_kind_and_respects_max(self):
        s = self.scheduler(max_batch_size=3)
        for j in [job(5), job(5, preview=True), job(5), job(5), job(5)]:
            await s.submit(j)
        batch = await s.next_batch("short")
        self.assertEqual(len(batch), 3)
        self.assertTrue(all(not j.preview for j in batch))

    async def test_finals_first_but_previews_are_not_starved(self):
        s = self.scheduler(max_batch_size=1)
        await s.submit(job(5, preview=True))
        for _ in range(5):
            await s.submit(job(5))
        order = [(await s.next_batch("short"))[0].preview for _ in range(6)]
        # Two finals pass the waiting preview, then it gets its turn.
        self.assertEqual(order, [False, False, True, False, False, False])

    async def test_waits_to_gather_a_batch(self):
        s = self.scheduler(max_wait_s=0.2)
        await s.submit(job(5))

        async def late():
            await asyncio.sleep(0.05)
            await s.submit(job(5))

        task = asyncio.create_task(late())
        batch = await s.next_batch("short")
        await task
        self.assertEqual(len(batch), 2)

    async def test_abandoned_jobs_are_skipped(self):
        s = self.scheduler()
        loop = asyncio.get_running_loop()
        gone, live = job(5), job(5)
        gone.future, live.future = loop.create_future(), loop.create_future()
        await s.submit(gone)
        await s.submit(live)
        gone.cancel()
        batch = await s.next_batch("short")
        self.assertEqual(batch, [live])

    async def test_queue_full_is_refused(self):
        s = self.scheduler(max_queue=2)
        await s.submit(job(5))
        await s.submit(job(5))
        with self.assertRaises(QueueFull):
            await s.submit(job(5))


class EngineTest(unittest.TestCase):
    def collect(self, engine, jobs):
        done = {}
        engine.run_batch(jobs, "eng_Latn", lambda j, outcome, error: done.setdefault(id(j), (outcome, error, time.monotonic())))
        return done

    def encoded(self, engine, words, beam=1, preview=False):
        tokens, processor, truncated = engine.encode(words, "hin_Deva", "eng_Latn")
        return Job(text=words, preview=preview, beam_size=beam, max_new_tokens=256,
                   tokens=tokens, processor=processor, input_truncated=truncated)

    def test_beam_batch_translates_everything(self):
        engine = make_engine()
        jobs = [self.encoded(engine, text(3), beam=5), self.encoded(engine, text(6, 10), beam=5)]
        done = self.collect(engine, jobs)
        self.assertEqual(done[id(jobs[0])][0].text, "W0 W1 W2")
        self.assertEqual(done[id(jobs[1])][0].completion_tokens, 6)
        self.assertEqual(engine.translator.calls[0][1], 5)

    def test_greedy_returns_each_item_as_soon_as_it_finishes(self):
        engine = make_engine(step_s=0.01)
        short, long_ = self.encoded(engine, text(2)), self.encoded(engine, text(30))
        started = time.monotonic()
        done = self.collect(engine, [long_, short])
        short_at = done[id(short)][2] - started
        long_at = done[id(long_)][2] - started
        self.assertEqual(done[id(short)][0].text, "W0 W1")
        self.assertLess(short_at, long_at / 3)

    def test_cancelled_greedy_item_stops_and_is_not_delivered(self):
        engine = make_engine()
        gone, live = self.encoded(engine, text(20)), self.encoded(engine, text(4))
        gone.cancelled.set()
        done = self.collect(engine, [gone, live])
        self.assertNotIn(id(gone), done)
        self.assertEqual(done[id(live)][0].text, "W0 W1 W2 W3")

    def test_one_bad_request_fails_alone(self):
        engine = make_engine()
        good1, bad, good2 = (self.encoded(engine, t, beam=5) for t in (text(3), "w1 POISON", text(2, 50)))
        done = self.collect(engine, [good1, bad, good2])
        self.assertIsNone(done[id(good1)][1])
        self.assertIsNone(done[id(good2)][1])
        self.assertIsInstance(done[id(bad)][1], RuntimeError)
        self.assertEqual(done[id(good2)][0].text, "W50 W51")

    def test_overlong_input_is_truncated_and_reported(self):
        engine = make_engine(max_input_length=8)
        j = self.encoded(engine, text(20))
        self.assertTrue(j.input_truncated)
        self.assertEqual(len(j.tokens), 8)
        self.assertEqual(j.tokens[-1], EOS)
        self.assertFalse(self.encoded(engine, text(3)).input_truncated)

    def test_each_request_gets_its_own_processor(self):
        engine = make_engine()
        a, b = self.encoded(engine, text(2)), self.encoded(engine, text(2))
        self.assertIsNot(a.processor, b.processor)


class ServerTest(unittest.IsolatedAsyncioTestCase):
    """The asyncio server path end to end, minus HTTP."""

    async def asyncSetUp(self):
        from indic_translate_stream.ct2_server import app as server_module

        self.module = server_module
        self.settings = {
            "engine": EngineSettings(model_dir="m", tokenizer_dir="t"),
            "lanes": [LaneSpec("short", 8, 1), LaneSpec("long", 256, 1)],
            "max_batch_size": 8, "max_wait_s": 0.005, "max_queue": 64,
            "final_beam_size": 5, "preview_beam_size": 5, "request_timeout_s": 5,
            "chunk_max_words": 100, "chunk_min_words": 3, "chunk_long_chars": 150,
        }
        self.server = server_module.Server(self.settings, make_engine(step_s=0.002))
        await self.server.start()

    async def asyncTearDown(self):
        await self.server.stop()

    def request(self, words, preview=False):
        return self.module.TranslateRequest(text=words, src_lang="hin_Deva", preview=preview,
                                            max_new_tokens=256)

    async def test_concurrent_requests_all_succeed_with_correct_text(self):
        requests = [self.request(text(n, n * 10), preview=n % 2 == 0) for n in range(1, 11)]
        results = await asyncio.gather(*(self.server.translate(r, None) for r in requests))
        for n, result in zip(range(1, 11), results):
            self.assertEqual(result["text"], " ".join(f"W{i}" for i in range(n * 10, n * 10 + n)))
            # n words + the end token; the short lane takes up to 8.
            self.assertEqual(result["lane"], "short" if n + 1 <= 8 else "long")
        self.assertEqual(self.server.stats["completed"], 10)

    async def test_a_failing_request_does_not_affect_others_or_later_ones(self):
        from fastapi import HTTPException

        results = await asyncio.gather(
            self.server.translate(self.request(text(3)), None),
            self.server.translate(self.request("w1 POISON"), None),
            self.server.translate(self.request(text(2, 7)), None),
            return_exceptions=True,
        )
        self.assertEqual(results[0]["text"], "W0 W1 W2")
        self.assertIsInstance(results[1], HTTPException)
        self.assertEqual(results[1].status_code, 500)
        self.assertEqual(results[2]["text"], "W7 W8")
        later = await self.server.translate(self.request(text(2, 30)), None)
        self.assertEqual(later["text"], "W30 W31")

    async def test_timeout_returns_504_and_server_keeps_working(self):
        from fastapi import HTTPException

        self.server.settings = {**self.settings, "request_timeout_s": 0.001}
        with self.assertRaises(HTTPException) as caught:
            await self.server.translate(self.request(text(40)), None)
        self.assertEqual(caught.exception.status_code, 504)
        self.server.settings = self.settings
        result = await self.server.translate(self.request(text(2)), None)
        self.assertEqual(result["text"], "W0 W1")

    async def test_empty_input_returns_empty_without_decoding(self):
        calls = len(self.server.engine.translator.calls)
        for blank in ("", "   "):
            result = await self.server.translate(self.request(blank), None)
            self.assertEqual(result["text"], "")
        self.assertEqual(len(self.server.engine.translator.calls), calls)

    async def test_unknown_token_is_a_400_not_a_crash(self):
        from fastapi import HTTPException

        with self.assertRaises(HTTPException) as caught:
            await self.server.translate(self.request("notaword"), None)
        self.assertEqual(caught.exception.status_code, 400)


class CacheTest(ServerTest):
    """Chunked previews and the chunk cache."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.server.settings = {**self.settings, "chunk_previews": True}
        self.server.cache = self.module.ChunkCache(64)

    def calls(self):
        return len(self.server.engine.translator.calls)

    async def test_repeat_is_served_from_cache_for_preview_and_final(self):
        first = await self.server.translate(self.request(text(5), preview=True), None)
        before = self.calls()
        again = await self.server.translate(self.request(text(5), preview=True), None)
        final = await self.server.translate(self.request(text(5)), None)
        self.assertEqual(self.calls(), before)
        self.assertEqual(again["text"], first["text"])
        self.assertEqual(final["text"], first["text"])
        self.assertEqual(final["lane"], "cache_hit")
        self.assertEqual(self.server.stats["cache_hit"], 2)

    async def test_growing_preview_only_translates_the_new_sentence(self):
        done = text(5) + " ।"
        await self.server.translate(self.request(done + " " + text(4, 50), preview=True), None)
        before = self.calls()
        result = await self.server.translate(self.request(done + " " + text(6, 50), preview=True), None)
        self.assertEqual(result["chunks"], 2)
        self.assertEqual(self.server.stats["cache_hit"], 1)
        self.assertEqual(self.calls() - before, 1)
        self.assertIn("W55", result["text"])

    async def test_concurrent_identical_chunks_decode_once(self):
        results = await asyncio.gather(*(self.server.translate(self.request(text(6, 100), preview=True), None)
                                         for _ in range(5)))
        self.assertEqual({r["text"] for r in results}, {" ".join(f"W{i}" for i in range(100, 106))})
        self.assertEqual(self.server.stats["cache_miss"], 1)
        self.assertEqual(self.server.stats["cache_shared"], 4)

    async def test_failed_chunk_is_not_cached(self):
        from fastapi import HTTPException

        for _ in range(2):
            with self.assertRaises(HTTPException):
                await self.server.translate(self.request("w1 POISON"), None)
        self.assertEqual(self.server.stats["cache_hit"], 0)


if __name__ == "__main__":
    unittest.main()
