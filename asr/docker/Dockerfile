# SPDX-License-Identifier: Apache-2.0
#
# The whole ASR stack this project manages, containerized: RC6 (a
# `nemo-speech serve` process) AND the orchestrator (which loads RC3
# in-process and dials RC6) both run in THIS one container -- not split
# across host and container the way an earlier version of this file had it.
# docker/entrypoint.sh starts and supervises both.
#
#   ./docker/build.sh                      # auto-detects CUDA_ARCH, builds
#   docker run --rm --gpus all -p 8090:8090 \
#       -v /home/user1/ASR/anand/exp/models:/models:ro \
#       -e NEMOTRON_RC3_MODEL_PATH=/models/from-spark-finetune_hi/new-2-q8_0.gguf \
#       nemotron-orchestrator:latest
#
# Then: curl http://127.0.0.1:8090/ready
#
# ---------------------------------------------------------------------------
# Why this one DOES need a GPU reservation, unlike indic-translate-stream's
# ---------------------------------------------------------------------------
#
# indic-translate-stream/docker/Dockerfile argues at length for keeping the
# model server out of its container: that service is a pure HTTP client of
# vLLM/ONNX, imports no CUDA-anything, and restarts in under a second. This
# image is the one case that argument doesn't apply to: RC3 loads
# in-process through nemo-speech's C ABI (orchestrator/nemo_sdk.py is a
# ctypes binding directly onto libnemo_speech_asr_c.so) -- the orchestrator
# process and that model inference share one address space and cannot be
# split the way a model server behind an HTTP boundary can. RC6 is a
# genuinely separate process, but it is now started and supervised by THIS
# image too, per the ask to have one container manage the entire ASR stack
# rather than splitting it across the host and the container.
#
# Still NOT in here: the model weights (mounted as a volume -- see below),
# and the CUDA *driver* (libcuda.so.1 -- injected by the NVIDIA Container
# Toolkit at `docker run --gpus` time, never baked into an image; the same
# rule NeMo-Speech.cpp's own docker/Dockerfile follows).
#
# ---------------------------------------------------------------------------
# What runs inside
# ---------------------------------------------------------------------------
#
#   :8090  the orchestrator's public API -- /v1/realtime (streaming) and
#          /ready, /health. Published.
#   :8082  RC6. Loopback-only INSIDE the container (nemo_speech_multi.yaml's
#          own reasoning still applies: it carries no authentication) --
#          not published, not reachable from outside this container at all.
#
# Built from https://github.com/anand-tharad/NeMo-Speech.cpp, branch
# feat/per-request-blank-penalty -- confirmed on edgexpert-d029 this session
# to be the exact branch the box's own live build is already on (origin,
# clean checkout, no local diffs). Pass --build-arg NEMO_SPEECH_REF=<other-ref>
# to build a different commit/branch/tag without editing this file.

ARG CUDA_VERSION=13.0.0
ARG UBUNTU_VERSION=24.04

############################################################################
# Stage 1: builder -- compiles nemo-speech's cuda-server preset from source.
############################################################################
FROM nvcr.io/nvidia/cuda:${CUDA_VERSION}-devel-ubuntu${UBUNTU_VERSION} AS builder

ARG NEMO_SPEECH_REPO=https://github.com/anand-tharad/NeMo-Speech.cpp.git
ARG NEMO_SPEECH_REF=feat/per-request-blank-penalty
# No default on purpose: a wrong guess here builds SASS for the wrong GPU and
# falls back to slow JIT-compiled PTX (or fails outright), silently. Always
# pass this explicitly -- docker/build.sh detects it from the actual device
# (`nvidia-smi --query-gpu=compute_cap`) rather than asking for it by hand;
# `docker build` directly requires `--build-arg CUDA_ARCH=...`.
ARG CUDA_ARCH

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential cmake ninja-build git pkg-config \
        libsentencepiece-dev ca-certificates gcc-12 g++-12 perl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build
RUN git clone --branch "${NEMO_SPEECH_REF}" --depth 1 \
        "${NEMO_SPEECH_REPO}" nemo-speech
WORKDIR /build/nemo-speech

# Only the submodules the cuda-server preset actually needs: llama.cpp is
# required unconditionally (it also provides ggml), cpp-httplib for the HTTP
# server cuda-server turns on. Not proto/riva-common (gRPC is OFF in this
# preset) or the TTS-language submodules (TTS is built but unused here --
# only the ASR C ABI is loaded by the orchestrator).
RUN git submodule update --init llama.cpp third_party/cpp-httplib

RUN STATIC=1 CC=gcc-12 CXX=g++-12 scripts/build_itn_deps.sh
RUN bash scripts/build_sentencepiece_static.sh

# Local source overrides, same paths as the nemo-speech tree (docker/nemo-overlay.md).
COPY docker/nemo-overlay/ /build/nemo-speech/

# Only pass -DCMAKE_CUDA_ARCHITECTURES when CUDA_ARCH was actually given --
# passing it as an empty string would override ggml's own "portable default"
# fallback with nothing, which is worse than not passing the flag at all.
RUN if [ -n "${CUDA_ARCH}" ]; then \
        scripts/configure.sh cuda-server -DNEMO_SPEECH_WITH_NORM=ON -DCMAKE_CUDA_ARCHITECTURES="${CUDA_ARCH}"; \
    else \
        scripts/configure.sh cuda-server -DNEMO_SPEECH_WITH_NORM=ON; \
    fi \
    && cmake --build --preset cuda-server -j"$(nproc)"

############################################################################
# Stage 2: runtime -- the orchestrator's own Python process plus the one
# compiled artifact it needs, nothing else from the build tree.
############################################################################
FROM nvcr.io/nvidia/cuda:${CUDA_VERSION}-runtime-ubuntu${UBUNTU_VERSION} AS runtime

# Same Ubuntu base as the builder stage, not python:3.12-slim (Debian) --
# the compiled .so was linked against this base's CUDA runtime libraries
# (libcudart etc., which ARE in the -runtime image, unlike libcuda.so.1
# itself) and a different libc/libstdc++ underneath it risks an ABI mismatch
# that only shows up at dlopen() time.
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-pip curl ca-certificates libsentencepiece-dev libgomp1 libstdc++6 \
    && rm -rf /var/lib/apt/lists/*
# The orchestrator's own dependencies -- fastapi/uvicorn/websockets/
# python-multipart. No torch, no NeMo Python stack: the GPU work happens
# inside libnemo_speech_asr_c.so, reached through ctypes
# (orchestrator/nemo_sdk.py), not through a Python ML framework.
COPY orchestrator/requirements.txt /tmp/requirements.txt
RUN pip3 install --no-cache-dir --break-system-packages -r /tmp/requirements.txt

ARG ENABLE_HINDI_PUNCTUATION=0
RUN if [ "${ENABLE_HINDI_PUNCTUATION}" = "1" ]; then \
        pip3 install --no-cache-dir --break-system-packages --only-binary=:all: \
            onnxruntime-gpu==1.32.0 numpy tokenizers==0.23.3 \
            nvidia-cudnn-cu13==9.26.0.51 nvidia-cublas==13.4.1.3 nvidia-cuda-runtime==13.2.86; \
    fi

WORKDIR /app
RUN mkdir -p /app/lib /app/orchestrator

# The compiled library (RC3, loaded in-process by the orchestrator) AND the
# CLI binary (RC6, launched as `nemo-speech serve` by docker/entrypoint.sh)
# -- not the rest of the build tree (headers, object files, the other CLI
# subcommands this image never uses).
COPY --from=builder /build/nemo-speech/build/cuda-server/bin/ /app/lib/
# Only what orchestrator/app.py actually imports, transitively (checked, not
# guessed): app -> audio, config, live_session, pipeline; pipeline ->
# nemo_sdk, audio, rc6_client; live_session -> engines, rc6_client. Not
# benchmark.py / live_eval.py / the *_client.py or test_*.py scripts -- those
# are dev tooling the running service never imports.
COPY orchestrator/app.py orchestrator/audio.py orchestrator/config.py \
     orchestrator/hindi_punctuation.py \
     orchestrator/live_session.py orchestrator/pipeline.py \
     orchestrator/nemo_sdk.py orchestrator/rc6_client.py orchestrator/engines.py \
     /app/orchestrator/
# Shared log format and daily files (common/dss_logging.py).
COPY --from=observability dss_logging.py /app/orchestrator/dss_logging.py

COPY docker/entrypoint.sh /app/docker-entrypoint.sh

RUN if ! id -u 1000 >/dev/null 2>&1; then \
        useradd --uid 1000 --create-home --shell /bin/bash orchestrator; \
    fi \
    && mkdir -p /app/logs /models \
    && chown -R 1000:1000 /app /models \
    && chmod +x /app/docker-entrypoint.sh /app/lib/nemo-speech

# NEMO_SPEECH_ASR_LIB/NEMO_SPEECH_CLI point at the artifacts this image
# itself placed -- overridable, but there is normally no reason to.
# NEMOTRON_RC3_MODEL_PATH has NO default: it must point into the /models
# volume (see docker run above), the same way indic-translate-stream's own
# Dockerfile leaves model paths for the caller to supply rather than baking
# one in. NEMOTRON_RC6_URL has no default here either -- entrypoint.sh sets
# it to RC6's own loopback address once RC6 is actually up, since RC6 now
# lives inside this same container rather than being reached externally.
ENV NEMO_SPEECH_ASR_LIB=/app/lib/libnemo_speech_asr_c.so \
    NEMO_SPEECH_CLI=/app/lib/nemo-speech \
    NEMOTRON_SERVER_PORT=8090 \
    NEMOTRON_RC6_PORT=8082 \
    NEMOTRON_SERVER_LANGUAGE=hi-IN \
    PYTHONUNBUFFERED=1

USER 1000:1000

EXPOSE 8090
# :8082 (RC6) is intentionally NOT exposed -- loopback-only inside this
# container, same reasoning nemo_speech_multi.yaml gives on bare metal: it
# carries no authentication.

# /ready, not /health -- the same endpoint start_orchestrator.sh itself polls
# on bare metal. start-period is long: both RC6's and RC3's encoder graphs
# warm up on first load, and this is the orchestrator's own port, which only
# becomes ready after entrypoint.sh has already brought RC6 up first.
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${NEMOTRON_SERVER_PORT}/ready" || exit 1

ENTRYPOINT ["/app/docker-entrypoint.sh"]
