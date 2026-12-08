"""Run Hindi ITN without starting ASR or a service container.

Run from the deployment checkout root in the Pynini environment.

    python3 tests/test_itn.py --source /path/to/NeMo-text-processing-fork
    python3 tests/test_itn.py --source /path/to/fork --full --far-dir /path/to/grammars/hi
    python3 tests/test_itn.py --config config.yaml

--config uses asr.itn.source_dir when set. --full runs the fork's DGX
cases. --far-dir verifies exported archive keys. The timing reported by
this script is for Python ITN; native timings come from the ASR logs.
"""

import argparse
import runpy
import sys
import time
from pathlib import Path

from smoke_support import deployment_config, run


CASES = (
    ("सेवेंटी एट", "78"),
    ("निन्यानवे पॉइंट ज़ीरो फाइव", "99.05"),
    ("डेढ़ साल पहले", "1.5 साल पहले"),
    ("बीस साल पहले", "20 साल पहले"),
    ("फोर टू फाइव इयर्स", "4 to 5 इयर्स"),
    ("दवा का सेवन", "दवा का सेवन"),
    ("एक डॉक्टर ने बताया", "एक डॉक्टर ने बताया"),
    ("सेक्टर आठ प्लॉट नंबर बीस", "सेक्टर 8 प्लॉट नंबर 20"),
)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--source", type=Path, help="checkout of the Hindi ITN fork")
    parser.add_argument("--full", action="store_true", help="use the fork's full DGX regression suite")
    parser.add_argument("--far-dir", type=Path, help="also check the exported hi/ FAR archive keys")
    args = parser.parse_args()

    config = deployment_config(args.config).get("asr", {}).get("itn", {})
    source = args.source
    if source is None and config.get("source_dir"):
        source = args.config.resolve().parent / config["source_dir"]
    if args.full and source is None:
        parser.error("--full requires the fork checkout via --source or --config")
    if source:
        if not (source / "nemo_text_processing").is_dir():
            raise ValueError(f"Invalid NeMo-text-processing checkout: {source}")
        sys.path.insert(0, str(source.resolve()))

    import pynini
    from nemo_text_processing.inverse_text_normalization.inverse_normalize import InverseNormalizer

    if args.far_dir:
        for archive, keys in (
            ("tokenize_and_classify", ("TOKENIZE_AND_CLASSIFY",)),
            ("verbalize", ("ALL", "REDUP")),
            ("post_process", ("POSTPROCESSOR",)),
        ):
            with pynini.Far(str(args.far_dir / f"{archive}.far")) as far:
                for key in keys:
                    if far[key].num_states() == 0:
                        raise RuntimeError(f"Empty grammar in {archive}.far: {key}")
        print("Hindi Sparrowhawk FAR archives are readable")

    cases = runpy.run_path(str(source / "test_hi_itn_dgx.py"))["CASES"] if args.full else CASES
    itn = InverseNormalizer(lang="hi", cache_dir=None)
    failures = []
    timings = []
    for text, expected in cases:
        started = time.perf_counter()
        actual = itn.inverse_normalize(text, verbose=False)
        timings.append((time.perf_counter() - started) * 1000)
        if actual != expected:
            failures.append(f"{text!r}: expected {expected!r}, got {actual!r}")
    if failures:
        raise RuntimeError("\n".join(failures))
    print(f"{len(cases)} Hindi ITN cases passed; mean Python ITN {sum(timings) / len(timings):.3f} ms")


if __name__ == "__main__":
    run(main)
