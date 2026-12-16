# SPDX-License-Identifier: Apache-2.0
"""Standalone ONNX Runtime server for the fine-tuned IndicTrans2 checkpoint.

The IndicTrans2 analog of vLLM in this project's topology: a separate
process, loaded once, started and stopped independently of the translation
service. There is no off-the-shelf serving binary for a set of exported ONNX
graphs the way there is for vLLM, so this is it.

The default decode loop uses the initial decoder and then the cached decoder
(72 cache tensors = 18 layers x 4). Set TRANSLATE_ONNX_USE_KV_CACHE=0 to run the
full prefix at every decoding step and request only logits, as in
test_IndicLLM_onnx_no_cache.py. Both paths support the same decoding strategies,
repetition penalty and no-repeat-ngram:

* **Beam search** (``beam_size`` > 1, default -- see ``DEFAULT_BEAM_SIZE``)
  is the default because plain greedy had a real failure mode on long,
  clause-chained Hindi sentences: it would predict EOS early and silently
  drop the sentence's back half, well under its token budget. Still fully
  deterministic (no sampling), so it does not conflict with this project's
  ``temperature=0.0`` requirement for LA-2 agreement (``backend/vllm.py``)
  any more than greedy did.
* **Greedy** (``beam_size=1``) is the original path, kept for comparison and
  because it is cheaper when beam search's quality gain does not matter for
  a given input.

Configuration is plain environment variables, read once at import time,
mirroring how scripts/vllm-serve itself is driven -- not this project's
Config dataclass, because this process is model infrastructure, like vLLM,
not one of the translate/bridge pair scripts/stack restarts on a code change.

    TRANSLATE_ONNX_MODEL_DIR       required. Directory with encoder_model.onnx,
                                   decoder_model.onnx, decoder_with_past_model.onnx.
                                   The decoder-with-past graph is needed only with KV caching.
    TRANSLATE_ONNX_USE_KV_CACHE    "1" (default) or "0" for full-prefix decoding.
    TRANSLATE_ONNX_TOKENIZER_DIR   required. The checkpoint directory carrying
                                   the custom tokenizer (dict.SRC.json,
                                   dict.TGT.json, model.SRC, model.TGT, and the
                                   trust_remote_code tokenizer/config/modeling
                                   files).
    TRANSLATE_ONNX_DEVICE          "cuda" (default) or "cpu".

Known landmine: the checkpoint's dynamically-loaded configuration/modeling/
tokenizer files need ``transformers==4.41.2``. Newer 5.x releases removed
``transformers.onnx`` (imported by the vendored configuration_indictrans.py)
and changed tokenizer internals (PreTrainedTokenizerBase's module,
``__setattr__`` semantics for special tokens), which breaks loading --
confirmed by hitting both while bringing this backend up. _check_transformers_
version() fails loudly at import time instead of letting this fail deep
inside a dynamic module import.

From the deployment root with the ONNX requirements installed:

    PYTHONPATH="$PWD/common:$PWD/nmt" PORT=8092 \
      TRANSLATE_ONNX_MODEL_DIR=/path/to/onnx_export \
      TRANSLATE_ONNX_TOKENIZER_DIR=/path/to/tokenizer_checkpoint \
      python3 -m indic_translate_stream.onnx_server.app

    python3 tests/test_translation.py --mode onnx --base-url http://127.0.0.1:8092
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from collections import deque
from contextlib import asynccontextmanager
from threading import Event
from typing import Optional

from asr_observability import TransportObservability, observe

os.environ.setdefault("USE_TF", "0")
os.environ.setdefault("TRANSFORMERS_NO_TF", "1")
os.environ.setdefault("DISABLE_TF", "1")

try:
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.responses import JSONResponse
    from pydantic import BaseModel
    import uvicorn
except ImportError:  # pragma: no cover - deployment-only path
    sys.exit("pip install -r requirements.txt")

log = logging.getLogger("translate.onnx_server")

MODEL_DIR = os.environ.get("TRANSLATE_ONNX_MODEL_DIR", "")
TOKENIZER_DIR = os.environ.get("TRANSLATE_ONNX_TOKENIZER_DIR", "")
DEVICE = os.environ.get("TRANSLATE_ONNX_DEVICE", "cuda")
_cache_setting = os.environ.get("TRANSLATE_ONNX_USE_KV_CACHE", "1").strip().lower()
if _cache_setting not in {"1", "true", "0", "false"}:
    raise ValueError("TRANSLATE_ONNX_USE_KV_CACHE must be 1, 0, true, or false")
USE_KV_CACHE = _cache_setting in {"1", "true"}

#: Beyond this many pieces, the per-request time budget this project assumes
#: (a short ASR partial or final, not a document) no longer holds. Matches
#: the reference script.
MAX_SOURCE_LENGTH = 256
#: Checked against the model's own vocabulary quirks, not tuned per request:
#: a token that is itself just repeated, or a short cycle of them, costs
#: fluency without costing correctness, so both are suppressed unconditionally
#: rather than exposed as a per-call knob.
REPETITION_PENALTY = 1.15
NO_REPEAT_NGRAM_SIZE = 3
EXPECTED_CACHE_TENSORS = 72

app = FastAPI(title="indictrans2-onnx-server", version="0.1.0")
app.add_middleware(TransportObservability, service="translation-onnx")
_state: dict = {
    "encoder": None,
    "decoder": None,
    "decoder_past": None,
    "tokenizer": None,
    # A factory, not an instance: see _translate_sync.
    "new_processor": None,
    "cache_mapping": None,
    "decoder_outputs": None,
    "cached_outputs": None,
    "encoder_outputs": None,
    "pad_token_id": 1,
    "decoder_start_token_id": 2,
    "eos_token_id": 2,
}


def _check_transformers_version() -> None:
    import transformers

    version = transformers.__version__
    if not version.startswith("4."):
        sys.exit(
            f"transformers=={version} is active, but this checkpoint's "
            "trust_remote_code files need transformers==4.41.2 (newer 5.x "
            "releases removed transformers.onnx and changed tokenizer "
            "internals this checkpoint's dynamic modules rely on). "
            "pip install \"transformers==4.41.2\" in this backend's "
            "environment."
        )


def _create_session(model_path: str, device: str):
    import onnxruntime as ort

    if not os.path.isfile(model_path):
        raise FileNotFoundError(model_path)

    options = ort.SessionOptions()
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    options.intra_op_num_threads = 4
    options.inter_op_num_threads = 1
    options.enable_mem_pattern = True
    options.enable_cpu_mem_arena = True
    options.log_severity_level = 3

    if device == "cuda":
        providers = [
            ("CUDAExecutionProvider", {
                "device_id": 0,
                "arena_extend_strategy": "kNextPowerOfTwo",
                "cudnn_conv_algo_search": "HEURISTIC",
            }),
            "CPUExecutionProvider",
        ]
    else:
        providers = ["CPUExecutionProvider"]

    session = ort.InferenceSession(model_path, sess_options=options, providers=providers)
    if device == "cuda" and "CUDAExecutionProvider" not in session.get_providers():
        raise RuntimeError(
            f"CUDAExecutionProvider unavailable for {model_path}. "
            f"Available: {session.get_providers()}"
        )
    return session


def _load() -> None:
    if not MODEL_DIR or not TOKENIZER_DIR:
        sys.exit(
            "TRANSLATE_ONNX_MODEL_DIR and TRANSLATE_ONNX_TOKENIZER_DIR must "
            "both be set -- point them at the exported ONNX directory and "
            "the checkpoint directory respectively."
        )
    _check_transformers_version()

    import json

    from transformers import AutoTokenizer
    from IndicTransToolkit.processor import IndicProcessor

    log.info("loading tokenizer from %s", TOKENIZER_DIR)
    tokenizer = AutoTokenizer.from_pretrained(
        TOKENIZER_DIR, trust_remote_code=True, local_files_only=True
    )
    def new_processor():
        return IndicProcessor(inference=True)

    new_processor()  # fail at startup, not on the first request

    # decoder_start_token_id is a MODEL config field, not a tokenizer one, and
    # for this checkpoint it is NOT the same as tokenizer.bos_token_id (bos=0,
    # decoder_start=eos=2 -- a BART-style "start decoding from EOS" convention).
    # Starting the decoder from the wrong id is silently wrong, not a crash:
    # the first prediction comes from an input the model never saw in
    # training, so it degenerates (observed: immediate EOS, empty output).
    with open(os.path.join(TOKENIZER_DIR, "config.json"), encoding="utf-8") as f:
        model_config = json.load(f)
    decoder_start_token_id = model_config["decoder_start_token_id"]

    log.info("loading ONNX sessions from %s (device=%s)", MODEL_DIR, DEVICE)
    encoder = _create_session(os.path.join(MODEL_DIR, "encoder_model.onnx"), DEVICE)
    decoder = _create_session(os.path.join(MODEL_DIR, "decoder_model.onnx"), DEVICE)
    expected_decoder_inputs = {
        "decoder_input_ids", "decoder_attention_mask", "encoder_hidden_states", "encoder_attention_mask",
    }
    missing_inputs = expected_decoder_inputs - {item.name for item in decoder.get_inputs()}
    if missing_inputs:
        raise RuntimeError(f"decoder_model.onnx is missing inputs: {sorted(missing_inputs)}")
    decoder_outputs = [item.name for item in decoder.get_outputs()]
    encoder_outputs = [item.name for item in encoder.get_outputs()]
    if "logits" not in decoder_outputs:
        raise RuntimeError(f"decoder_model.onnx has no logits output: {decoder_outputs}")
    decoder_outputs = ["logits", *(name for name in decoder_outputs if name != "logits")]
    decoder_past = cache_mapping = cached_outputs = None
    if USE_KV_CACHE:
        decoder_past = _create_session(
            os.path.join(MODEL_DIR, "decoder_with_past_model.onnx"), DEVICE
        )
        cached_outputs = [item.name for item in decoder_past.get_outputs()]
        cached_base_inputs = {"decoder_input_ids", "decoder_attention_mask", "encoder_attention_mask"}
        cached_cache_input_names = [
            item.name for item in decoder_past.get_inputs() if item.name not in cached_base_inputs
        ]
        if len(decoder_outputs) - 1 != EXPECTED_CACHE_TENSORS:
            raise RuntimeError(f"expected {EXPECTED_CACHE_TENSORS} initial cache outputs, "
                                f"got {len(decoder_outputs) - 1}")
        if len(cached_cache_input_names) != EXPECTED_CACHE_TENSORS:
            raise RuntimeError(f"expected {EXPECTED_CACHE_TENSORS} cached decoder inputs, "
                                f"got {len(cached_cache_input_names)}")
        cache_mapping = list(zip(cached_cache_input_names, range(EXPECTED_CACHE_TENSORS)))
    else:
        # The export can still expose KV tensors. The no-cache path fetches logits only.
        decoder_outputs = ["logits"]

    _state.update(
        encoder=encoder,
        decoder=decoder,
        decoder_past=decoder_past,
        tokenizer=tokenizer,
        new_processor=new_processor,
        cache_mapping=cache_mapping,
        decoder_outputs=decoder_outputs,
        cached_outputs=cached_outputs,
        encoder_outputs=encoder_outputs,
        pad_token_id=tokenizer.pad_token_id,
        decoder_start_token_id=decoder_start_token_id,
        eos_token_id=tokenizer.eos_token_id,
    )
    log.info(
        "backend=onnx model loaded model_dir=%s device=%s kv_cache=%s default_beam_size=%d",
        MODEL_DIR, DEVICE, USE_KV_CACHE, DEFAULT_BEAM_SIZE,
    )


@app.on_event("startup")
async def startup() -> None:
    _load()


# -------------------------------------------------------------------- api --


#: AI4Bharat's own fairseq/CTranslate2 inference path uses beam_size=5 for
#: this model family -- matched here rather than guessed. beam_size=1 is
#: plain greedy (the original, still-available path below) and is purely
#: deterministic, like beam search itself -- neither conflicts with this
#: project's temperature=0 requirement for LA-2 agreement.
DEFAULT_BEAM_SIZE = 5


class TranslateRequest(BaseModel):
    text: str
    src_lang: str
    tgt_lang: str = "eng_Latn"
    max_new_tokens: int = 128
    beam_size: int = DEFAULT_BEAM_SIZE
    preview: bool = False
    #: Seconds the caller will wait, queueing included. Past it the request is
    #: dropped from the queue or stopped between decode steps, even if the
    #: disconnect never reaches this process.
    deadline_s: Optional[float] = None


class DecodeCancelled(Exception):
    """Raised when the caller no longer needs the decode."""


class Cancellation(Event):
    """A thread-safe stop flag that remembers why it was set."""

    def __init__(self) -> None:
        super().__init__()
        self.reason: Optional[str] = None

    def cancel(self, reason: str) -> None:
        if not self.is_set():
            self.reason = reason
            self.set()


class DecodeQueue:
    """Serve FIFO within each class and bound how often finals pass previews."""

    MAX_FINALS_WHILE_PREVIEW_WAITS = 2

    def __init__(self, slots: int = 1):
        if slots < 1:
            raise ValueError("TRANSLATE_ONNX_DECODE_SLOTS must be >= 1")
        self.slots = slots
        self.changed = asyncio.Condition()
        self.finals = deque()
        self.previews = deque()
        self.running = 0
        self.finals_since_preview = 0
        self._wakers: set = set()

    def next_ticket(self):
        if self.previews and (
            not self.finals or self.finals_since_preview >= self.MAX_FINALS_WHILE_PREVIEW_WAITS
        ):
            return self.previews[0]
        return self.finals[0]

    @asynccontextmanager
    async def slot(self, preview: bool, cancelled: Event):
        ticket = object()
        queue = self.previews if preview else self.finals
        async with self.changed:
            queue.append(ticket)
            try:
                await self.changed.wait_for(
                    lambda: cancelled.is_set()
                    or (self.running < self.slots and self.next_ticket() is ticket)
                )
                if cancelled.is_set():
                    raise DecodeCancelled
                self.running += 1
                if preview or not self.previews:
                    self.finals_since_preview = 0
                else:
                    self.finals_since_preview += 1
            finally:
                queue.remove(ticket)
                self.changed.notify_all()
        try:
            yield
        finally:
            async with self.changed:
                self.running -= 1
                self.changed.notify_all()

    async def _wake(self):
        async with self.changed:
            self.changed.notify_all()

    async def watch_disconnect(self, request: Request, cancelled: Cancellation):
        while (await request.receive())["type"] != "http.disconnect":
            pass
        cancelled.cancel("disconnected")
        await self._wake()

    def expire(self, cancelled: Cancellation):
        """Timer callback: the caller's deadline has passed."""
        cancelled.cancel("deadline")
        task = asyncio.get_running_loop().create_task(self._wake())
        self._wakers.add(task)
        task.add_done_callback(self._wakers.discard)


_decode_queue = DecodeQueue(int(os.getenv("TRANSLATE_ONNX_DECODE_SLOTS", "1")))


class TranslateResponse(BaseModel):
    text: str
    prompt_tokens: int
    completion_tokens: int
    truncated: bool
    ttft_s: float


@app.get("/health")
async def health() -> JSONResponse:
    ok = _state["encoder"] is not None
    return JSONResponse(
        {"status": "ok" if ok else "loading", "model_dir": MODEL_DIR},
        status_code=200 if ok else 503,
    )


@app.post("/translate", response_model=TranslateResponse)
async def translate(payload: TranslateRequest, request: Request) -> TranslateResponse:
    if _state["encoder"] is None:
        raise HTTPException(status_code=503, detail="model not loaded")
    cancelled = Cancellation()
    monitor = asyncio.create_task(_decode_queue.watch_disconnect(request, cancelled))
    expiry = None
    if payload.deadline_s is not None and payload.deadline_s > 0:
        expiry = asyncio.get_running_loop().call_later(payload.deadline_s, _decode_queue.expire, cancelled)
    queued_at = time.perf_counter()
    try:
        async with _decode_queue.slot(payload.preview, cancelled):
            started_at = time.perf_counter()
            observe("onnx.decode.start", preview=payload.preview,
                    queue_ms=round((started_at - queued_at) * 1000, 3))
            worker = asyncio.create_task(asyncio.to_thread(_translate_sync, payload, cancelled))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                cancelled.set()
                await asyncio.gather(worker, return_exceptions=True)
                raise
            finally:
                observe("onnx.decode.end", preview=payload.preview, cancelled=cancelled.reason,
                        decode_ms=round((time.perf_counter() - started_at) * 1000, 3))
    except DecodeCancelled as error:
        observe("onnx.decode.cancelled", preview=payload.preview, reason=cancelled.reason,
                elapsed_ms=round((time.perf_counter() - queued_at) * 1000, 3))
        if cancelled.reason == "deadline":
            raise HTTPException(status_code=504, detail="translation deadline exceeded") from error
        raise HTTPException(status_code=499, detail="translation caller disconnected") from error
    except KeyError as error:
        raise HTTPException(status_code=400, detail=f"unsupported language: {error}") from error
    finally:
        if expiry is not None:
            expiry.cancel()
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)


# --------------------------------------------------------------- decoding --


def _apply_no_repeat_ngram(logits, generated_tokens, ngram_size):
    import numpy as np

    if ngram_size <= 0 or len(generated_tokens) < ngram_size - 1:
        return logits
    if ngram_size == 1:
        for token_id in set(generated_tokens):
            logits[token_id] = -np.inf
        return logits
    current_prefix = generated_tokens[-(ngram_size - 1):]
    banned = []
    for i in range(len(generated_tokens) - ngram_size + 1):
        if generated_tokens[i:i + ngram_size - 1] == current_prefix:
            banned.append(generated_tokens[i + ngram_size - 1])
    for token_id in banned:
        logits[token_id] = -np.inf
    return logits


def _apply_repetition_penalty(logits, generated_tokens, penalty):
    if penalty <= 1.0:
        return logits
    for token_id in set(generated_tokens):
        if logits[token_id] < 0:
            logits[token_id] *= penalty
        else:
            logits[token_id] /= penalty
    return logits


def _select_next_token(logits, generated_tokens):
    import numpy as np

    logits = logits.astype(np.float32, copy=True)
    logits = _apply_repetition_penalty(logits, generated_tokens, REPETITION_PENALTY)
    logits = _apply_no_repeat_ngram(logits, generated_tokens, NO_REPEAT_NGRAM_SIZE)
    return int(np.argmax(logits))


def _run_encoder(input_ids, attention_mask):
    import numpy as np

    feed = {
        "input_ids": input_ids.astype(np.int64),
        "attention_mask": attention_mask.astype(np.int64),
    }
    return _state["encoder"].run(_state["encoder_outputs"], feed)[0]


def _run_prefix_decoder(sequences, encoder_hidden_states, encoder_attention_mask):
    import numpy as np

    decoder_input_ids = np.asarray(sequences, dtype=np.int64)
    feed = {
        "decoder_input_ids": decoder_input_ids,
        "decoder_attention_mask": np.ones_like(decoder_input_ids),
        "encoder_hidden_states": encoder_hidden_states,
        "encoder_attention_mask": encoder_attention_mask,
    }
    return _state["decoder"].run(_state["decoder_outputs"], feed)


def _run_cached_decoder(token_id, generated_length, encoder_attention_mask, cache_outputs):
    import numpy as np

    decoder_input_ids = np.array([[token_id]], dtype=np.int64)
    decoder_attention_mask = np.ones((1, generated_length), dtype=np.int64)
    feed = {
        "decoder_input_ids": decoder_input_ids,
        "decoder_attention_mask": decoder_attention_mask,
        "encoder_attention_mask": encoder_attention_mask,
    }
    for input_name, cache_index in _state["cache_mapping"]:
        feed[input_name] = cache_outputs[cache_index]
    outputs = _state["decoder_past"].run(_state["cached_outputs"], feed)
    return outputs[0], outputs[1:]


def _log_softmax(logits):
    import numpy as np

    shifted = logits - np.max(logits, axis=-1, keepdims=True)
    return shifted - np.log(np.sum(np.exp(shifted), axis=-1, keepdims=True))


def _beam_search_decode(
    encoder_hidden_states,
    encoder_attention_mask,
    beam_size: int,
    max_target_length: int,
    eos_token_id: int,
    decoder_start_token_id: int,
    start_time: float,
    cancelled: Optional[Event] = None,
):
    """Standard beam search over the same ONNX graphs
    the greedy path below uses -- tried as a fix for a real failure mode
    greedy showed on long, clause-chained Hindi sentences: predicting EOS
    early and silently dropping the sentence's back half (observed:
    ``truncated=False``, well under max_new_tokens, just... done too soon).

    One deliberate simplification: beams that hit EOS are moved to
    ``finished`` and the active batch shrinks from there with no
    replenishment, unlike fairseq/CTranslate2's 2x-beam over-generation. That
    makes this a slightly weaker search than a production implementation,
    but it is enough to tell whether beam search changes the early-EOS
    behaviour at all before committing to a more involved one.

    Returns ``(token_ids, ttft_s, truncated)`` -- ``token_ids`` excludes both
    the decoder-start token and a trailing EOS, matching the greedy path's
    ``generated_tokens[1:]`` convention so both feed the same decode/
    postprocess step in ``_translate_sync``.
    """
    import numpy as np

    enc_hidden = np.repeat(encoder_hidden_states, beam_size, axis=0)
    enc_mask = np.repeat(encoder_attention_mask, beam_size, axis=0)
    outputs = _run_prefix_decoder([[decoder_start_token_id]] * beam_size, enc_hidden, enc_mask)
    # Every row is identical here -- same start token, same source, replicated
    # beam_size times. Seed beam_size *distinct* beams from one row's top-k
    # instead of treating this as a real (already-diverged) beam step.
    step_logits = outputs[0][0, -1, :].astype(np.float32)
    step_logits = _apply_repetition_penalty(step_logits, [decoder_start_token_id], REPETITION_PENALTY)
    step_logits = _apply_no_repeat_ngram(step_logits, [decoder_start_token_id], NO_REPEAT_NGRAM_SIZE)
    log_probs = _log_softmax(step_logits)
    top_ids = np.argsort(-log_probs)[:beam_size]

    cache = list(outputs[1:])
    beam_scores = log_probs[top_ids].astype(np.float64)
    sequences = [[decoder_start_token_id, int(tok)] for tok in top_ids]
    ttft_s = time.perf_counter() - start_time

    finished: list = []  # (length_normalized_score, token_ids)
    generated_length = 2

    while sequences and generated_length < max_target_length:
        if cancelled is not None and cancelled.is_set():
            raise DecodeCancelled
        active = len(sequences)
        if USE_KV_CACHE:
            last_tokens = np.array([[seq[-1]] for seq in sequences], dtype=np.int64)
            feed = {
                "decoder_input_ids": last_tokens,
                "decoder_attention_mask": np.ones((active, generated_length), dtype=np.int64),
                "encoder_attention_mask": enc_mask[:active],
            }
            for input_name, cache_index in _state["cache_mapping"]:
                feed[input_name] = cache[cache_index]
            outputs = _state["decoder_past"].run(_state["cached_outputs"], feed)
        else:
            outputs = _run_prefix_decoder(sequences, enc_hidden[:active], enc_mask[:active])
        step_logits = outputs[0][:, -1, :].astype(np.float32)
        cache = list(outputs[1:])

        for i, seq in enumerate(sequences):
            step_logits[i] = _apply_repetition_penalty(step_logits[i], seq, REPETITION_PENALTY)
            step_logits[i] = _apply_no_repeat_ngram(step_logits[i], seq, NO_REPEAT_NGRAM_SIZE)
        step_log_probs = _log_softmax(step_logits)

        candidate_scores = beam_scores[:, None] + step_log_probs
        flat = candidate_scores.reshape(-1)
        vocab_size = step_log_probs.shape[-1]
        keep = min(active, flat.size)
        top_flat = np.argpartition(-flat, keep - 1)[:keep]
        top_flat = top_flat[np.argsort(-flat[top_flat])]
        parents = top_flat // vocab_size
        tokens = top_flat % vocab_size

        new_sequences, new_scores, keep_indices = [], [], []
        for parent, token, score in zip(parents, tokens, flat[top_flat]):
            seq = sequences[int(parent)] + [int(token)]
            if int(token) == eos_token_id:
                finished.append((float(score) / len(seq), seq))
            else:
                new_sequences.append(seq)
                new_scores.append(score)
                keep_indices.append(int(parent))

        if not new_sequences:
            break

        cache = [tensor[keep_indices] for tensor in cache]
        sequences = new_sequences
        beam_scores = np.array(new_scores, dtype=np.float64)
        generated_length += 1

        if len(finished) >= beam_size:
            break
        # Stop once no active beam can still beat the best finished one. The
        # beam does not refill after a hypothesis ends, so waiting for every
        # beam to emit EOS let one wandering beam run to max_target_length:
        # an 8192-step final, or a 512-step preview that outlives its caller,
        # while the reported completion_tokens stayed short.
        if finished and max(item[0] for item in finished) >= float(beam_scores.max()) / generated_length:
            break

    for seq, score in zip(sequences, beam_scores):
        finished.append((float(score) / len(seq), seq))

    finished.sort(key=lambda item: item[0], reverse=True)
    best_sequence = finished[0][1]

    truncated = best_sequence[-1] != eos_token_id
    output_tokens = best_sequence[1:]
    if output_tokens and output_tokens[-1] == eos_token_id:
        output_tokens = output_tokens[:-1]
    return output_tokens, ttft_s, truncated


def _translate_sync(payload: TranslateRequest, cancelled: Optional[Event] = None) -> TranslateResponse:
    if cancelled is not None and cancelled.is_set():
        raise DecodeCancelled
    tokenizer = _state["tokenizer"]
    # One IndicProcessor per request, never shared. preprocess_batch pushes a
    # placeholder map onto a queue inside the processor; postprocess_batch
    # pops one and then clears the whole queue. With a shared instance, two
    # overlapping requests push two maps, the first to finish pops its own
    # and clears the other's, and the second blocks forever on an empty
    # queue -- until the next request pushes a map, which it then takes, and
    # that request blocks instead. Every response after that arrives one
    # request late (reproduced on spark-d341, 2026-12-10). A per-request
    # instance also means a request that fails between the two calls cannot
    # leave a stale map for the next one. Construction costs ~0.1 ms.
    processor = _state["new_processor"]()
    eos_token_id = _state["eos_token_id"]

    start = time.perf_counter()
    processed = processor.preprocess_batch(
        [payload.text], src_lang=payload.src_lang, tgt_lang=payload.tgt_lang
    )
    tokenized = tokenizer(
        processed, return_tensors="np", padding=True, truncation=True, max_length=MAX_SOURCE_LENGTH
    )
    input_ids = tokenized["input_ids"]
    attention_mask = tokenized["attention_mask"]
    prompt_tokens = int(input_ids.shape[1])
    max_target_length = max(1, payload.max_new_tokens)

    encoder_hidden_states = _run_encoder(input_ids, attention_mask)

    if payload.beam_size > 1:
        output_tokens, ttft_s, truncated = _beam_search_decode(
            encoder_hidden_states,
            attention_mask,
            payload.beam_size,
            max_target_length,
            eos_token_id,
            _state["decoder_start_token_id"],
            start,
            cancelled,
        )
    else:
        generated_tokens = [_state["decoder_start_token_id"]]
        logits, *cache_outputs = _run_prefix_decoder([generated_tokens], encoder_hidden_states, attention_mask)
        next_token = _select_next_token(logits[0, -1], generated_tokens)
        ttft_s = time.perf_counter() - start

        truncated = True
        while len(generated_tokens) < max_target_length:
            if cancelled is not None and cancelled.is_set():
                raise DecodeCancelled
            if next_token == eos_token_id:
                truncated = False
                break
            generated_tokens.append(next_token)
            if len(generated_tokens) >= max_target_length:
                break
            if USE_KV_CACHE:
                logits, cache_outputs = _run_cached_decoder(
                    next_token, len(generated_tokens), attention_mask, cache_outputs
                )
            else:
                (logits,) = _run_prefix_decoder([generated_tokens], encoder_hidden_states, attention_mask)
            next_token = _select_next_token(logits[0, -1], generated_tokens)

        output_tokens = generated_tokens[1:]

    translation = tokenizer.decode(output_tokens, skip_special_tokens=True)
    translation = processor.postprocess_batch([translation], lang=payload.tgt_lang)[0]

    return TranslateResponse(
        text=translation,
        prompt_tokens=prompt_tokens,
        completion_tokens=len(output_tokens),
        truncated=truncated,
        ttft_s=ttft_s,
    )


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", "8090")), ws_ping_interval=100, ws_ping_timeout=100)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
