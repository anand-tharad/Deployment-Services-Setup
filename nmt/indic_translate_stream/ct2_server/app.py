# SPDX-License-Identifier: Apache-2.0
"""CTranslate2 model server for the fine-tuned IndicTrans2 checkpoint.

Same HTTP contract as onnx_server/app.py, so the translation service talks to
it with the same client (backend kind ``ct2``):

    POST /translate  {"text", "src_lang", "tgt_lang", "max_new_tokens",
                      "preview", optional "beam_size"}
      -> {"text", "prompt_tokens", "completion_tokens", "truncated",
          "input_truncated", "queue_ms", "inference_ms", "batch_size", "lane"}
    GET  /health     {"status": "ok", ...}
    GET  /stats      counters and queue depths

Why this exists: the ONNX server decodes one request per thread, copying the
whole KV cache to the host and back on every token (~33 MB/step at beam 5),
so concurrent sessions each burn a core and contend for the GPU. CTranslate2
runs the decode loop in C++, batches concurrent requests, and its replicas
share one copy of the weights. See scheduler.py for how requests are batched
and engine.py for how a batch is decoded.

Configuration is environment variables, read once at startup:

  TRANSLATE_CT2_MODEL_DIR        converted model (required)
  TRANSLATE_CT2_TOKENIZER_DIR    default: <model_dir>/hf_tokenizer
  TRANSLATE_CT2_DEVICE           cpu | cuda | auto            (cuda)
  TRANSLATE_CT2_DEVICE_INDEX                                  (0)
  TRANSLATE_CT2_COMPUTE_TYPE     e.g. int8_float32, int8_float16, default
  TRANSLATE_CT2_INTRA_THREADS    threads per replica          (4)
  TRANSLATE_CT2_LANES            name:max_tokens:workers,...  (short:64:1,long:256:1)
  TRANSLATE_CT2_MAX_BATCH_SIZE                                (16)
  TRANSLATE_CT2_MAX_WAIT_MS      batch gathering window       (10)
  TRANSLATE_CT2_MAX_QUEUE        queued requests before 503   (256)
  TRANSLATE_CT2_CHUNK_MAX_WORDS  finals: split at Hindi sentence ends, cut runs longer
                                 than this many words; 0 = off  (100)
  TRANSLATE_CT2_CHUNK_MIN_WORDS  finals: merge shorter pieces into a neighbour  (3)
  TRANSLATE_CT2_CHUNK_PREVIEWS   chunk previews too         (true)
  TRANSLATE_CT2_CACHE_SIZE       translated chunks kept for reuse; 0 = off  (4096)
  TRANSLATE_CT2_FINAL_BEAM_SIZE                               (5)
  TRANSLATE_CT2_PREVIEW_BEAM_SIZE  default: same as final
  TRANSLATE_CT2_REPETITION_PENALTY                            (1.15)
  TRANSLATE_CT2_NO_REPEAT_NGRAM_SIZE                          (3)
  TRANSLATE_CT2_MAX_INPUT_LENGTH  source tokens kept          (256)
  TRANSLATE_CT2_MAX_DECODING_LENGTH                           (256)
  TRANSLATE_CT2_REQUEST_TIMEOUT_S server-side bound per request (120)

The decoding defaults match the ONNX server (beam 5, repetition penalty
1.15, no-repeat n-gram 3), for previews and finals alike. Previews and finals
are still batched separately and finals go first. With beam search a batch
returns when its slowest member finishes, which is what the length lanes are
for; setting TRANSLATE_CT2_PREVIEW_BEAM_SIZE=1 would additionally let greedy
previews return one by one (see engine.py). 256 is this checkpoint's
max_source_positions / max_target_positions; longer input is truncated and
reported as ``input_truncated``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Optional

from asr_observability import TransportObservability, observe

try:
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.responses import JSONResponse
    from pydantic import BaseModel
    import uvicorn
except ImportError:  # pragma: no cover - deployment-only path
    sys.exit("pip install fastapi uvicorn pydantic -- required for the CTranslate2 model server")

from .engine import Engine, EngineSettings
from . import chunking
from .cache import ChunkCache
from .scheduler import Job, QueueFull, Scheduler, parse_lanes

log = logging.getLogger("translate.ct2")


def _env(name: str, default: str) -> str:
    return os.environ.get(f"TRANSLATE_CT2_{name}", default).strip()


def load_settings() -> dict:
    model_dir = _env("MODEL_DIR", "")
    tokenizer_dir = _env("TOKENIZER_DIR", "") or os.path.join(model_dir, "hf_tokenizer")
    device = _env("DEVICE", "cuda")
    if device == "auto":
        import ctranslate2

        device = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
    lanes = parse_lanes(_env("LANES", "short:64:1,long:256:1"))
    engine = EngineSettings(
        model_dir=model_dir,
        tokenizer_dir=tokenizer_dir,
        device=device,
        device_index=int(_env("DEVICE_INDEX", "0")),
        compute_type=_env("COMPUTE_TYPE", "int8_float32" if device == "cpu" else "int8_float16"),
        intra_threads=int(_env("INTRA_THREADS", "4")),
        inter_threads=sum(lane.workers for lane in lanes),
        max_input_length=int(_env("MAX_INPUT_LENGTH", "256")),
        max_decoding_length=int(_env("MAX_DECODING_LENGTH", "256")),
        repetition_penalty=float(_env("REPETITION_PENALTY", "1.15")),
        no_repeat_ngram_size=int(_env("NO_REPEAT_NGRAM_SIZE", "3")),
    )
    settings = {
        "engine": engine,
        "lanes": lanes,
        "max_batch_size": int(_env("MAX_BATCH_SIZE", "16")),
        "max_wait_s": float(_env("MAX_WAIT_MS", "10")) / 1000.0,
        "max_queue": int(_env("MAX_QUEUE", "256")),
        "final_beam_size": int(_env("FINAL_BEAM_SIZE", "5")),
        "preview_beam_size": int(_env("PREVIEW_BEAM_SIZE", "") or _env("FINAL_BEAM_SIZE", "5")),
        "request_timeout_s": float(_env("REQUEST_TIMEOUT_S", "120")),
        "chunk_max_words": int(_env("CHUNK_MAX_WORDS", "100")),
        "chunk_min_words": int(_env("CHUNK_MIN_WORDS", "3")),
        # Sentences longer than this (chars) are split at clause ends; 0 disables.
        "chunk_long_chars": int(_env("CHUNK_LONG_CHARS", "150")),
        "chunk_previews": _env("CHUNK_PREVIEWS", "true").lower() in ("1", "true", "yes", "on"),
        "cache_size": int(_env("CACHE_SIZE", "4096")),
    }
    problems = []
    if not model_dir or not os.path.isdir(model_dir):
        problems.append(f"TRANSLATE_CT2_MODEL_DIR is not a directory: {model_dir!r}")
    if not os.path.isdir(tokenizer_dir):
        problems.append(f"tokenizer directory does not exist: {tokenizer_dir!r}")
    if engine.intra_threads < 1:
        problems.append("TRANSLATE_CT2_INTRA_THREADS must be >= 1")
    if settings["final_beam_size"] < 1 or settings["preview_beam_size"] < 1:
        problems.append("beam sizes must be >= 1")
    if settings["request_timeout_s"] <= 0:
        problems.append("TRANSLATE_CT2_REQUEST_TIMEOUT_S must be > 0")
    if problems:
        sys.exit("CTranslate2 server misconfigured:\n  - " + "\n  - ".join(problems))
    return settings


class TranslateRequest(BaseModel):
    text: str
    src_lang: str
    tgt_lang: str = "eng_Latn"
    max_new_tokens: int = 256
    preview: bool = False
    #: Overrides the configured beam for this request (testing/comparison).
    beam_size: Optional[int] = None


class TranslateResponse(BaseModel):
    text: str
    prompt_tokens: int
    completion_tokens: int
    truncated: bool
    input_truncated: bool
    ttft_s: Optional[float] = None
    queue_ms: float
    inference_ms: float
    batch_size: int
    lane: str
    chunks: int = 1


class Server:
    """Owns the engine, the scheduler and the worker loops."""

    def __init__(self, settings: dict, engine: Engine) -> None:
        self.settings = settings
        self.engine = engine
        self.scheduler = Scheduler(
            settings["lanes"],
            max_batch_size=settings["max_batch_size"],
            max_wait_s=settings["max_wait_s"],
            max_queue=settings["max_queue"],
        )
        workers = sum(lane.workers for lane in settings["lanes"])
        # One thread per CTranslate2 replica for batches, plus a small pool
        # for encode() so tokenization never queues behind a decode.
        self._decode_pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ct2-decode")
        self._encode_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ct2-encode")
        self._tasks: list[asyncio.Task] = []
        self.stats = Counter()
        self.active_batches = 0
        self.cache = ChunkCache(settings.get("cache_size", 0))

    async def start(self) -> None:
        for lane in self.settings["lanes"]:
            for index in range(lane.workers):
                self._tasks.append(asyncio.create_task(
                    self._worker(lane.name), name=f"ct2-{lane.name}-{index}"))

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._decode_pool.shutdown(wait=False, cancel_futures=True)
        self._encode_pool.shutdown(wait=False, cancel_futures=True)

    async def _worker(self, lane: str) -> None:
        loop = asyncio.get_running_loop()
        while True:
            batch = await self.scheduler.next_batch(lane)
            if not batch:
                continue
            started = time.monotonic()
            for job in batch:
                job.batch_started = started
                job.batch_size = len(batch)
            tgt_lang = batch[0].tgt_lang
            self.active_batches += 1
            self.stats["batches"] += 1
            self.stats[f"batches_{'preview' if batch[0].preview else 'final'}"] += 1
            try:
                await loop.run_in_executor(
                    self._decode_pool, self.engine.run_batch, batch, tgt_lang, self._on_done)
            except Exception as error:  # run_batch already isolates failures; belt and braces
                log.exception("worker %s: batch crashed", lane)
                for job in batch:
                    job.resolve(error=error)
            finally:
                self.active_batches -= 1
            # Anything still unresolved here was abandoned mid-decode.
            for job in batch:
                if job.future is not None and not job.future.done():
                    job.resolve(error=asyncio.CancelledError())
            observe("ct2.batch", lane=lane, size=len(batch), preview=batch[0].preview,
                    beam=batch[0].beam_size, ms=round((time.monotonic() - started) * 1000, 1))

    def _on_done(self, job: Job, outcome, error) -> None:
        if error is not None:
            self.stats["failed"] += 1
            job.resolve(error=error)
            return
        self.stats["completed"] += 1
        job.resolve(value=outcome)

    async def translate(self, payload: TranslateRequest, request: Optional[Request]) -> dict:
        received = time.monotonic()
        if not payload.text.strip():
            # Nothing to translate. Decoding it anyway yields a stray quote
            # mark, so answer directly without touching the model.
            self.stats["empty"] += 1
            return TranslateResponse(text="", prompt_tokens=0, completion_tokens=0, truncated=False,
                                     input_truncated=False, queue_ms=0.0, inference_ms=0.0,
                                     batch_size=0, lane="").model_dump()
        pieces = [payload.text]
        chunk_this = not payload.preview or self.settings.get("chunk_previews", False)
        if chunk_this and self.settings["chunk_max_words"] > 0:
            pieces = chunking.chunk(payload.text, max_words=self.settings["chunk_max_words"],
                                    min_words=self.settings["chunk_min_words"],
                                    long_chars=self.settings["chunk_long_chars"])
        if len(pieces) > 1:
            self.stats["chunked"] += 1
        watch = request if len(pieces) == 1 else None  # one receive() reader per request
        tasks = [asyncio.ensure_future(self._translate_one(payload, piece, watch)) for piece in pieces]
        try:
            parts = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            raise
        return TranslateResponse(
            text=chunking.join([outcome.text for outcome, _ in parts]),
            prompt_tokens=sum(outcome.prompt_tokens for outcome, _ in parts),
            completion_tokens=sum(outcome.completion_tokens for outcome, _ in parts),
            truncated=any(outcome.truncated for outcome, _ in parts),
            input_truncated=any(outcome.input_truncated for outcome, _ in parts),
            queue_ms=round(max(started - received for _, (_, _, started) in parts) * 1000, 2),
            inference_ms=round(max(outcome.finished_at - started for outcome, (_, _, started) in parts) * 1000, 2),
            batch_size=max(size for _, (_, size, _) in parts),
            lane="+".join(dict.fromkeys(lane for _, (lane, _, _) in parts)),
            chunks=len(parts),
        ).model_dump()

    async def _translate_one(self, payload: TranslateRequest, text: str, request: Optional[Request]):
        """-> (outcome, (lane, batch size, batch start)) for one chunk, from the cache when possible."""
        beam = max(1, payload.beam_size or (
            self.settings["preview_beam_size"] if payload.preview else self.settings["final_beam_size"]))
        key = (payload.src_lang, payload.tgt_lang, beam, payload.max_new_tokens, text)

        async def compute():
            outcome, job, started = await self._decode_one(payload, text, beam, request)
            return outcome, (job.lane, getattr(job, "batch_size", 1), started)

        outcome, source = await self.cache.run(key, compute)
        if isinstance(source, str):  # "hit" or "shared"
            self.stats[f"cache_{source}"] += 1
            now = time.monotonic()
            return dataclasses.replace(outcome, finished_at=now), (f"cache_{source}", 0, now)
        if self.cache.size:
            self.stats["cache_miss"] += 1
        return outcome, source

    async def _decode_one(self, payload: TranslateRequest, text: str, beam: int, request: Optional[Request]):
        """-> (outcome, job, batch start): one chunk through the scheduler."""
        loop = asyncio.get_running_loop()
        received = time.monotonic()
        try:
            tokens, processor, input_truncated = await loop.run_in_executor(
                self._encode_pool, self.engine.encode, text, payload.src_lang, payload.tgt_lang)
        except KeyError as error:
            raise HTTPException(status_code=400, detail=f"unsupported language or token: {error}") from error
        job = Job(text=text, preview=payload.preview, beam_size=beam,
                  max_new_tokens=max(1, payload.max_new_tokens), tokens=tokens,
                  processor=processor, input_truncated=input_truncated,
                  future=loop.create_future(), loop=loop)
        job.tgt_lang = payload.tgt_lang
        if input_truncated:
            self.stats["input_truncated"] += 1
            log.warning("input truncated to %d tokens (%d chars of text)",
                        self.settings["engine"].max_input_length, len(text))
        try:
            await self.scheduler.submit(job)
        except QueueFull as error:
            self.stats["rejected"] += 1
            raise HTTPException(status_code=503, detail=str(error)) from error
        self.stats["requests"] += 1
        watcher = asyncio.create_task(self._watch_disconnect(request, job)) if request else None
        try:
            outcome = await asyncio.wait_for(asyncio.shield(job.future),
                                             timeout=self.settings["request_timeout_s"])
        except asyncio.TimeoutError:
            job.cancel()
            self.stats["timed_out"] += 1
            raise HTTPException(status_code=504, detail="translation timed out") from None
        except asyncio.CancelledError:
            job.cancel()
            if job.future.cancelled():
                self.stats["abandoned"] += 1
                raise HTTPException(status_code=499, detail="client went away") from None
            raise
        except Exception as error:
            raise HTTPException(status_code=500,
                                detail=f"translation failed: {type(error).__name__}: {error}") from error
        finally:
            if watcher is not None:
                watcher.cancel()
            await self.scheduler.wake()
        return outcome, job, getattr(job, "batch_started", received)

    @staticmethod
    async def _watch_disconnect(request: Request, job: Job) -> None:
        """Cancel the job when the caller hangs up. The body is already read,
        so the next ASGI message is the disconnect (or nothing, until then)."""
        try:
            while True:
                message = await request.receive()
                if message.get("type") == "http.disconnect":
                    job.cancel()
                    return
        except asyncio.CancelledError:
            pass

    def snapshot(self) -> dict:
        engine = self.settings["engine"]
        return {
            "device": engine.device,
            "compute_type": self.engine.compute_type,
            "intra_threads": engine.intra_threads,
            "replicas": engine.inter_threads,
            "max_batch_size": self.settings["max_batch_size"],
            "max_wait_ms": self.settings["max_wait_s"] * 1000,
            "final_beam_size": self.settings["final_beam_size"],
            "preview_beam_size": self.settings["preview_beam_size"],
            "repetition_penalty": engine.repetition_penalty,
            "no_repeat_ngram_size": engine.no_repeat_ngram_size,
            "max_input_length": engine.max_input_length,
            "max_decoding_length": engine.max_decoding_length,
            "queued": self.scheduler.depth(),
            "active_batches": self.active_batches,
            "lanes": self.scheduler.snapshot(),
            "chunk_previews": self.settings.get("chunk_previews", False),
            "cache": {"size": self.cache.size, "entries": len(self.cache)},
            "counters": dict(self.stats),
            "model_load_s": round(self.engine.load_seconds, 2),
        }


_server: Optional[Server] = None


@asynccontextmanager
async def lifespan(_app):
    global _server
    settings = load_settings()
    engine_settings = settings["engine"]
    log.info("loading CTranslate2 model from %s (device=%s compute_type=%s intra=%d replicas=%d)",
             engine_settings.model_dir, engine_settings.device, engine_settings.compute_type,
             engine_settings.intra_threads, engine_settings.inter_threads)
    engine = await asyncio.to_thread(Engine, engine_settings)
    _server = Server(settings, engine)
    await _server.start()
    log.info("backend=ct2 ready: %s", _server.snapshot())
    try:
        yield
    finally:
        await _server.stop()


app = FastAPI(title="indictrans2-ct2-server", version="0.1.0", lifespan=lifespan)
app.add_middleware(TransportObservability, service="translation-ct2")


@app.get("/health")
async def health() -> JSONResponse:
    if _server is None:
        return JSONResponse({"status": "loading"}, status_code=503)
    return JSONResponse({"status": "ok", **_server.snapshot()})


@app.get("/stats")
async def stats() -> JSONResponse:
    if _server is None:
        return JSONResponse({"status": "loading"}, status_code=503)
    return JSONResponse(_server.snapshot())


@app.post("/translate", response_model=TranslateResponse)
async def translate(payload: TranslateRequest, request: Request):
    if _server is None:
        raise HTTPException(status_code=503, detail="model not loaded")
    return await _server.translate(payload, request)


def main() -> int:
    try:
        import dss_logging  # common/dss_logging.py
        dss_logging.setup("translation-model", trace_only=("uvicorn.error", "uvicorn.access", "translate.ct2.engine"))
        log_config = None
    except ImportError:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
        log_config = uvicorn.config.LOGGING_CONFIG
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", "8090")),
                log_level="info", access_log=False, log_config=log_config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
