# SPDX-License-Identifier: Apache-2.0
"""Configuration for both processes.

Precedence, lowest to highest: built-in defaults < translate.env < environment
< CLI flags. Every field is settable as ``TRANSLATE_<SECTION>_<FIELD>`` in
upper snake case, e.g. ``TRANSLATE_PARTIAL_MIN_TOKENS``.

Deliberately separate from the ASR deployment's ``NEMOTRON_*`` tree: that one
configures recognition policy, this one configures translation. Keeping them
apart is what stops translation settings leaking into the ASR service, which
this project is not allowed to modify.

Nothing here is a measured value on the target hardware. The defaults are
sized from the model repo's H100 benchmarks (TTFT p50 16 ms, sentence E2E p50
0.26 s at concurrency 1); a DGX Spark is memory-bandwidth bound and will be
slower, so the thresholds below are starting points to be re-measured with
scripts/bench_translate.py, not constants to trust.
"""

from __future__ import annotations

import argparse
import os
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from typing import Any, Optional

ENV_PREFIX = "TRANSLATE_"


def _env(section: str, name: str, default: Any) -> Any:
    raw = os.environ.get(f"{ENV_PREFIX}{section}_{name}".upper())
    if raw is None:
        return default
    raw = raw.strip()
    if isinstance(default, bool):
        return raw.lower() in ("1", "true", "yes", "on")
    if isinstance(default, int) and not isinstance(default, bool):
        return int(raw)
    if isinstance(default, float):
        return float(raw)
    return raw


def _from_env(cls, section: str):
    """Build a dataclass whose every field may be overridden from the env."""
    return cls(**{f.name: _env(section, f.name, f.default) for f in fields(cls)})


# --------------------------------------------------------------- backend ----


@dataclass
class BackendConfig:
    """How the translation service reaches the model.

    ``kind`` selects the implementation: "vllm" talks to a real server, "fake"
    is the deterministic in-process stub the functional tests run against, so
    the whole state machine is exercisable with no GPU.
    """

    kind: str = "vllm"
    url: str = "http://127.0.0.1:8090/v1"
    model: str = "indic-translate"
    api_key: str = "EMPTY"

    # Needed only by the "onnx" backend: that model's prompt format requires
    # the source language's FLORES tag explicitly (unlike bodhan-ai's chat
    # prompt, which infers the source and never needed this). Mirrors
    # language.source so the two don't drift silently -- BackendConfig has no
    # visibility into LanguageConfig otherwise.
    source_language: str = "hin_Deva"

    # A partial that takes longer than this is already stale: the speaker has
    # kept going and a newer hypothesis is queued behind it. Preview requests
    # cover one bounded window (partial.seal_at_chars), not the whole
    # transcript, so this does not have to grow with utterance length.
    partial_timeout_s: float = 10.0
    # The final is authoritative and worth waiting for, and how long it takes
    # scales with the output. Measured on the edgexpert GB10, against real
    # banked transcripts, while four streams were previewing on the same GPU:
    #
    #     330 prompt ->   333 out tokens    37 s
    #    1024 prompt ->  1010 out tokens   111 s
    #    2311 prompt ->  2361 out tokens   261 s
    #
    # That is ~9 tokens/s under contention, not the ~20 an idle box gives.
    # Contention is the normal case here -- previews run while the committed
    # translation generates -- so the budget is sized at the slow rate: 8192
    # tokens needs ~910 s, and this has to exceed that or the token cap is a
    # number that can never be spent, the request being killed first.
    #
    # Nothing real comes close. The longest clip in the 6168-file QA set is
    # 1257 characters and finishes in 37 s; this is headroom for a dictated
    # half-hour, not a target.
    final_timeout_s: float = 960.0
    connect_timeout_s: float = 5.0

    # 512 suits one preview window (seal_at_chars of source, measured at
    # 110-230 output tokens).
    max_new_tokens: int = 512
    # The committed translation covers a whole utterance, and an utterance
    # here has no fixed ceiling -- a medical conversation runs as long as it
    # runs. Measured English output per Hindi prompt token: 333/330, 1010/1024,
    # 2361/2311. The ratio is ~1.0 at every length tested, not the 0.8 an
    # earlier guess assumed, and that is what sizes this.
    #
    # At a ratio of 1.0 the output budget and the prompt are the same size, so
    # the pair is what has to fit --max-model-len (16384) -- 8192 is exactly
    # half, which is the largest self-consistent value at this context length.
    # Raising it means raising --max-model-len too, which costs KV cache per
    # sequence; validate() checks the pair rather than letting vLLM reject the
    # request at runtime with a 400.
    final_max_new_tokens: int = 8192

    # The served context window, which the two budgets above have to fit
    # inside. Not used to configure vLLM -- scripts/vllm-serve does that --
    # but declared here so validate() can catch a combination that vLLM would
    # refuse, instead of discovering it on the first long utterance.
    served_context_tokens: int = 16384
    temperature: float = 0.0
    top_p: float = 1.0
    seed: int = 0

    # In-flight requests against the backend across all sessions. vLLM batches
    # happily, but an unbounded queue turns a burst into head-of-line latency
    # for the finals that actually matter.
    max_concurrency: int = 16

    # Fake backend only: simulated per-request latency, for exercising the
    # out-of-order and timeout paths deterministically.
    fake_latency_ms: int = 0


# ---------------------------------------------------------------- partial ----


@dataclass
class PartialConfig:
    """When to spend an inference request on an in-progress hypothesis.

    Every one of these is a latency/cost tradeoff with no universally right
    answer, which is why none of them is hardcoded at the call site.
    """

    enabled: bool = True

    # Don't translate a one-word fragment: there is not enough source for the
    # English word order to be decidable, so the hypothesis churns and LA-2
    # commits nothing anyway.
    min_tokens: int = 5

    # Minimum gap between two partial submissions for one utterance. A rate
    # limit, deliberately NOT a quiet-period debounce: a quiet-period rule
    # ("translate once the source has been still for N ms") never fires while
    # someone is actually speaking, because continuous speech delivers a new
    # hypothesis every 200-300 ms. The first submission of an utterance is not
    # delayed by this at all.
    #
    # 300 ms is the measured sentence E2E p50 on a DGX Spark (GB10): TTFT p50
    # 147 ms, E2E p50 0.296 s at concurrency 1. Setting it below the time a
    # request actually takes just means the pump is always waiting on one.
    min_request_interval_ms: int = 300

    # ...but a genuinely short utterance (haan, nahin, "doctor") must not wait
    # for a threshold it will never reach. After this long with no new source,
    # whatever is there becomes eligible regardless of min_tokens.
    short_grace_ms: int = 400

    # One at a time per utterance by default: a second concurrent request on
    # the same utterance is nearly always about to be superseded.
    max_in_flight: int = 1

    # Abandon an in-flight partial as soon as a newer hypothesis exists.
    #
    # Off by default, which is the opposite of what it looks like it should be.
    # Cancellation does reach vLLM -- the closed response aborts the sequence --
    # but LA-2 needs two *completed* hypotheses before it can commit anything,
    # and a request that is always cancelled just short of finishing never
    # produces one. With requests at ~300 ms and speech delivering hypotheses
    # faster than that, cancel-on-supersede starves the agreement and the
    # committed prefix stays empty for the whole utterance.
    #
    # Turn it on when the GPU is contended and partial output matters less
    # than handing decode slots back. Endpoint still cancels in-flight
    # partials regardless: there the final wants the capacity and nothing
    # further will be published for that utterance anyway.
    cancel_superseded: bool = False

    # Backstop against an utterance that never ends, not a spend control:
    # min_request_interval_ms already bounds how often a request can be made,
    # and in practice the open window's own translation time bounds it
    # further (one request every few seconds).
    #
    # So this has to be sized in utterance *minutes*, and 64 was not: a
    # 150-second utterance exhausted it and the preview stalled with
    # request_budget_spent two thirds of the way through. At roughly one
    # request every three seconds, 600 covers about half an hour -- longer
    # than any conversation this is built for, which is the point of a
    # backstop.
    max_requests_per_utterance: int = 600

    # Largest span of source one preview request may cover. See
    # core/preview.py: the live preview translates only the tail that has not
    # been previewed yet, capped at this, so each request stays bounded
    # however long the utterance runs. Translating the whole growing
    # transcript instead is quadratic and times out past ~600 characters.
    #
    # 400 keeps a window inside roughly 5 s on a Spark (543 chars measured at
    # 7.6 s), which is a usable preview cadence. Larger windows read better --
    # more context per request, fewer joins -- at the cost of latency.
    preview_window_chars: int = 400

    # Hard ceiling on the *open window*, not on the transcript: the transcript
    # may run for minutes, and the committed translation still covers all of
    # it in one request. A window normally seals at seal_at_chars well before
    # this, so reaching it means something unusual -- an ASR hypothesis that
    # jumped, or seal_at_chars misconfigured above it.
    #
    # 600 is measured, not chosen. Translation time against source length on
    # a DGX Spark:
    #
    #     271 chars   3.9 s
    #     543 chars   7.6 s
    #    1087 chars  25.5 s
    #    2175 chars  25.0 s
    #
    # The partial budget is partial_timeout_s (10 s), so the cliff sits
    # between 543 and 1087 characters. Set above it and every partial request
    # is guaranteed to time out -- which is exactly what happened on a
    # 16-minute single-utterance file: the live translation froze at the last
    # successful request while the transcript kept growing.
    max_source_chars: int = 600

    # Stop translating partials for an utterance after this many consecutive
    # failures. Without it, a source that cannot be translated inside the
    # partial budget burns one full timeout after another for the rest of the
    # utterance, to no purpose.
    max_consecutive_failures: int = 3


# ------------------------------------------------------------------ final ----


@dataclass
class FinalConfig:
    """The authoritative path. Never assembled from partial output."""

    # Retry the final once on a backend error. A partial is disposable; a
    # final is the deliverable.
    retries: int = 1
    retry_backoff_s: float = 0.5


# -------------------------------------------------------------- language ----


@dataclass
class LanguageConfig:
    """Prompt-contract language selection.

    The prompt names only the TARGET language; the source is inferred by the
    model and is recorded here for logs and metrics only. See prompt.py.
    """

    target: str = "eng_Latn"
    source: str = "hin_Deva"
    # Numbers-only English ITN on final translations (english_itn.py), e.g. "two point
    # one" -> "2.1". Needs the grammar built into the ct2 image. TRANSLATE_LANGUAGE_ENGLISH_ITN.
    english_itn: bool = False
    english_itn_far: str = "/app/english_itn/english_itn.far"


# ----------------------------------------------------------- postprocess ----


@dataclass
class PostprocessConfig:
    """Two optional external services around the final translation.

    Disabled by default, same convention as every other optional external
    dependency in this stack (e.g. gateway.py's bodhan_enabled/hi_enabled) --
    only turn this on where the two services are actually deployed.
    """

    enabled: bool = False
    # Hindi ITN + punctuation, applied to the final ASR transcript before it
    # is translated. POST {"text": ...} -> {"final_text": ...}.
    itn_url: str = "http://127.0.0.1:5012/process"
    # Paraphrase/toxicity/overrides/normalization, applied to the backend's
    # raw translation after it comes back.
    # POST {"english": ..., "hindi": ...} -> {"output": ...}.
    post_translate_url: str = "http://127.0.0.1:5013/postprocess"
    timeout_s: float = 5.0


# --------------------------------------------------------------- service ----


@dataclass
class ServiceConfig:
    """The translation service: transcript events in, translation events out."""

    host: str = "127.0.0.1"
    port: int = 8100
    path: str = "/v1/translation"
    log_level: str = "INFO"
    json_logs: bool = False

    # Drop a session's state this long after it ends. Only metrics outlive it.
    session_ttl_s: float = 60.0


# ---------------------------------------------------------- orchestrator ----


@dataclass
class OrchestratorConfig:
    """The audio bridge: the only process the mic client talks to."""

    host: str = "127.0.0.1"
    port: int = 8200
    path: str = "/v1/realtime"
    log_level: str = "INFO"
    json_logs: bool = False

    # The existing ASR service, unmodified.
    asr_url: str = "ws://127.0.0.1:8080/v1/realtime"
    # Required: an empty language tag resolves to the ASR model's "auto"
    # prompt slot, which is not the hi-IN fine-tune.
    asr_language: str = "hi-IN"
    asr_sample_rate: int = 16000
    # False = the client owns turn boundaries via commit/close, which is the
    # ASR service's own default. True asks it for silence-based endpointing.
    asr_endpointing: bool = False
    asr_endpointing_ms: int = 800

    # How long to keep relaying after the client says close. The ASR's last
    # final arrives in this window, and the authoritative translation after
    # it; cutting the relay at close would drop exactly the events that
    # matter most.
    #
    # This has to outlast a whole-utterance translation, which is allowed up
    # to backend.final_timeout_s. At the old 15 s the bridge closed the socket
    # while the committed translation was still generating, and the client
    # received a final with translation: null -- the one event it most needed.
    # See validate() for the ordering this has to satisfy.
    drain_timeout_s: float = 1080.0

    translation_url: str = "ws://127.0.0.1:8100/v1/translation"
    # Keep forwarding audio and ASR events when translation is down. The ASR
    # half of the service must not fail because the GPU half did.
    degrade_without_translation: bool = True
    translation_connect_timeout_s: float = 5.0

    # Pass ASR events through to the client verbatim, so a client that points
    # at this port instead of the ASR port loses nothing.
    forward_asr_events: bool = True

    # What the client receives.
    #
    #   "events"    the ASR's events and the translation events, relayed as
    #               they arrive. A drop-in superset of the ASR port.
    #   "combined"  one object per update carrying both halves, so a client
    #               does not have to join the two streams itself.
    #   "both"      combined objects alongside the raw events, for debugging.
    #
    # Overridable per session with {"output": "combined"} in session.update.
    output_mode: str = "events"

    # How long a final transcript waits for its translation before being
    # delivered without one. Only applies in combined mode, where the two are
    # emitted as a single object and so cannot be sent independently.
    #
    # Must exceed backend.final_timeout_s, or this gives up first and the
    # object goes out with translation: null while the real translation is
    # still on its way.
    combined_final_timeout_s: float = 1020.0


# ------------------------------------------------------------------ root ----


@dataclass
class Config:
    model_path: str = ""
    backend: BackendConfig = field(default_factory=BackendConfig)
    partial: PartialConfig = field(default_factory=PartialConfig)
    final: FinalConfig = field(default_factory=FinalConfig)
    language: LanguageConfig = field(default_factory=LanguageConfig)
    postprocess: PostprocessConfig = field(default_factory=PostprocessConfig)
    service: ServiceConfig = field(default_factory=ServiceConfig)
    orchestrator: OrchestratorConfig = field(default_factory=OrchestratorConfig)

    @classmethod
    def load(
        cls,
        argv: Optional[list[str]] = None,
        *,
        section: str = "service",
        env_file: Optional[str] = None,
    ) -> "Config":
        from . import env_file as env_file_module

        env_file_module.load(env_file)
        config = cls(
            model_path=os.environ.get(ENV_PREFIX + "MODEL_PATH", ""),
            backend=_from_env(BackendConfig, "BACKEND"),
            partial=_from_env(PartialConfig, "PARTIAL"),
            final=_from_env(FinalConfig, "FINAL"),
            language=_from_env(LanguageConfig, "LANGUAGE"),
            postprocess=_from_env(PostprocessConfig, "POSTPROCESS"),
            service=_from_env(ServiceConfig, "SERVICE"),
            orchestrator=_from_env(OrchestratorConfig, "ORCHESTRATOR"),
        )
        if argv is not None:
            config.apply(cls.parser().parse_args(argv), section=section)
        config.validate()
        return config

    @staticmethod
    def parser() -> argparse.ArgumentParser:
        """Flags for the handful of things worth overriding per invocation."""
        p = argparse.ArgumentParser(add_help=True)
        p.add_argument("--host")
        p.add_argument("--port", type=int)
        p.add_argument("--backend-url")
        p.add_argument("--backend-model")
        p.add_argument("--backend-kind", choices=("vllm", "onnx", "ct2", "fake"))
        p.add_argument("--asr-url")
        p.add_argument("--translation-url")
        p.add_argument("--log-level")
        p.add_argument("--json-logs", action="store_true", default=None)
        p.add_argument("--no-partials", action="store_true", default=None)
        return p

    def apply(self, args: argparse.Namespace, *, section: str = "service") -> None:
        """Apply parsed flags. Which section --host/--port land in depends on
        the process, so the entry point says which one it is."""
        target = self.service if section == "service" else self.orchestrator
        if args.host:
            target.host = args.host
        if args.port:
            target.port = args.port
        if args.log_level:
            target.log_level = args.log_level
        if args.json_logs is not None:
            target.json_logs = args.json_logs
        if args.backend_url:
            self.backend.url = args.backend_url
        if args.backend_model:
            self.backend.model = args.backend_model
        if args.backend_kind:
            self.backend.kind = args.backend_kind
        if args.asr_url:
            self.orchestrator.asr_url = args.asr_url
        if args.translation_url:
            self.orchestrator.translation_url = args.translation_url
        if args.no_partials:
            self.partial.enabled = False

    def validate(self) -> None:
        problems = []
        if self.orchestrator.output_mode not in ("events", "combined", "both"):
            problems.append(
                "orchestrator.output_mode must be events, combined or both, "
                f"got {self.orchestrator.output_mode!r}"
            )
        if self.backend.kind not in ("vllm", "onnx", "ct2", "fake"):
            problems.append(f"backend.kind must be vllm, onnx, ct2 or fake, got {self.backend.kind!r}")
        if self.partial.min_tokens < 1:
            problems.append("partial.min_tokens must be >= 1")
        if self.partial.max_in_flight < 1:
            problems.append("partial.max_in_flight must be >= 1")
        if self.backend.max_concurrency < 1:
            problems.append("backend.max_concurrency must be >= 1")
        if self.backend.temperature != 0.0:
            # LA-2 asks whether two translations of overlapping sources agree.
            # Under sampling they disagree for reasons that have nothing to do
            # with the source having stabilised, so agreement stops measuring
            # anything.
            problems.append(
                "backend.temperature must be 0.0: LA-2 agreement is meaningless under sampling"
            )
        # The output budget has to fit the window it is served in, alongside
        # the prompt that produced it. vLLM rejects prompt + max_tokens over
        # --max-model-len outright with a 400, so catching it here is the
        # difference between a config error and a mystery at runtime on the one
        # long utterance that matters.
        #
        # The prompt is not a free variable: English output runs ~1.0 tokens
        # per Hindi prompt token (measured at 330, 1024 and 2311 prompt
        # tokens), so a request that actually needs the full output budget
        # arrived with a prompt about that size too. Checking the budget alone
        # against the context would pass a setting that cannot be served.
        output_to_prompt_ratio = 1.0
        implied_prompt = self.backend.final_max_new_tokens / output_to_prompt_ratio
        if implied_prompt + self.backend.final_max_new_tokens > self.backend.served_context_tokens:
            problems.append(
                f"backend.final_max_new_tokens ({self.backend.final_max_new_tokens}) "
                f"does not fit backend.served_context_tokens "
                f"({self.backend.served_context_tokens}): output runs ~1 token per "
                f"prompt token, so spending this budget implies an "
                f"~{implied_prompt:.0f}-token prompt and vLLM refuses the pair"
            )
        # A full-length generation has to be reachable inside the time it is
        # given, or the token budget is a number that can never be spent. The
        # rate is the contended one -- previews share the GPU with the
        # committed translation, so the idle-box rate would size this short.
        slowest_tokens_per_second = 9.0
        needed = self.backend.final_max_new_tokens / slowest_tokens_per_second
        if self.backend.final_timeout_s < needed:
            problems.append(
                f"backend.final_timeout_s ({self.backend.final_timeout_s}s) is "
                f"shorter than the ~{needed:.0f}s a full "
                f"{self.backend.final_max_new_tokens}-token generation needs at "
                "the measured ~9 tokens/s under concurrency; raise it or lower "
                "the token budget"
            )

        # Three timeouts in a chain, each of which can cut the one behind it
        # off. The committed translation is generated by the backend, held by
        # the combiner until it can be paired with its transcript, and
        # relayed by the bridge until it has drained -- so they have to be
        # ordered outward, or an inner stage's success is discarded by an
        # outer stage's deadline. This was not hypothetical: at drain 15 s
        # against a 34 s translation, the bridge closed the socket and the
        # client got a final with no translation in it.
        if self.orchestrator.combined_final_timeout_s <= self.backend.final_timeout_s:
            problems.append(
                "orchestrator.combined_final_timeout_s "
                f"({self.orchestrator.combined_final_timeout_s}) must exceed "
                f"backend.final_timeout_s ({self.backend.final_timeout_s}), or "
                "a combined final is delivered with no translation while the "
                "translation is still running"
            )
        if self.orchestrator.drain_timeout_s <= self.orchestrator.combined_final_timeout_s:
            problems.append(
                "orchestrator.drain_timeout_s "
                f"({self.orchestrator.drain_timeout_s}) must exceed "
                "orchestrator.combined_final_timeout_s "
                f"({self.orchestrator.combined_final_timeout_s}), or the bridge "
                "closes the socket before the committed translation can be sent"
            )

        if self.language.english_itn and not os.path.isfile(self.language.english_itn_far):
            problems.append(f"language.english_itn is on but {self.language.english_itn_far} does not exist")

        from .prompt import resolve_language

        try:
            resolve_language(self.language.target)
        except ValueError as error:
            problems.append(str(error))
        if problems:
            raise ValueError("invalid configuration:\n  - " + "\n  - ".join(problems))

    def describe(self) -> dict:
        def clean(value):
            if is_dataclass(value):
                return {k: clean(v) for k, v in asdict(value).items()}
            return value

        out = clean(self)
        out["backend"]["api_key"] = "***" if self.backend.api_key not in ("", "EMPTY") else "EMPTY"
        return out
