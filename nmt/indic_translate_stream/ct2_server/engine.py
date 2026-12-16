# SPDX-License-Identifier: Apache-2.0
"""Everything that runs on a worker thread: tokenization and CTranslate2.

Preprocessing and token handling follow the CTranslate2 service this model
was converted and parity-checked with (anand_exp/translation_service.py on
192.168.10.35): IndicProcessor, the checkpoint's own tokenizer, source ids
mapped to pieces through ``src_encoder``, target pieces mapped back through
``tgt_encoder`` and decoded with the target tokenizer.

Two differences from that service, both deliberate:

* One IndicProcessor per *request*, not per batch. preprocess_batch pushes a
  placeholder map onto a queue inside the processor and postprocess_batch pops
  one and then clears the queue, so a processor must never be shared between
  requests that can finish separately (a shared instance is what deadlocked
  the ONNX server on 2026-12-10). Per request, any item can be postprocessed
  the moment it finishes. Construction costs ~0.1 ms.
* Greedy batches return each request as soon as *its* sentence ends, via
  CTranslate2's per-step callback (greedy only: CTranslate2 refuses a callback
  with beam_size > 1). The same callback stops decoding a request whose
  caller has gone away. Beam batches return together when the batch ends.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

log = logging.getLogger("translate.ct2.engine")


@dataclass(frozen=True)
class EngineSettings:
    model_dir: str
    tokenizer_dir: str
    device: str = "cpu"
    device_index: int = 0
    compute_type: str = "default"
    intra_threads: int = 4
    #: Parallel CTranslate2 replicas. They share one copy of the weights.
    inter_threads: int = 2
    max_input_length: int = 256
    max_decoding_length: int = 256
    repetition_penalty: float = 1.15
    no_repeat_ngram_size: int = 3
    length_penalty: float = 1.0


@dataclass
class Outcome:
    text: str
    prompt_tokens: int
    completion_tokens: int
    truncated: bool
    input_truncated: bool
    finished_at: float


class Engine:
    def __init__(self, settings: EngineSettings, *, translator=None, tokenizer=None,
                 processor_factory: Optional[Callable] = None) -> None:
        """``translator``/``tokenizer``/``processor_factory`` are injectable for tests."""
        self.settings = settings
        self._lock = threading.Lock()  # the IndicTrans tokenizer switches modes; not thread-safe
        if tokenizer is None:
            from transformers import AutoTokenizer

            tokenizer = AutoTokenizer.from_pretrained(
                settings.tokenizer_dir, trust_remote_code=True, local_files_only=True
            )
        self.tokenizer = tokenizer
        self.source_id_to_token = {int(i): t for t, i in tokenizer.src_encoder.items()}
        self.target_token_to_id = {t: int(i) for t, i in tokenizer.tgt_encoder.items()}
        self.eos_token = tokenizer.eos_token
        if processor_factory is None:
            from IndicTransToolkit.processor import IndicProcessor

            def processor_factory():
                return IndicProcessor(inference=True)
        self.new_processor = processor_factory
        self.new_processor()  # fail at startup, not on the first request
        self.load_seconds = 0.0
        if translator is None:
            import ctranslate2

            supported = ctranslate2.get_supported_compute_types(settings.device, settings.device_index)
            if settings.compute_type != "default" and settings.compute_type not in supported:
                raise RuntimeError(
                    f"compute_type {settings.compute_type!r} is not supported on "
                    f"{settings.device}; supported: {sorted(supported)}"
                )
            started = time.perf_counter()
            translator = ctranslate2.Translator(
                settings.model_dir,
                device=settings.device,
                device_index=settings.device_index,
                compute_type=settings.compute_type,
                intra_threads=settings.intra_threads,
                inter_threads=settings.inter_threads,
            )
            self.load_seconds = time.perf_counter() - started
        self.translator = translator

    @property
    def compute_type(self) -> str:
        return getattr(self.translator, "compute_type", self.settings.compute_type)

    # ------------------------------------------------------------- text ----

    def encode(self, text: str, src_lang: str, tgt_lang: str):
        """-> (source pieces, the request's processor, input_truncated)."""
        processor = self.new_processor()
        processed = processor.preprocess_batch([text], src_lang=src_lang, tgt_lang=tgt_lang)
        limit = self.settings.max_input_length
        with self._lock:
            encoded = self.tokenizer(
                processed, padding=False, truncation=False, add_special_tokens=True,
                return_attention_mask=False,
            )
        ids = list(encoded["input_ids"][0])
        truncated = len(ids) > limit
        if truncated:
            # Keep the language tags at the front and the end-of-sentence at
            # the back, cut the middle-to-end of the sentence, and say so.
            ids = ids[: limit - 1] + ids[-1:]
        tokens = [self.source_id_to_token[int(i)] for i in ids]
        return tokens, processor, truncated

    def decode(self, pieces: list, processor, tgt_lang: str) -> str:
        ids = [self.target_token_to_id[p] for p in pieces if p in self.target_token_to_id]
        with self._lock:
            if hasattr(self.tokenizer, "as_target_tokenizer"):
                with self.tokenizer.as_target_tokenizer():
                    text = self.tokenizer.decode(ids, skip_special_tokens=True,
                                                 clean_up_tokenization_spaces=True)
            else:
                text = self.tokenizer.decode(ids, skip_special_tokens=True,
                                             clean_up_tokenization_spaces=True)
        return processor.postprocess_batch([text], lang=tgt_lang)[0]

    # ------------------------------------------------------------ batch ----

    def run_batch(self, jobs: list, tgt_lang: str, on_done: Callable) -> None:
        """Translate ``jobs`` (all one batch_key). Calls ``on_done(job, outcome, error)``
        exactly once per job, from this thread, possibly before this returns.

        A failure of the whole call is retried one job at a time, so one bad
        request fails alone instead of taking its batch-mates with it.
        """
        try:
            self._run(jobs, tgt_lang, on_done)
        except Exception as error:
            if len(jobs) == 1:
                on_done(jobs[0], None, error)
                return
            log.warning("batch of %d failed (%s: %s); retrying one at a time",
                        len(jobs), type(error).__name__, error)
            for job in jobs:
                if not getattr(job, "_done", False):
                    self.run_batch([job], tgt_lang, on_done)

    def _finish(self, job, pieces, truncated, tgt_lang, on_done) -> None:
        if getattr(job, "_done", False):
            return
        job._done = True
        try:
            text = self.decode(pieces, job.processor, tgt_lang)
        except Exception as error:  # this job only
            on_done(job, None, error)
            return
        on_done(job, Outcome(text, len(job.tokens), len(pieces), truncated,
                             job.input_truncated, time.monotonic()), None)

    def _run(self, jobs: list, tgt_lang: str, on_done: Callable) -> None:
        s = self.settings
        beam = jobs[0].beam_size
        max_len = max(1, min(s.max_decoding_length, max(job.max_new_tokens for job in jobs)))
        kwargs = dict(
            beam_size=beam,
            max_batch_size=len(jobs),
            batch_type="examples",
            max_input_length=0,  # already truncated (and reported) in encode()
            max_decoding_length=max_len,
            length_penalty=s.length_penalty,
            repetition_penalty=s.repetition_penalty,
            no_repeat_ngram_size=s.no_repeat_ngram_size,
            end_token=[self.eos_token],
            return_end_token=False,
            return_scores=False,
        )
        for job in jobs:
            job._done = False
        sources = [job.tokens for job in jobs]

        if beam == 1:
            pieces = [[] for _ in jobs]

            def step(result) -> bool:
                job = jobs[result.batch_id]
                if job._done:
                    return True
                if job.cancelled.is_set():
                    job._done = True  # caller is gone; nothing to deliver
                    return True
                is_eos = result.token == self.eos_token
                if not is_eos:
                    pieces[result.batch_id].append(result.token)
                if result.is_last:
                    hit_cap = not is_eos and len(pieces[result.batch_id]) >= max_len
                    self._finish(job, pieces[result.batch_id], hit_cap, tgt_lang, on_done)
                return False

            results = self.translator.translate_batch(sources, callback=step, **kwargs)
        else:
            results = self.translator.translate_batch(sources, **kwargs)

        # Anything the callback did not deliver (beam search, or a step the
        # callback never saw) is delivered from the final results.
        for job, result in zip(jobs, results):
            if job._done:
                continue
            hypothesis = list(result.hypotheses[0]) if result.hypotheses else []
            if hypothesis and hypothesis[-1] == self.eos_token:
                hypothesis = hypothesis[:-1]
            self._finish(job, hypothesis, len(hypothesis) >= max_len, tgt_lang, on_done)
