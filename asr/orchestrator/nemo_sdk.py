# SPDX-License-Identifier: Apache-2.0
"""ctypes binding for the nemo-speech ASR C ABI (include/nemo_speech/asr.h).

Field order and types mirror that header exactly. The structs are append-only
and each starts with `size`, which the library uses to tell which tail fields a
caller knows about, so `size` must be the sizeof of the struct actually built.

Scope: the streaming path plus result accessors.

The orchestrator drives RC3 through streaming_recognize rather than
recognize_f32 on purpose. recognize_f32 routes normal-length audio to the
offline runner, which decodes at the baked offline att_context_size instead of
running the cache-aware streaming encoder. Only the streaming entry points
guarantee CacheStreamRunner and honour rnnt_right_context.
"""

from __future__ import annotations

import ctypes as C
import os
import sys
from ctypes import POINTER, byref, c_bool, c_char_p, c_double, c_float, c_int32, c_size_t
from pathlib import Path
from typing import Iterator, List, NamedTuple, Optional, Sequence, Tuple

# ---------------------------------------------------------------- status codes

OK = 0
ERROR_INVALID_ARGUMENT = 1
ERROR_OUT_OF_MEMORY = 2
ERROR_RUNTIME = 3
ERROR_CANCELLED = 4

_STATUS = {
    OK: "ok",
    ERROR_INVALID_ARGUMENT: "invalid argument",
    ERROR_OUT_OF_MEMORY: "out of memory",
    ERROR_RUNTIME: "runtime error",
    ERROR_CANCELLED: "cancelled",
}

DECODER_GREEDY = 0
DECODER_FLASHLIGHT = 1


class AsrError(RuntimeError):
    pass


# -------------------------------------------------------------------- structs


class BackendConfig(C.Structure):
    _fields_ = [("size", c_size_t), ("gpu", c_int32)]


class ModelConfig(C.Structure):
    _fields_ = [("size", c_size_t), ("path", c_char_p), ("name", c_char_p)]


class StreamingConfig(C.Structure):
    _fields_ = [
        ("size", c_size_t),
        ("chunk_size", c_float),
        ("ctc_left_padding", c_float),
        ("ctc_right_padding", c_float),
        ("rnnt_right_context", c_int32),
        # Pre-fix cache-aware stream startup. Changes mel-to-encoder-frame
        # alignment for the whole utterance; only for reproducing transcripts
        # measured against a pre-fix build.
        ("legacy_first_chunk_zero_pad", c_bool),
    ]


class DecoderConfig(C.Structure):
    _fields_ = [
        ("size", c_size_t),
        ("kind", c_int32),
        ("flashlight_lm", c_char_p),
        ("flashlight_lexicon", c_char_p),
        ("flashlight_tokenizer", c_char_p),
        ("beam_size", c_int32),
        ("beam_size_token", c_int32),
        ("beam_threshold", c_double),
        ("lm_weight", c_double),
        ("word_insertion_score", c_double),
        ("max_boost", c_double),
    ]


class VadConfig(C.Structure):
    _fields_ = [
        ("size", c_size_t),
        ("model_path", c_char_p),
        ("enable_masking", c_bool),
        ("onset", c_float),
        ("offset", c_float),
    ]


class EndpointingConfig(C.Structure):
    _fields_ = [
        ("size", c_size_t),
        ("enable", c_bool),
        ("vad_based", c_bool),
        ("stop_history_eou_ms", c_int32),
    ]


class PostprocConfig(C.Structure):
    _fields_ = [
        ("size", c_size_t),
        ("profanity_list_path", c_char_p),
        ("itn_model_dir", c_char_p),
        ("pnc_model_path", c_char_p),
    ]


class DiarConfig(C.Structure):
    _fields_ = [
        ("size", c_size_t),
        ("model_path", c_char_p),
        ("chunk_frames", c_int32),
        ("right_context_frames", c_int32),
        ("left_context_frames", c_int32),
        ("fifo_frames", c_int32),
        ("spkcache_frames", c_int32),
        ("update_period_frames", c_int32),
    ]


class BatchingConfig(C.Structure):
    _fields_ = [
        ("size", c_size_t),
        ("enable", c_bool),
        ("max_batch_size", c_int32),
        ("max_queue_delay_us", c_int32),
        ("max_queue_depth", c_int32),
        ("ingress_cohort_delay_us", c_int32),
        ("state_arena_slots", c_int32),
    ]


class RecognizerConfig(C.Structure):
    _fields_ = [
        ("size", c_size_t),
        ("backend", POINTER(BackendConfig)),
        ("model", POINTER(ModelConfig)),
        ("streaming", POINTER(StreamingConfig)),
        ("decoder", POINTER(DecoderConfig)),
        ("vad", POINTER(VadConfig)),
        ("endpointing", POINTER(EndpointingConfig)),
        ("postproc", POINTER(PostprocConfig)),
        ("diar", POINTER(DiarConfig)),
        ("batching", POINTER(BatchingConfig)),
    ]


class SpeechContext(C.Structure):
    _fields_ = [
        ("size", c_size_t),
        ("phrases", POINTER(c_char_p)),
        ("phrase_count", c_size_t),
        ("boost", c_float),
    ]


class RecognitionOptions(C.Structure):
    _fields_ = [
        ("size", c_size_t),
        ("request_id", c_char_p),
        ("language_code", c_char_p),
        ("interim_results", c_bool),
        ("enable_word_time_offsets", c_bool),
        ("enable_automatic_punctuation", c_bool),
        ("verbatim_transcripts", c_bool),
        ("profanity_filter", c_bool),
        ("stop_history_eou_ms", c_int32),
        ("speech_contexts", POINTER(SpeechContext)),
        ("speech_context_count", c_size_t),
        ("max_alternatives", c_int32),
        ("enable_speaker_diarization", c_bool),
        ("max_speaker_count", c_int32),
        # Per-request blank penalty. Negative inherits the configured value;
        # 0 is a real setting (unbiased decoding), so 0 is NOT the sentinel.
        ("blank_penalty", c_double),
        # Per-request endpointing: 1 on, 0 off, negative inherits. Lets one
        # recognizer serve batch (one final per request) and live (one per
        # utterance) without a second copy of the weights.
        ("enable_endpointing", c_int32),
    ]


# ------------------------------------------------------------- library loading

_DEFAULT_NAMES = {
    "linux": "libnemo_speech_asr_c.so",
    "darwin": "libnemo_speech_asr_c.dylib",
    "win32": "nemo_speech_asr_c.dll",
}


def _candidates() -> Iterator[Path]:
    # Pick up nemotron.env so the path is configured once rather than exported
    # before every command.
    try:
        import env_file
        env_file.load()
    except Exception:
        pass
    explicit = os.environ.get("NEMO_SPEECH_ASR_LIB")
    if explicit:
        yield Path(explicit)
        return
    name = _DEFAULT_NAMES.get(sys.platform, _DEFAULT_NAMES["linux"])
    roots: List[Path] = []
    build_dir = os.environ.get("NEMO_SPEECH_BUILD_DIR")
    if build_dir:
        roots.append(Path(build_dir))
    # A checkout has the library under build/<preset>/{bin,lib}; which preset is
    # not guessable, so try each one that exists, newest first.
    home = os.environ.get("NEMO_SPEECH_HOME")
    if home:
        builds = sorted(
            (p for p in (Path(home) / "build").glob("*") if p.is_dir()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        roots.extend(builds)
    # The install script lays the SDK out under <prefix>/share/nemo-speech/,
    # not directly in <prefix>/lib, so both shapes are searched.
    for prefix in (Path.home() / ".local", Path("/usr/local"), Path("/usr")):
        roots.append(prefix / "share" / "nemo-speech")
    roots += [Path.home() / ".local", Path("/usr/local"), Path("/usr")]
    for root in roots:
        for sub in ("lib", "lib64", "bin"):
            yield root / sub / name
        yield root / name
    yield Path(name)  # fall back to the loader default search path


def load_library() -> C.CDLL:
    """Load libnemo_speech_asr_c. NEMO_SPEECH_ASR_LIB overrides the search."""
    tried: List[str] = []
    for path in _candidates():
        try:
            return C.CDLL(str(path))
        except OSError:
            tried.append(str(path))
    raise AsrError(
        "could not load the nemo-speech ASR C library. Point "
        "NEMO_SPEECH_ASR_LIB at the built shared object, for example "
        "<checkout>/build/cuda-asr/lib/libnemo_speech_asr_c.so. Tried: "
        + ", ".join(tried)
    )


def _bind(lib_handle: C.CDLL) -> None:
    void_p = C.c_void_p
    signatures = [
        ("nemo_speech_asr_recognition_options_default", RecognitionOptions, []),
        ("nemo_speech_asr_create", c_int32, [POINTER(RecognizerConfig), POINTER(void_p)]),
        ("nemo_speech_asr_destroy", None, [void_p]),
        ("nemo_speech_asr_streaming_recognize", c_int32,
         [void_p, POINTER(RecognitionOptions), POINTER(void_p)]),
        ("nemo_speech_asr_stream_push_f32", c_int32,
         [void_p, POINTER(c_float), c_size_t, c_int32]),
        ("nemo_speech_asr_stream_force_endpoint", c_int32, [void_p]),
        ("nemo_speech_asr_stream_finish", c_int32, [void_p]),
        ("nemo_speech_asr_stream_next", c_int32, [void_p, POINTER(void_p)]),
        ("nemo_speech_asr_stream_close", None, [void_p]),
        ("nemo_speech_asr_stream_capture_encoding", c_int32, [void_p, c_bool]),
        ("nemo_speech_asr_stream_take_prepared_encoding", c_int32,
         [void_p, POINTER(void_p)]),
        ("nemo_speech_asr_decode_prepared", c_int32,
         [void_p, void_p, POINTER(RecognitionOptions), POINTER(void_p)]),
        ("nemo_speech_asr_prepared_encoding_frames", c_int32, [void_p]),
        ("nemo_speech_asr_prepared_encoding_size_bytes", c_size_t, [void_p]),
        ("nemo_speech_asr_prepared_encoding_destroy", None, [void_p]),
        ("nemo_speech_asr_result_is_final", c_bool, [void_p]),
        ("nemo_speech_asr_result_audio_processed", c_float, [void_p]),
        ("nemo_speech_asr_result_alternative_count", c_size_t, [void_p]),
        ("nemo_speech_asr_result_transcript", c_char_p, [void_p, c_size_t]),
        ("nemo_speech_asr_result_confidence", c_float, [void_p, c_size_t]),
        ("nemo_speech_asr_result_word_count", c_size_t, [void_p, c_size_t]),
        ("nemo_speech_asr_result_word_text", c_char_p, [void_p, c_size_t, c_size_t]),
        ("nemo_speech_asr_result_word_start_time", c_int32, [void_p, c_size_t, c_size_t]),
        ("nemo_speech_asr_result_word_end_time", c_int32, [void_p, c_size_t, c_size_t]),
        ("nemo_speech_asr_result_destroy", None, [void_p]),
        ("nemo_speech_asr_last_error", c_char_p, []),
        ("nemo_speech_asr_version", c_char_p, []),
    ]
    for name, restype, argtypes in signatures:
        fn = getattr(lib_handle, name)
        fn.restype = restype
        fn.argtypes = argtypes
    pre_itn = getattr(lib_handle, "nemo_speech_asr_result_transcript_no_itn", None)
    if pre_itn is not None:
        pre_itn.restype = c_char_p
        pre_itn.argtypes = [void_p, c_size_t]


_LIB = None


def lib() -> C.CDLL:
    global _LIB
    if _LIB is None:
        handle = load_library()
        _bind(handle)
        _LIB = handle
    return _LIB


def _check(status: int, what: str) -> None:
    if status == OK:
        return
    detail = lib().nemo_speech_asr_last_error()
    message = detail.decode("utf-8", "replace") if detail else ""
    suffix = ": " + message if message else ""
    raise AsrError(what + ": " + _STATUS.get(status, str(status)) + suffix)


def version() -> str:
    return lib().nemo_speech_asr_version().decode()


# ---------------------------------------------------------------- result types


class Word(NamedTuple):
    text: str
    start: float  # seconds
    end: float


class Hypothesis(NamedTuple):
    text: str
    is_final: bool
    confidence: float
    audio_processed: float
    words: tuple
    text_no_itn: Optional[str] = None


def _read_result(handle: C.c_void_p, want_words: bool) -> Hypothesis:
    api = lib()
    alternatives = api.nemo_speech_asr_result_alternative_count(handle)
    text = ""
    text_no_itn = None
    confidence = 0.0
    words: tuple = ()
    if alternatives:
        raw = api.nemo_speech_asr_result_transcript(handle, 0)
        text = raw.decode("utf-8", "replace") if raw else ""
        pre_itn = getattr(api, "nemo_speech_asr_result_transcript_no_itn", None)
        if pre_itn is not None:
            raw_no_itn = pre_itn(handle, 0)
            if raw_no_itn is not None:
                text_no_itn = raw_no_itn.decode("utf-8", "replace")
        confidence = api.nemo_speech_asr_result_confidence(handle, 0)
        if want_words:
            collected = []
            for i in range(api.nemo_speech_asr_result_word_count(handle, 0)):
                raw_word = api.nemo_speech_asr_result_word_text(handle, 0, i)
                collected.append(
                    Word(
                        raw_word.decode("utf-8", "replace") if raw_word else "",
                        api.nemo_speech_asr_result_word_start_time(handle, 0, i) / 1000.0,
                        api.nemo_speech_asr_result_word_end_time(handle, 0, i) / 1000.0,
                    )
                )
            words = tuple(collected)
    return Hypothesis(
        text=text,
        is_final=bool(api.nemo_speech_asr_result_is_final(handle)),
        confidence=confidence,
        audio_processed=api.nemo_speech_asr_result_audio_processed(handle),
        words=words,
        text_no_itn=text_no_itn,
    )


# ------------------------------------------------------------------ recognizer


class PreparedEncoding:
    """A captured utterance encoding, decodable more than once.

    Owns host memory in the library, so it stays valid after the stream that
    produced it is closed. Release with close(), or use it as a context
    manager; __del__ is a backstop, not a plan.
    """

    def __init__(self, handle: C.c_void_p) -> None:
        self._handle = handle

    @property
    def frames(self) -> int:
        return lib().nemo_speech_asr_prepared_encoding_frames(self._handle)

    @property
    def size_bytes(self) -> int:
        return lib().nemo_speech_asr_prepared_encoding_size_bytes(self._handle)

    @property
    def handle(self) -> C.c_void_p:
        if not self._handle:
            raise AsrError("prepared encoding has been released")
        return self._handle

    def close(self) -> None:
        if getattr(self, "_handle", None):
            lib().nemo_speech_asr_prepared_encoding_destroy(self._handle)
            self._handle = None

    def __enter__(self) -> "PreparedEncoding":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


class LiveStream:
    """An open recognition stream fed incrementally.

    Unlike transcribe_capturing, which takes a complete recording, this keeps
    the stream open so audio can be pushed as it arrives and results collected
    as they appear. That is what a live session needs.

    The C ABI documents a stream as driven by a single caller thread, so every
    call here must be serialised onto one thread by the owner. LiveSession does
    that with a dedicated single-worker executor per session.
    """

    def __init__(self, handle: C.c_void_p, want_words: bool, capture: bool) -> None:
        self._handle = handle
        self._want_words = want_words
        self._capture = capture
        self.partial = ""

    def push(self, pcm16: bytes, sample_rate: int) -> None:
        """Buffer audio. Decoding happens in drain()."""
        count = len(pcm16) // 2
        if count <= 0:
            return
        samples = (c_float * count)()
        ints = C.cast(pcm16, POINTER(C.c_int16))
        for i in range(count):
            samples[i] = ints[i] / 32768.0
        _check(
            lib().nemo_speech_asr_stream_push_f32(self._handle, samples, count, sample_rate),
            "push audio",
        )

    def drain(self):
        """Advance decoding; return (finals, partial_changed).

        finals is a list of (Hypothesis, PreparedEncoding|None), oldest first.
        The running partial is on .partial. Follows the documented contract:
        drain finals, stop at the first interim, stop at NULL.
        """
        api = lib()
        finals = []
        partial_changed = False
        while True:
            handle = C.c_void_p()
            _check(api.nemo_speech_asr_stream_next(self._handle, byref(handle)), "next result")
            if not handle:
                return finals, partial_changed
            try:
                hypothesis = _read_result(handle, self._want_words)
            finally:
                api.nemo_speech_asr_result_destroy(handle)
            if hypothesis.is_final:
                finals.append((hypothesis, self._take() if self._capture else None))
                # A final clears the running partial: its text is now committed.
                if self.partial:
                    self.partial = ""
                    partial_changed = True
                continue
            text = hypothesis.text
            if text != self.partial:
                self.partial = text
                partial_changed = True
            return finals, partial_changed

    def finish(self):
        """No more audio. Flush the tail and drain the closing finals."""
        _check(lib().nemo_speech_asr_stream_finish(self._handle), "finish stream")
        finals, _ = self.drain()
        return finals

    def force_endpoint(self) -> None:
        """Close the current utterance now, keeping the stream open."""
        _check(
            lib().nemo_speech_asr_stream_force_endpoint(self._handle), "force endpoint"
        )

    def _take(self):
        handle = C.c_void_p()
        _check(
            lib().nemo_speech_asr_stream_take_prepared_encoding(self._handle, byref(handle)),
            "take prepared encoding",
        )
        return PreparedEncoding(handle) if handle else None

    def close(self) -> None:
        if getattr(self, "_handle", None):
            lib().nemo_speech_asr_stream_close(self._handle)
            self._handle = None

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


class Recognizer:
    """One loaded model.

    The C ABI documents the recognizer as thread-safe and each stream as driven
    by a single caller thread, so one Recognizer can back concurrent requests
    provided each request owns its own stream.
    """

    def __init__(
        self,
        model_path: str,
        gpu: int = 0,
        right_context: int = 3,
        endpointing: bool = False,
        legacy_first_chunk: bool = False,
        stop_history_eou_ms: int = 800,
        batching: bool = True,
        state_arena_slots: int = 0,
        itn_model_dir: str = "",
    ) -> None:
        api = lib()
        # Held on the instance so the pointers handed to create() stay valid for
        # as long as anyone might inspect them.
        self._backend = BackendConfig(size=C.sizeof(BackendConfig), gpu=gpu)
        self._model = ModelConfig(
            size=C.sizeof(ModelConfig), path=model_path.encode(), name=None
        )
        self._streaming = StreamingConfig(
            size=C.sizeof(StreamingConfig),
            chunk_size=0.16,
            ctc_left_padding=1.92,
            ctc_right_padding=1.92,
            rnnt_right_context=right_context,
            legacy_first_chunk_zero_pad=legacy_first_chunk,
        )
        self._endpointing = EndpointingConfig(
            size=C.sizeof(EndpointingConfig),
            enable=endpointing,
            vad_based=False,
            stop_history_eou_ms=stop_history_eou_ms,
        )
        self._batching = BatchingConfig(
            size=C.sizeof(BatchingConfig),
            enable=batching,
            max_batch_size=0,
            max_queue_delay_us=0,
            max_queue_depth=0,
            ingress_cohort_delay_us=0,
            state_arena_slots=state_arena_slots,
        )
        self._postproc = (
            PostprocConfig(size=C.sizeof(PostprocConfig), itn_model_dir=os.fsencode(itn_model_dir))
            if itn_model_dir else None
        )
        config = RecognizerConfig(
            size=C.sizeof(RecognizerConfig),
            backend=C.pointer(self._backend),
            model=C.pointer(self._model),
            streaming=C.pointer(self._streaming),
            decoder=None,
            vad=None,
            endpointing=C.pointer(self._endpointing),
            postproc=C.pointer(self._postproc) if self._postproc is not None else None,
            diar=None,
            batching=C.pointer(self._batching),
        )
        handle = C.c_void_p()
        _check(api.nemo_speech_asr_create(byref(config), byref(handle)), "create recognizer")
        self._handle = handle
        self.right_context = right_context
        self.legacy_first_chunk = legacy_first_chunk

    def close(self) -> None:
        if getattr(self, "_handle", None):
            lib().nemo_speech_asr_destroy(self._handle)
            self._handle = None

    def __enter__(self) -> "Recognizer":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def options(
        self,
        language: str,
        blank_penalty: float = -1.0,
        word_timestamps: bool = False,
        punctuation: bool = True,
        request_id: str = "",
        endpointing: Optional[bool] = None,
        endpointing_ms: int = 0,
    ) -> RecognitionOptions:
        """Build per-request options.

        `language` is not optional for a prompt-conditioned model: an empty tag
        resolves to the "auto" prompt slot, which is a different set of weights
        than the one a fine-tune was trained against.
        """
        options = lib().nemo_speech_asr_recognition_options_default()
        options.size = C.sizeof(RecognitionOptions)
        options.language_code = language.encode()
        options.request_id = request_id.encode() if request_id else None
        options.enable_word_time_offsets = word_timestamps
        options.enable_automatic_punctuation = punctuation
        options.blank_penalty = blank_penalty
        if endpointing is not None:
            options.enable_endpointing = 1 if endpointing else 0
        if endpointing_ms > 0:
            options.stop_history_eou_ms = int(endpointing_ms)
        return options

    def decode_prepared(
        self, prepared: PreparedEncoding, options: RecognitionOptions
    ) -> Hypothesis:
        """Decode a captured encoding again under different options.

        The encoder does not run. Each call builds a fresh prediction-network
        state, so repeated decodes of the same encoding cannot influence one
        another, and `prepared` is unchanged and still reusable afterwards.
        """
        api = lib()
        handle = C.c_void_p()
        _check(
            api.nemo_speech_asr_decode_prepared(
                self._handle, prepared.handle, byref(options), byref(handle)
            ),
            "decode prepared encoding",
        )
        if not handle:
            raise AsrError("decode_prepared returned no result")
        try:
            return _read_result(handle, bool(options.enable_word_time_offsets))
        finally:
            api.nemo_speech_asr_result_destroy(handle)

    def stream_utterances(
        self,
        samples: Sequence[float],
        sample_rate: int,
        options: RecognitionOptions,
        chunk_ms: int = 160,
        capture_encoding: bool = True,
    ):
        """Yield (Hypothesis, PreparedEncoding|None) per final, as each closes.

        This is the streaming shape: with endpointing enabled the recognizer
        publishes a final per utterance while the stream stays open, and each
        final's encoder frames are taken alongside it. A caller can therefore
        re-decode just the utterance that came back empty, mid-session, without
        re-encoding anything and without interrupting the audio that follows.

        The encodings are the caller's to close.
        """
        api = lib()
        want_words = bool(options.enable_word_time_offsets)
        buffer = samples if isinstance(samples, C.Array) else (c_float * len(samples))(*samples)

        stream = C.c_void_p()
        _check(
            api.nemo_speech_asr_streaming_recognize(self._handle, byref(options), byref(stream)),
            "open stream",
        )
        if capture_encoding:
            _check(
                api.nemo_speech_asr_stream_capture_encoding(stream, True),
                "enable encoding capture",
            )
        try:
            frame = max(1, sample_rate * chunk_ms // 1000)
            total = len(buffer)
            base = C.addressof(buffer)
            offset = 0
            while offset < total:
                count = min(frame, total - offset)
                view = C.cast(base + offset * C.sizeof(c_float), POINTER(c_float))
                _check(
                    api.nemo_speech_asr_stream_push_f32(stream, view, count, sample_rate),
                    "push audio",
                )
                offset += count
                for final in self._drain(stream, want_words):
                    yield final, (self._take(stream) if capture_encoding else None)
            _check(api.nemo_speech_asr_stream_finish(stream), "finish stream")
            for final in self._drain(stream, want_words):
                yield final, (self._take(stream) if capture_encoding else None)
        finally:
            api.nemo_speech_asr_stream_close(stream)

    @staticmethod
    def _take(stream: C.c_void_p) -> Optional["PreparedEncoding"]:
        handle = C.c_void_p()
        _check(
            lib().nemo_speech_asr_stream_take_prepared_encoding(stream, byref(handle)),
            "take prepared encoding",
        )
        return PreparedEncoding(handle) if handle else None

    def open_live(
        self, options: RecognitionOptions, capture_encoding: bool = True
    ) -> "LiveStream":
        """Open a stream fed incrementally, for a live session."""
        handle = C.c_void_p()
        _check(
            lib().nemo_speech_asr_streaming_recognize(
                self._handle, byref(options), byref(handle)),
            "open live stream",
        )
        if capture_encoding:
            _check(
                lib().nemo_speech_asr_stream_capture_encoding(handle, True),
                "enable encoding capture",
            )
        return LiveStream(handle, bool(options.enable_word_time_offsets), capture_encoding)

    def transcribe_buffered(
        self,
        samples: Sequence[float],
        sample_rate: int,
        options: RecognitionOptions,
        chunk_ms: int = 160,
    ) -> List[Hypothesis]:
        """Decode a complete recording. See transcribe_capturing to also keep
        the encoder output."""
        finals, _ = self.transcribe_capturing(
            samples, sample_rate, options, chunk_ms, capture_encoding=False)
        return finals

    def transcribe_capturing(
        self,
        samples: Sequence[float],
        sample_rate: int,
        options: RecognitionOptions,
        chunk_ms: int = 160,
        capture_encoding: bool = True,
    ) -> "Tuple[List[Hypothesis], Optional[PreparedEncoding]]":
        """Decode, optionally retaining the encoder output for re-decoding.

        Returns (finals, prepared). The encoding is returned rather than stored
        on the recognizer: one Recognizer backs concurrent requests, so instance
        state here would race between them.

        Decode a complete recording through the cache-aware streaming path.

        Deliberately not recognize_f32, which would route normal-length audio to
        the offline runner. Pushing the whole buffer through streaming_recognize
        keeps CacheStreamRunner and the configured rnnt_right_context.

        Returns every final hypothesis in order: one, unless endpointing is on.
        """
        api = lib()
        want_words = bool(options.enable_word_time_offsets)
        buffer = samples if isinstance(samples, C.Array) else (c_float * len(samples))(*samples)

        stream = C.c_void_p()
        _check(
            api.nemo_speech_asr_streaming_recognize(self._handle, byref(options), byref(stream)),
            "open stream",
        )
        if capture_encoding:
            # Must precede the first push: frames are retained as they are
            # produced, not reconstructed afterwards.
            _check(
                api.nemo_speech_asr_stream_capture_encoding(stream, True),
                "enable encoding capture",
            )
        prepared: Optional[PreparedEncoding] = None
        finals: List[Hypothesis] = []
        try:
            frame = max(1, sample_rate * chunk_ms // 1000)
            total = len(buffer)
            offset = 0
            base = C.addressof(buffer)
            while offset < total:
                count = min(frame, total - offset)
                view = C.cast(base + offset * C.sizeof(c_float), POINTER(c_float))
                _check(
                    api.nemo_speech_asr_stream_push_f32(stream, view, count, sample_rate),
                    "push audio",
                )
                offset += count
                finals.extend(self._drain(stream, want_words))
            _check(api.nemo_speech_asr_stream_finish(stream), "finish stream")
            finals.extend(self._drain(stream, want_words))
            if capture_encoding:
                handle = C.c_void_p()
                _check(
                    api.nemo_speech_asr_stream_take_prepared_encoding(stream, byref(handle)),
                    "take prepared encoding",
                )
                if handle:
                    prepared = PreparedEncoding(handle)
        finally:
            api.nemo_speech_asr_stream_close(stream)
        return finals, prepared

    @staticmethod
    def _drain(stream: C.c_void_p, want_words: bool) -> List[Hypothesis]:
        """Pull results until the library reports none available.

        Contract from recognizer.h: drain finals, then stop at the first interim
        or at NULL, because an interim is the last result until more audio is
        pushed.
        """
        api = lib()
        out: List[Hypothesis] = []
        while True:
            handle = C.c_void_p()
            _check(api.nemo_speech_asr_stream_next(stream, byref(handle)), "next result")
            if not handle:
                return out
            try:
                hypothesis = _read_result(handle, want_words)
            finally:
                api.nemo_speech_asr_result_destroy(handle)
            if not hypothesis.is_final:
                return out
            out.append(hypothesis)
