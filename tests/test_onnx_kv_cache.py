"""Exercise both ONNX decoding modes with deterministic mock sessions.

From the deployment root, with NumPy and the NMT service dependencies:

    python3 tests/test_onnx_kv_cache.py

The test requires neither ONNX model files nor a GPU.
"""

import sys
import unittest
from pathlib import Path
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
            "processor": ToyProcessor(),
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
        for field in ("decoder_past", "cached_outputs", "cache_mapping"):
            self.assertIsNone(state[field])


if __name__ == "__main__":
    unittest.main()
