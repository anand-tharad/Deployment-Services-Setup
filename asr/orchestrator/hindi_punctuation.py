# SPDX-License-Identifier: Apache-2.0
"""In-process Hindi-Punk FP16 punctuation for selected ASR finals.

The ASR orchestrator imports this module. Run standalone checks from the
repository root:

    python3 tests/test_punctuation.py --unit
    python3 tests/test_punctuation.py --model /path/to/model_ort_fp16.onnx

The GPU check needs ONNX Runtime GPU, CUDA/cuDNN, and the matching
tokenizer.json. To enable the adapter in the stack, set
asr.punctuation.enabled in config.yaml and run python3 deploy.py.
"""

import asyncio
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


log = logging.getLogger("orchestrator.punctuation")
PUNCTUATION = ("", "!", ",", "?", "।")
BOUNDARY_MARKS = ",.;:!?।॥"
SPOKEN_RANGE = re.compile(r"(?<!\w)[0-9]+(?:\.[0-9]+)?\s+to\s+[0-9]+(?:\.[0-9]+)?(?!\w)")


def restore_punctuation(text, offsets, special_tokens_mask, labels):
    # Use source offsets instead of rebuilding the transcript from WordPieces.
    # This preserves existing punctuation, ITN decimals, and text beyond truncation.
    predictions = {
        end: label
        for (start, end), special, label in zip(offsets, special_tokens_mask, labels)
        if not special and start < end
    }
    protected_ranges = [match.span() for match in SPOKEN_RANGE.finditer(text)]
    chunks = []
    previous_end = 0
    for word in re.finditer(r"\S+", text):
        end = word.end()
        label = predictions.get(end, 0)
        if word.group()[-1] in BOUNDARY_MARKS or any(start < end < stop for start, stop in protected_ranges):
            continue
        if label:
            chunks.extend((text[previous_end:end], PUNCTUATION[label]))
            previous_end = end
    chunks.append(text[previous_end:])
    return "".join(chunks)


class HindiPunctuation:
    def __init__(self, model_path, tokenizer_path):
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self._np = np
        self._tokenizer = Tokenizer.from_file(str(tokenizer_path))
        self._tokenizer.no_padding()
        self._tokenizer.enable_truncation(max_length=512)
        # Match the production loader's CUDA and token input configuration.
        ort.preload_dlls(cuda=True, cudnn=True, directory="")
        options = ort.SessionOptions()
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self._session = ort.InferenceSession(
            str(model_path), sess_options=options, providers=["CUDAExecutionProvider", "CPUExecutionProvider"]
        )
        if self._session.get_providers()[0] != "CUDAExecutionProvider":
            raise RuntimeError("Hindi-Punk requires the ONNX Runtime CUDA execution provider")
        self._session.disable_fallback()
        if {item.name for item in self._session.get_inputs()} != {
            "input_ids", "attention_mask", "token_type_ids"
        }:
            raise ValueError("Unexpected Hindi-Punk ONNX input signature")
        self._output = self._session.get_outputs()[0].name
        self._punctuate("आप कैसे हैं")
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hindi-punctuation")

    @classmethod
    def from_environment(cls):
        model_path = os.environ.get("NEMOTRON_PUNCT_MODEL_PATH")
        if not model_path:
            return None
        tokenizer_path = os.environ.get("NEMOTRON_PUNCT_TOKENIZER_PATH") or Path(model_path).with_name(
            "tokenizer.json"
        )
        return cls(model_path, tokenizer_path)

    def _punctuate(self, text):
        encoding = self._tokenizer.encode(text, add_special_tokens=True)
        inputs = {
            "input_ids": self._np.asarray([encoding.ids], dtype=self._np.int64),
            "attention_mask": self._np.asarray([encoding.attention_mask], dtype=self._np.int64),
            "token_type_ids": self._np.asarray([encoding.type_ids], dtype=self._np.int64),
        }
        logits = self._session.run([self._output], inputs)[0]
        if logits.shape != (1, len(encoding.ids), len(PUNCTUATION)):
            raise RuntimeError(f"Unexpected Hindi-Punk logits shape: {logits.shape}")
        return restore_punctuation(text, encoding.offsets, encoding.special_tokens_mask, logits.argmax(axis=-1)[0])

    async def apply(self, text, language):
        if not text or language.lower().replace("_", "-").split("-", 1)[0] != "hi":
            return text
        try:
            return await asyncio.get_running_loop().run_in_executor(self._worker, self._punctuate, text)
        except Exception:
            log.exception("Hindi punctuation failed; returning the existing final transcript")
            return text

    def close(self):
        self._worker.shutdown(wait=True)
