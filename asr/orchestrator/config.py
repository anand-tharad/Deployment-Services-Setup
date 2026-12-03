# SPDX-License-Identifier: Apache-2.0
"""Orchestrator configuration.

Precedence, lowest to highest: built-in defaults < environment < CLI flags.
Every field is settable as NEMOTRON_<UPPER_SNAKE>.

Deliberately separate from nemo-speech's own asr.* config tree: that tree
configures the engine, this one configures the retry policy and the service
around it. Keeping them apart is what stops deployment policy leaking into
scripts/deploy.py or into NeMo-Speech.cpp.
"""

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass, field, fields
from typing import Optional

ENV_PREFIX = "NEMOTRON_"


def _env(name: str, default):
    raw = os.environ.get(ENV_PREFIX + name.upper())
    if raw is None:
        return default
    if isinstance(default, bool):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(default, int) and not isinstance(default, bool):
        return int(raw)
    if isinstance(default, float):
        return float(raw)
    return raw


@dataclass
class Rc3Config:
    """Primary recognizer, loaded once in-process through the native SDK."""

    model_path: str = ""
    gpu: int = 0                       # -1 = CPU
    # Interaction mode, not inference path. "stream" decodes as audio arrives
    # and emits partials; "batch" buffers the turn and decodes once at the
    # boundary. Either way the cache-aware streaming encoder is used -- the
    # offline runner is never involved, because it ignores right context.
    mode: str = "stream"
    right_context: int = 3
    primary_blank_penalty: float = 0.0
    # 1.5 rather than 1.0 on evidence: over 530 in-domain validation clips,
    # penalty 1.5 produced text for all 5 clips the primary left empty, where
    # 1.0 recovered 4 and left one empty. The global WER cost of 1.5
    # (0.2217 vs 0.2047) never applies here, because the retry only ever runs
    # on clips that already produced nothing.
    retry_blank_penalty: float = 1.5
    # Pre-fix cache-aware stream startup. True reproduces transcripts measured
    # against a build without the upstream streaming-startup fix.
    legacy_first_chunk: bool = False
    # Concurrent SDK decodes. Each in-flight stream holds one cache-aware state
    # slot, and the arena THROWS when exhausted rather than queueing, so this
    # must stay at or below asr.batching.state_arena_slots.
    max_concurrency: int = 8
    state_arena_slots: int = 16
    timeout_s: float = 30.0


@dataclass
class Rc6Config:
    """Fallback recognizer: an independent nemo-speech serve process."""

    url: str = "ws://127.0.0.1:8082/v1/audio/transcriptions/realtime"
    api_key: str = ""
    # Same meaning as rc3.mode. RC6 can now be driven either way too; it was
    # previously batch-only, which forced it into the fallback slot.
    mode: str = "stream"
    enabled: bool = True
    blank_penalty: float = 0.0
    timeout_s: float = 30.0
    # Audio is replayed to RC6 as ordered PCM16 frames of this size.
    frame_ms: int = 160
    max_concurrency: int = 4
    # Circuit breaker: after this many consecutive failures, stop dialling RC6
    # for cooldown_s. Keeps a dead fallback from adding its timeout to every
    # empty-primary request.
    breaker_threshold: int = 5
    breaker_cooldown_s: float = 30.0


@dataclass
class PolicyConfig:
    """Retry and selection policy. The only place that decides anything."""

    # Which recognizer answers first.
    #
    # "rc6": the remote server at right context 6 is primary; on an empty
    #   result RC3 decodes locally at both penalties.
    # "rc3": the in-process recognizer is primary; on an empty result the
    #   local blank-penalty retry and RC6 race.
    #
    # Measured on 530 in-domain clips, the two are close on aggregate but
    # disagree by length: RC6 is worse below 5s (+0.0137 WER in 0-2s) and
    # better above it (-0.0100 in 5-10s), and 75% of those clips were under
    # 5s. Per clip RC6 lost 56 and won 48. Duration would be the better
    # discriminator, but it is unknown until a streaming turn has ended, so
    # the primary cannot be chosen on it.
    primary: str = "rc6"

    # Retry only fires when the primary transcript is empty. Non-empty primary
    # results are returned immediately and never second-guessed.
    retry_on_empty_only: bool = True
    # When BOTH fallbacks return text, which to prefer. An explicit, configured
    # choice: RNNT scores are not comparable across right contexts without
    # calibration, and "longer" is not a quality signal.
    #
    # rc3_bp1 on evidence, not taste. Over 530 in-domain validation clips the
    # primary came back empty 5 times; the local blank-penalty retry recovered
    # 4 of those and RC6 recovered 1 -- a clip the local retry also recovered,
    # so RC6 contributed no unique saves. RC6 remains wired up because five
    # clips is a thin basis for removing a branch, and it costs nothing on the
    # 99% of requests that never reach it.
    # Valid values depend on `primary`: with rc6 primary the fallbacks are
    # rc3_bp1 and rc3_bp0; with rc3 primary they are rc6 and rc3_bp1.
    prefer: str = "rc3_bp1"
    # Overall deadline for the fallback stage, independent of the per-branch
    # timeouts. Bounds worst-case request latency.
    fallback_deadline_s: float = 20.0


@dataclass
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = 8080
    # Rejects oversized uploads before they are decoded.
    max_upload_mb: int = 200
    language: str = "hi-IN"
    log_level: str = "INFO"
    # Emit one structured JSON line per request.
    json_logs: bool = True


@dataclass
class Config:
    rc3: Rc3Config = field(default_factory=Rc3Config)
    rc6: Rc6Config = field(default_factory=Rc6Config)
    policy: PolicyConfig = field(default_factory=PolicyConfig)
    server: ServerConfig = field(default_factory=ServerConfig)

    @classmethod
    def load(cls, argv: Optional[list] = None) -> "Config":
        try:
            import env_file
            env_file.load()
        except Exception:
            pass
        cfg = cls()
        # Environment first.
        for section_name in ("rc3", "rc6", "policy", "server"):
            section = getattr(cfg, section_name)
            for f in fields(section):
                setattr(
                    section,
                    f.name,
                    _env(section_name + "_" + f.name, getattr(section, f.name)),
                )
        # Then CLI, which wins.
        parser = argparse.ArgumentParser(description="Nemotron adaptive ASR orchestrator")
        parser.add_argument("--model", dest="model_path", help="RC3 ASR GGUF path")
        parser.add_argument("--gpu", type=int)
        parser.add_argument("--right-context", type=int)
        parser.add_argument("--primary-blank-penalty", type=float)
        parser.add_argument("--retry-blank-penalty", type=float)
        parser.add_argument("--legacy-first-chunk", action="store_true", default=None)
        parser.add_argument("--rc6-url")
        parser.add_argument("--no-rc6", action="store_true", default=None)
        parser.add_argument("--primary", choices=("rc6", "rc3"))
        parser.add_argument("--rc3-mode", choices=("stream", "batch"))
        parser.add_argument("--rc6-mode", choices=("stream", "batch"))
        parser.add_argument("--prefer", choices=("rc6", "rc3_bp1", "rc3_bp0"))
        parser.add_argument("--host")
        parser.add_argument("--port", type=int)
        parser.add_argument("--language")
        parser.add_argument("--log-level")
        args = parser.parse_args(argv)

        for attr, target, name in (
            ("model_path", cfg.rc3, "model_path"),
            ("gpu", cfg.rc3, "gpu"),
            ("right_context", cfg.rc3, "right_context"),
            ("primary_blank_penalty", cfg.rc3, "primary_blank_penalty"),
            ("retry_blank_penalty", cfg.rc3, "retry_blank_penalty"),
            ("legacy_first_chunk", cfg.rc3, "legacy_first_chunk"),
            ("rc6_url", cfg.rc6, "url"),
            ("primary", cfg.policy, "primary"),
            ("rc3_mode", cfg.rc3, "mode"),
            ("rc6_mode", cfg.rc6, "mode"),
            ("prefer", cfg.policy, "prefer"),
            ("host", cfg.server, "host"),
            ("port", cfg.server, "port"),
            ("language", cfg.server, "language"),
            ("log_level", cfg.server, "log_level"),
        ):
            value = getattr(args, attr, None)
            if value is not None:
                setattr(target, name, value)
        if getattr(args, "no_rc6", None):
            cfg.rc6.enabled = False

        cfg.validate()
        return cfg

    def validate(self) -> None:
        problems = []
        if not self.rc3.model_path:
            problems.append("rc3.model_path is required (--model or NEMOTRON_RC3_MODEL_PATH)")
        if not self.server.language:
            # Not cosmetic: an empty tag resolves to the "auto" prompt slot,
            # which for a fine-tuned model is a different set of weights.
            problems.append("server.language is required for a prompt-conditioned model")
        if self.rc3.max_concurrency > self.rc3.state_arena_slots:
            problems.append(
                "rc3.max_concurrency (%d) exceeds rc3.state_arena_slots (%d); the "
                "cache-aware state arena throws when exhausted instead of queueing"
                % (self.rc3.max_concurrency, self.rc3.state_arena_slots)
            )
        for name, mode in (("rc3", self.rc3.mode), ("rc6", self.rc6.mode)):
            if mode not in ("stream", "batch"):
                problems.append("%s.mode must be stream or batch" % name)
        if self.policy.primary not in ("rc6", "rc3"):
            problems.append("policy.primary must be rc6 or rc3")
        allowed = (("rc3_bp1", "rc3_bp0") if self.policy.primary == "rc6"
                   else ("rc6", "rc3_bp1"))
        if self.policy.prefer not in allowed:
            problems.append(
                "policy.prefer must be one of %s when policy.primary is %s"
                % (" or ".join(allowed), self.policy.primary))
        if self.policy.primary == "rc6" and not self.rc6.enabled:
            problems.append(
                "policy.primary is rc6 but rc6.enabled is false; nothing would "
                "answer first")
        if self.rc3.primary_blank_penalty < 0 or self.rc3.retry_blank_penalty < 0:
            problems.append(
                "blank penalties must be >= 0 here; negative is the SDK's "
                "inherit-the-configured-value sentinel, which is not meaningful "
                "for an explicit policy"
            )
        if problems:
            raise SystemExit("configuration errors:\n  - " + "\n  - ".join(problems))

    def describe(self) -> dict:
        """Effective configuration for the startup log. No secrets."""
        return {
            "rc3": {
                "model_path": self.rc3.model_path,
                "gpu": self.rc3.gpu,
                "right_context": self.rc3.right_context,
                "primary_blank_penalty": self.rc3.primary_blank_penalty,
                "retry_blank_penalty": self.rc3.retry_blank_penalty,
                "mode": self.rc3.mode,
                "legacy_first_chunk": self.rc3.legacy_first_chunk,
                "max_concurrency": self.rc3.max_concurrency,
            },
            "rc6": {
                "enabled": self.rc6.enabled,
                "mode": self.rc6.mode,
                "url": self.rc6.url,
                "api_key": "set" if self.rc6.api_key else "unset",
                "timeout_s": self.rc6.timeout_s,
                "max_concurrency": self.rc6.max_concurrency,
            },
            "policy": {
                "primary": self.policy.primary,
                "retry_on_empty_only": self.policy.retry_on_empty_only,
                "prefer": self.policy.prefer,
                "fallback_deadline_s": self.policy.fallback_deadline_s,
            },
            "server": {
                "host": self.server.host,
                "port": self.server.port,
                "language": self.server.language,
            },
        }
