#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Builds the orchestrator image with CUDA_ARCH detected from the actual GPU,
# instead of asking for it by hand. A wrong guess here silently builds SASS
# for the wrong architecture and falls back to slow JIT-compiled PTX, or
# fails outright -- the one build arg worth automating rather than
# documenting a default for.
#
# Also WRITES the detected value into docker/.env. That's not re-introducing
# the thing this script exists to avoid -- the detection still only ever
# happens here, via nvidia-smi, never typed by a person -- it's so that a
# later `docker compose up` (which re-reads the compose file, CUDA_ARCH and
# all, even when it isn't rebuilding) finds the value this script already
# computed instead of failing on a required-but-unset variable.
#
#   ./docker/build.sh                 # detect, write .env, `docker compose build`
#   ./docker/build.sh --plain         # detect, write .env, plain `docker build`
#
# Either way, `docker compose up` afterward still needs
# `--env-file docker/.env` -- Compose's *implicit* .env lookup is relative to
# the current directory, not to -f's compose file, so without that flag it
# looks for ./.env and won't find the one this script wrote under docker/.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${HERE}/.." && pwd)"

if ! command -v nvidia-smi >/dev/null 2>&1; then
    echo "ERROR: nvidia-smi not found -- can't detect CUDA_ARCH automatically." >&2
    echo "       Pass it yourself: docker build --build-arg CUDA_ARCH=<e.g. 90 for Hopper> ..." >&2
    exit 1
fi

# First GPU only. compute_cap prints like "12.1" -- CMAKE_CUDA_ARCHITECTURES
# wants "121", no dot.
RAW_CAP="$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader | head -1 | tr -d '[:space:]')"
if [[ -z "${RAW_CAP}" ]]; then
    echo "ERROR: nvidia-smi returned no compute_cap -- is a GPU actually visible?" >&2
    exit 1
fi
CUDA_ARCH="${RAW_CAP//./}"
export CUDA_ARCH

GPU_NAME="$(nvidia-smi --query-gpu=name --format=csv,noheader | head -1)"
echo "Detected GPU: ${GPU_NAME} (compute_cap ${RAW_CAP} -> CUDA_ARCH=${CUDA_ARCH})"

cd "${REPO_DIR}"

# Idempotent: drop any existing CUDA_ARCH line (so re-running after a GPU
# swap updates it rather than appending a second, conflicting one) and
# append the freshly detected value. Everything else already in docker/.env
# (NEMOTRON_RC3_MODEL_PATH, etc.) is left untouched.
ENV_FILE="${HERE}/.env"
touch "${ENV_FILE}"
grep -v '^CUDA_ARCH=' "${ENV_FILE}" > "${ENV_FILE}.tmp" || true
mv "${ENV_FILE}.tmp" "${ENV_FILE}"
echo "CUDA_ARCH=${CUDA_ARCH}" >> "${ENV_FILE}"
echo "wrote CUDA_ARCH=${CUDA_ARCH} to ${ENV_FILE}"

if [[ "${1:-}" == "--plain" ]]; then
    exec docker build -f docker/Dockerfile --build-arg "CUDA_ARCH=${CUDA_ARCH}" \
        --build-arg "CUDA_VERSION=${CUDA_VERSION:-13.0.0}" \
        --build-arg "ENABLE_HINDI_PUNCTUATION=${ENABLE_HINDI_PUNCTUATION:-0}" \
        --build-context observability=../common \
        -t nemotron-orchestrator:latest .
fi

exec docker compose -f docker/docker-compose.yml --env-file docker/.env build
