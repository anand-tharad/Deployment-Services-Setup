"""Exercise both ONNX decoding modes with deterministic mock sessions.

From the deployment root, with NumPy and the NMT service dependencies:

    python3 tests/test_onnx_kv_cache.py

The test requires neither ONNX model files nor a GPU.
"""

import asyncio
import queue
import sys
import threading
import unittest
from pathlib import Path
from threading import Event
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, mock_open, patch

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "nmt"), str(ROOT / "common")]
from indic_translate_stream.onnx_server import app as server


class ToyDecoder:
    """Score the same token prefixes whether supplied directly or through a cache."""

    def __init__(self, cached=False):
        self.cached = cached
        self.calls = []

    def run(self, outputs, feed):
        ids = feed["decoder_input_ids"]
        prefix = np.concatenate((feed["past"], ids), axis=1) if self.cached else ids
        np.testing.assert_array_equal(feed["decoder_attention_mask"], np.ones_like(prefix))
        self.calls.append((tuple(outputs), ids.shape[1]))
        logits = np.full((len(prefix), ids.shape[1], 8), -20.0, dtype=np.float32)
        for row, sequence in enumerate(prefix):
            preferred = {2: 3, 3: 4, 4: 2, 5: 6, 6: 2}[int(sequence[-1])]
            logits[row, -1, preferred] = 10.0
            logits[row, -1, 5] = 1.0
        return [logits, prefix] if "present" in outputs else [logits]


class ToyTokenizer:
    pad_token_id = 1
    eos_token_id = 2

    def __call__(self, *_args, **_kwargs):
        return {"input_ids": np.array([[3, 4]]), "attention_mask": np.ones((1, 2), dtype=np.int64)}

    def decode(self, tokens, **_kwargs):
        return " ".join(str(token) for token in tokens)


class ToyProcessor:
    def preprocess_batch(self, inputs, **_kwargs):
        return inputs

    def postprocess_batch(self, outputs, **_kwargs):
        return outputs


class OnnxKvCacheTest(unittest.TestCase):
    def decode(self, use_cache, beam_size, limit=8):
        decoder = ToyDecoder()
        past = ToyDecoder(cached=True)
        state = {
            **server._state,
            "encoder": SimpleNamespace(run=lambda *_: [np.zeros((1, 2, 3))]),
            "encoder_outputs": ["encoder_hidden_states"],
            "decoder": decoder,
            "decoder_past": past if use_cache else None,
            "decoder_outputs": ["logits", "present"] if use_cache else ["logits"],
            "cached_outputs": ["logits", "present"] if use_cache else None,
            "cache_mapping": [("past", 0)] if use_cache else None,
            "tokenizer": ToyTokenizer(),
            "new_processor": ToyProcessor,
        }
        with patch.object(server, "USE_KV_CACHE", use_cache), patch.object(server, "_state", state):
            response = server._translate_sync(
                server.TranslateRequest(text="sample", src_lang="hin_Deva", beam_size=beam_size,
                                        max_new_tokens=limit)
            )
        self.assertGreaterEqual(response.ttft_s, 0)
        return response.model_dump(exclude={"ttft_s"}), decoder.calls, past.calls

    def test_greedy_and_beam_preserve_the_response_and_use_the_expected_graphs(self):
        for beam_size in (1, 2):
            with self.subTest(beam_size=beam_size):
                full, calls, past_calls = self.decode(False, beam_size)
                cached, initial_calls, cached_calls = self.decode(True, beam_size)
                self.assertEqual(full, cached)
                self.assertEqual(set(full), {"text", "prompt_tokens", "completion_tokens", "truncated"})
                self.assertEqual(full["text"], "3 4")
                self.assertEqual(full["completion_tokens"], 2)
                self.assertEqual(calls[:3], [(("logits",), n) for n in (1, 2, 3)])
                self.assertTrue(all(fetches == ("logits",) for fetches, _ in calls))
                self.assertFalse(past_calls)
                self.assertEqual(initial_calls, [(("logits", "present"), 1)])
                self.assertTrue(cached_calls)
                self.assertTrue(all(width == 1 for _, width in cached_calls))

    def test_both_modes_report_truncation(self):
        for use_cache in (False, True):
            with self.subTest(use_cache=use_cache):
                result, _, _ = self.decode(use_cache, beam_size=1, limit=2)
                self.assertTrue(result["truncated"])
                self.assertEqual(result["completion_tokens"], 1)

    def test_no_cache_startup_opens_only_encoder_and_decoder(self):
        inputs = ("decoder_input_ids", "decoder_attention_mask", "encoder_hidden_states", "encoder_attention_mask")
        graph = SimpleNamespace(
            get_inputs=lambda: [SimpleNamespace(name=name) for name in inputs],
            get_outputs=lambda: [SimpleNamespace(name="logits"), SimpleNamespace(name="present")],
        )
        tokenizer_module = ModuleType("transformers")
        tokenizer_module.AutoTokenizer = SimpleNamespace(from_pretrained=lambda *_args, **_kwargs: ToyTokenizer())
        processor_module = ModuleType("IndicTransToolkit.processor")
        processor_module.IndicProcessor = lambda **_: ToyProcessor()
        state = {"decoder_past": object(), "cached_outputs": ["logits", "present"], "cache_mapping": [("past", 0)]}

        def open_graph(path, _device):
            if Path(path).name not in {"encoder_model.onnx", "decoder_model.onnx"}:
                raise FileNotFoundError(path)
            return graph

        sessions = Mock(side_effect=open_graph)
        with (
            patch.object(server, "USE_KV_CACHE", False),
            patch.object(server, "MODEL_DIR", "graphs"),
            patch.object(server, "TOKENIZER_DIR", "tokenizer"),
            patch.object(server, "_state", state),
            patch.object(server, "_check_transformers_version"),
            patch.object(server, "_create_session", sessions),
            patch("builtins.open", mock_open(read_data='{"decoder_start_token_id": 2}')),
            patch.dict(sys.modules, {"transformers": tokenizer_module, "IndicTransToolkit.processor": processor_module}),
        ):
            server._load()
        self.assertEqual([Path(call.args[0]).name for call in sessions.call_args_list],
                         ["encoder_model.onnx", "decoder_model.onnx"])
        self.assertEqual(state["decoder_outputs"], ["logits"])
        self.assertIsNot(state["new_processor"](), state["new_processor"]())
        for field in ("decoder_past", "cached_outputs", "cache_mapping"):
            self.assertIsNone(state[field])

    def test_overlapping_requests_do_not_share_a_processor(self):
        """Regression: a shared IndicProcessor deadlocked overlapping requests.

        QueueProcessor copies IndicTransToolkit 1.1.1's queue handling: preprocess
        puts a placeholder map, postprocess takes one and clears the queue. The
        barrier makes both requests preprocess before either postprocesses --
        the interleaving that hung the second request on spark-d341.
        """
        barrier = threading.Barrier(2, timeout=5)

        class QueueProcessor:
            def __init__(self):
                self.maps = queue.Queue()

            def preprocess_batch(self, inputs, **_kwargs):
                self.maps.put({"input": inputs[0]})
                barrier.wait()
                return inputs

            def postprocess_batch(self, outputs, **_kwargs):
                self.maps.get(timeout=5)
                self.maps.queue.clear()
                return outputs

        state = {
            **server._state,
            "encoder": SimpleNamespace(run=lambda *_: [np.zeros((1, 2, 3))]),
            "encoder_outputs": ["encoder_hidden_states"],
            "decoder": ToyDecoder(),
            "decoder_past": None,
            "decoder_outputs": ["logits"],
            "tokenizer": ToyTokenizer(),
            "new_processor": QueueProcessor,
        }
        results, errors = [], []

        def request(text):
            try:
                results.append(server._translate_sync(
                    server.TranslateRequest(text=text, src_lang="hin_Deva", beam_size=1, max_new_tokens=8)))
            except Exception as error:  # surfaced below
                errors.append(error)

        with patch.object(server, "USE_KV_CACHE", False), patch.object(server, "_state", state):
            threads = [threading.Thread(target=request, args=(text,)) for text in ("a", "b")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
        self.assertFalse(errors, errors)
        self.assertEqual(len(results), 2)


class DecodeQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_slots_admit_two_decodes_and_queue_the_third(self):
        queue = server.DecodeQueue(slots=2)
        started = asyncio.Event()

        async def third():
            async with queue.slot(False, Event()):
                started.set()

        async with queue.slot(True, Event()):
            async with queue.slot(True, Event()):
                task = asyncio.create_task(third())
                await asyncio.sleep(0)
                self.assertEqual(queue.running, 2)
                self.assertFalse(started.is_set())
            await asyncio.wait_for(task, timeout=1)
            self.assertTrue(started.is_set())

    async def test_finals_go_first_and_previews_keep_their_turn(self):
        queue = server.DecodeQueue()
        order = []

        async def decode(name, preview, cancelled):
            try:
                async with queue.slot(preview, cancelled):
                    order.append(name)
            except server.DecodeCancelled:
                order.append("cancelled")

        async with queue.slot(True, Event()):
            cancelled = Event()
            jobs = [
                asyncio.create_task(decode("preview A", True, Event())),
                asyncio.create_task(decode("expired preview", True, cancelled)),
                asyncio.create_task(decode("preview B", True, Event())),
                asyncio.create_task(decode("final", False, Event())),
                asyncio.create_task(decode("final 2", False, Event())),
                asyncio.create_task(decode("final 3", False, Event())),
            ]
            await asyncio.sleep(0)
            cancelled.set()
        await asyncio.wait_for(asyncio.gather(*jobs), timeout=1)
        self.assertEqual([name for name in order if name != "cancelled"],
                         ["final", "final 2", "preview A", "final 3", "preview B"])
        self.assertIn("cancelled", order)

    def test_cancelled_decode_does_not_start(self):
        cancelled = Event()
        cancelled.set()
        with self.assertRaises(server.DecodeCancelled):
            server._translate_sync(None, cancelled)


if __name__ == "__main__":
    unittest.main()
