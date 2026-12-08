"""Test the deployed Hindi-Punk adapter without starting ASR.

Run from the repository root.

    python3 tests/test_punctuation.py --unit
    python3 tests/test_punctuation.py --model /path/to/model_ort_fp16.onnx
    python3 tests/test_punctuation.py --model /path/to/model_ort_fp16.onnx --tokenizer /path/to/tokenizer.json --runs 20
    python3 tests/test_punctuation.py --config config.yaml

--unit only needs the standard library. For inference, use the
CUDA-enabled ONNX Runtime environment with the converted model and
matching tokenizer. If omitted, --tokenizer is tokenizer.json next to
the model. --text and --expected can assert a specific prediction.
"""

import argparse
import re
import statistics
import sys
import time
import unittest
from pathlib import Path

from smoke_support import ROOT, deployment_config, run


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--model", type=Path, help="converted Hindi-Punk FP16 ONNX model")
    parser.add_argument("--tokenizer", type=Path, help="defaults to tokenizer.json next to the model")
    parser.add_argument("--unit", action="store_true", help="run the CPU-only reconstruction cases")
    parser.add_argument("--text", default="वेट 78 है और 1.5 साल पहले 4 to 5 दिन दर्द था")
    parser.add_argument("--expected", help="assert the exact punctuated text")
    parser.add_argument("--runs", type=int, default=10)
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT / "asr/orchestrator"))
    if args.unit:
        suite = unittest.defaultTestLoader.loadTestsFromName("test_hindi_punctuation.RestorePunctuationTest")
        if not unittest.TextTestRunner().run(suite).wasSuccessful():
            raise RuntimeError("Punctuation reconstruction tests failed")
        return

    if args.runs < 1:
        parser.error("--runs must be positive")
    model = args.model
    tokenizer = args.tokenizer
    if model is None and args.config:
        config = deployment_config(args.config)["asr"]
        model_dir = args.config.resolve().parent / config["model_dir"]
        model = model_dir / config["punctuation"]["model"]
        if not tokenizer and config["punctuation"]["tokenizer"]:
            tokenizer = model_dir / config["punctuation"]["tokenizer"]
    if model is None:
        parser.error("supply --model or --config for the CUDA test")

    from hindi_punctuation import HindiPunctuation

    engine = HindiPunctuation(model, tokenizer or model.with_name("tokenizer.json"))
    timings = []
    try:
        for _ in range(args.runs):
            started = time.perf_counter()
            # Use the strict inference path so CUDA errors cannot fall back to input.
            result = engine._punctuate(args.text)
            timings.append((time.perf_counter() - started) * 1000)
    finally:
        engine.close()
    if not result or (args.expected is not None and result != args.expected):
        raise RuntimeError(f"Unexpected punctuation output: {result!r}")
    numbers = r"[0-9]+(?:\.[0-9]+)?(?:\s+to\s+[0-9]+(?:\.[0-9]+)?)?"
    if re.findall(numbers, result) != re.findall(numbers, args.text):
        raise RuntimeError(f"Punctuation changed a number or range: {result!r}")
    print(result)
    print(f"CUDA inference + reconstruction, median {statistics.median(timings):.3f} ms ({len(timings)} runs)")


if __name__ == "__main__":
    run(main)
