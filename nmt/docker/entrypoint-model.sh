#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Runs the model server AND the translation service as PID 1's children, in
# that order -- the service is a client of the model, so starting it first
# just means its earliest requests fail against a socket that isn't
# listening yet. Same shape as asr/docker/entrypoint.sh: start the
# dependency, poll ITS readiness, only then start the dependent process,
# poll its readiness, then supervise both with `wait -n` and propagate
# whichever exits first.
#
# MODEL_KIND selects which model server to start -- set by the image
# (ENV MODEL_KIND=onnx or =vllm in the respective Dockerfile), never by the
# caller. The two kinds need genuinely different commands, env vars, and
# readiness checks (vLLM's own scripts/vllm-serve polls /v1/models for the
# served name and can take ~20 minutes to load 15 GB; the ONNX server
# answers /health in seconds) -- this script is the one place that
# difference is handled, so the supervision/signal-forwarding logic below
# only has to be written once.
set -euo pipefail

# Docker runs this script inside the chosen NMT image. From the deployment root,
# select translation.backend in config.yaml and run:
#   python3 deploy.py
#   python3 tests/test_translation.py --config config.yaml

MODEL_PORT="${MODEL_PORT:-8090}"
SERVICE_PORT="${TRANSLATE_SERVICE_PORT:-8100}"
MODEL_READY_TIMEOUT="${MODEL_READY_TIMEOUT:-1200}"   # vLLM: ~20 min for a 15 GB load, matching scripts/vllm-serve
SERVICE_READY_TIMEOUT="${SERVICE_READY_TIMEOUT:-30}"

log() { printf '%s  %s\n' "$(date -u +%H:%M:%S)" "$*"; }

pids=()
shutdown() {
    local status="${1:-0}"
    log "stopping"
    for pid in "${pids[@]:-}"; do
        kill -TERM "${pid}" 2>/dev/null || true
    done
    # A process stuck after a CUDA abort ignores TERM; do not wait on it forever.
    for _ in $(seq 1 20); do
        local alive=0
        for pid in "${pids[@]:-}"; do
            kill -0 "${pid}" 2>/dev/null && alive=1
        done
        [[ "${alive}" == 0 ]] && break
        sleep 0.5
    done
    for pid in "${pids[@]:-}"; do
        kill -KILL "${pid}" 2>/dev/null || true
    done
    wait 2>/dev/null || true
    exit "${status}"
}
trap 'shutdown 0' TERM INT

# CUDA MPS watchdog (docker-compose.mps.yml). When the stack's MPS daemon or server
# is replaced, every GPU process here loses the GPU but the container still looks
# healthy (spark-d341, 2026-12-29: all requests failed, RC3 hung in a CUDA abort).
# Exit instead, so the restart policy attaches to the new one. Only evidence stops
# the container: a new control pipe (new daemon), the same daemon listing another
# server, or a daemon silent for a minute. One slow or failed query does not.
mps_query() {  # the daemon's first server; fails when the daemon does not answer
    local out
    out="$(echo get_server_list | timeout 5 nvidia-cuda-mps-control 2>/dev/null)" || return 1
    printf '%s\n' "${out%%$'\n'*}"
}
mps_daemon() { stat -c '%i.%W' "${CUDA_MPS_PIPE_DIRECTORY}/control" 2>/dev/null || true; }
mps_wait() {
    for _ in $(seq 1 60); do
        mps_query >/dev/null && return 0
        sleep 1
    done
    return 1
}
mps_watch() {
    local server="$1" daemon="$2" now silent=0
    while sleep 10; do
        if [[ "$(mps_daemon)" != "${daemon}" ]]; then
            sleep 3
            if [[ "$(mps_daemon)" != "${daemon}" ]]; then
                log "MPS daemon replaced or gone; stopping the container"
                return 1
            fi
        fi
        if ! now="$(mps_query)"; then
            silent=$((silent + 1))
            if (( silent >= 6 )); then
                log "MPS daemon silent for a minute; stopping the container"
                return 1
            fi
            continue
        fi
        silent=0
        [[ "${now}" == "${server}" ]] && continue
        sleep 3
        now="$(mps_query)" || continue
        if [[ "${now}" != "${server}" ]]; then
            log "MPS server changed (${server} -> ${now:-none}); stopping the container"
            return 1
        fi
    done
}
# Started without MPS while it is configured (daemon still starting): join it once it answers.
mps_join_late() {
    while sleep 30; do
        if mps_query >/dev/null && sleep 3 && mps_query >/dev/null; then
            log "MPS daemon answers now; restarting to join it"
            return 1
        fi
    done
}

# Joined to the ASR stack's MPS daemon (nmt/docker/docker-compose.mps.yml).
MPS="off"
if [[ -n "${CUDA_MPS_PIPE_DIRECTORY:-}" ]]; then
    if mps_wait; then
        MPS="on"
    else
        log "WARNING: no MPS daemon answers at ${CUDA_MPS_PIPE_DIRECTORY}; running without MPS"
    fi
fi
log "MPS ${MPS}"

# --------------------------------------------------------------- model --

case "${MODEL_KIND:-}" in
    onnx)
        if [[ -z "${TRANSLATE_ONNX_MODEL_DIR:-}" || -z "${TRANSLATE_ONNX_TOKENIZER_DIR:-}" ]]; then
            echo "FATAL: TRANSLATE_ONNX_MODEL_DIR and TRANSLATE_ONNX_TOKENIZER_DIR must both be set." >&2
            echo "       Mount the model directories and point these at them, e.g.:" >&2
            echo "         -v /host/onnx_export:/models/onnx:ro -e TRANSLATE_ONNX_MODEL_DIR=/models/onnx" >&2
            exit 1
        fi
        for d in "${TRANSLATE_ONNX_MODEL_DIR}" "${TRANSLATE_ONNX_TOKENIZER_DIR}"; do
            if [[ ! -d "${d}" ]]; then
                echo "FATAL: ${d} does not exist inside the container -- check the volume mount." >&2
                exit 1
            fi
        done
        log "starting ONNX model server on ${MODEL_PORT}"
        PORT="${MODEL_PORT}" python3 -m indic_translate_stream.onnx_server.app &
        pids+=($!)
        READY_URL="http://127.0.0.1:${MODEL_PORT}/health"
        READY_CHECK() { curl -fsS -m 2 "${READY_URL}" 2>/dev/null | grep -q '"status":"ok"'; }
        export TRANSLATE_BACKEND_URL="http://127.0.0.1:${MODEL_PORT}"
        ;;
    ct2)
        if [[ -z "${TRANSLATE_CT2_MODEL_DIR:-}" || ! -d "${TRANSLATE_CT2_MODEL_DIR}" ]]; then
            echo "FATAL: TRANSLATE_CT2_MODEL_DIR ('${TRANSLATE_CT2_MODEL_DIR:-}') is not a directory inside the container." >&2
            echo "       Mount the converted CTranslate2 model, e.g.:" >&2
            echo "         -v /host/ct2_int8_v20:/models/ct2:ro -e TRANSLATE_CT2_MODEL_DIR=/models/ct2" >&2
            exit 1
        fi
        log "starting CTranslate2 model server on ${MODEL_PORT} (device=${TRANSLATE_CT2_DEVICE:-cpu})"
        PORT="${MODEL_PORT}" python3 -m indic_translate_stream.ct2_server.app &
        pids+=($!)
        READY_URL="http://127.0.0.1:${MODEL_PORT}/health"
        READY_CHECK() { curl -fsS -m 2 "${READY_URL}" 2>/dev/null | grep -q '"status":"ok"'; }
        export TRANSLATE_BACKEND_URL="http://127.0.0.1:${MODEL_PORT}"
        ;;
    vllm)
        if [[ -z "${TRANSLATE_MODEL_PATH:-}" ]]; then
            echo "FATAL: TRANSLATE_MODEL_PATH is not set." >&2
            echo "       Mount the bodhan-ai checkpoint directory and point this at it, e.g.:" >&2
            echo "         -v /host/bodhan-ai-translate:/models/vllm:ro -e TRANSLATE_MODEL_PATH=/models/vllm" >&2
            exit 1
        fi
        if [[ ! -d "${TRANSLATE_MODEL_PATH}" ]]; then
            echo "FATAL: ${TRANSLATE_MODEL_PATH} does not exist inside the container -- check the volume mount." >&2
            exit 1
        fi
        log "starting vLLM on ${MODEL_PORT} (loading ~15 GB, expect a couple of minutes)"
        export VLLM_USE_DEEP_GEMM="${VLLM_USE_DEEP_GEMM:-0}"
        SERVED_NAME="${TRANSLATE_BACKEND_MODEL:-indic-translate}"
        vllm serve "${TRANSLATE_MODEL_PATH}" \
            --served-model-name "${SERVED_NAME}" \
            --dtype bfloat16 \
            --max-model-len "${MAX_MODEL_LEN:-16384}" \
            --max-num-seqs "${MAX_NUM_SEQS:-32}" \
            --gpu-memory-utilization "${GPU_MEMORY_UTILIZATION:-0.70}" \
            --tensor-parallel-size "${TENSOR_PARALLEL_SIZE:-1}" \
            --trust-remote-code \
            --port "${MODEL_PORT}" &
        pids+=($!)
        READY_URL="http://127.0.0.1:${MODEL_PORT}/v1/models"
        # Require OUR served-model-name, same reason scripts/vllm-serve does:
        # a shared box's port could answer for an entirely different model.
        READY_CHECK() { curl -fsS -m 2 "${READY_URL}" 2>/dev/null | grep -q "\"${SERVED_NAME}\""; }
        export TRANSLATE_BACKEND_URL="http://127.0.0.1:${MODEL_PORT}/v1"
        ;;
    *)
        echo "FATAL: MODEL_KIND is '${MODEL_KIND:-<unset>}', expected 'onnx', 'ct2' or 'vllm'." >&2
        echo "       This is baked into the image (Dockerfile.onnx / .ct2 / .vllm) -- it should never be unset." >&2
        exit 1
        ;;
esac

log "waiting for the model server to answer ready (timeout ${MODEL_READY_TIMEOUT}s)"
for _ in $(seq 1 "${MODEL_READY_TIMEOUT}"); do
    if READY_CHECK; then
        log "model server ready"
        break
    fi
    if ! kill -0 "${pids[0]}" 2>/dev/null; then
        log "FATAL: the model server exited during startup"
        exit 1
    fi
    sleep 1
done
if ! READY_CHECK; then
    log "FATAL: the model server did not become ready within ${MODEL_READY_TIMEOUT}s"
    exit 1
fi

# ------------------------------------------------------------- service --

export TRANSLATE_BACKEND_KIND="${MODEL_KIND}"
export TRANSLATE_SERVICE_HOST="${TRANSLATE_SERVICE_HOST:-0.0.0.0}"
export TRANSLATE_SERVICE_PORT="${SERVICE_PORT}"

log "starting the translation service on ${SERVICE_PORT} (backend=${MODEL_KIND})"
python3 -m indic_translate_stream.service.app &
pids+=($!)

log "waiting for the translation service to answer /health"
for _ in $(seq 1 "${SERVICE_READY_TIMEOUT}"); do
    if curl -fsS -m 2 "http://127.0.0.1:${SERVICE_PORT}/health" >/dev/null 2>&1; then
        log "translation service ready"
        break
    fi
    if ! kill -0 "${pids[1]}" 2>/dev/null; then
        log "FATAL: the translation service exited during startup"
        exit 1
    fi
    sleep 1
done
if ! curl -fsS -m 2 "http://127.0.0.1:${SERVICE_PORT}/health" >/dev/null 2>&1; then
    log "FATAL: the translation service did not become ready within ${SERVICE_READY_TIMEOUT}s"
    exit 1
fi

log "both ready: ${MODEL_KIND} model server on ${MODEL_PORT} (internal), service on ${SERVICE_PORT}, MPS ${MPS}"
if [[ "${MPS}" == "on" ]]; then
    MPS_SERVER="$(mps_query || true)"
    MPS_DAEMON="$(mps_daemon)"
    if [[ -n "${MPS_SERVER}" && -n "${MPS_DAEMON}" ]]; then
        log "watching MPS server ${MPS_SERVER}"
        mps_watch "${MPS_SERVER}" "${MPS_DAEMON}" &
        pids+=($!)
    else
        log "WARNING: MPS is on but the daemon lists no server; not watching it"
    fi
elif [[ -n "${CUDA_MPS_PIPE_DIRECTORY:-}" ]]; then
    mps_join_late &
    pids+=($!)
fi

# Return as soon as EITHER exits -- a dead model server behind a live
# translation service answers /health "degraded" forever, which is much
# harder to notice than a container that stops.
status=0
wait -n || status=$?
log "a process exited (status ${status}); stopping the container"
shutdown "${status}"
