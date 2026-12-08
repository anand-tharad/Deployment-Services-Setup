#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Runs the whole ASR stack as PID 1's children: RC6 (a `nemo-speech serve`
# process, loopback-only inside this container) first, then the orchestrator,
# which loads RC3 in-process and dials RC6 over that loopback. Order matters
# bare-metal too -- start_orchestrator.sh's own comment: "RC6 should be up
# first, or the first few empty-primary requests trip the circuit breaker and
# skip the fallback until it closes."
#
# Ties both processes' fates together, the same way
# indic-translate-stream/docker/entrypoint.sh does for its two processes: if
# either exits, the container exits. A container that keeps running with RC6
# dead serves an orchestrator whose fallback silently never works -- far
# harder to notice than a container that stops.
#
# Docker runs this script inside the ASR image. From the deployment root:
#   python3 deploy.py
#   python3 tests/test_asr.py --config config.yaml --wav sample.wav
set -euo pipefail

ORCH_PORT="${NEMOTRON_SERVER_PORT:-8090}"
RC6_PORT="${NEMOTRON_RC6_PORT:-8082}"
READY_TIMEOUT="${READY_TIMEOUT:-120}"

log() { printf '%s  %s\n' "$(date -u +%H:%M:%S)" "$*"; }

if [[ -z "${NEMOTRON_RC3_MODEL_PATH:-}" ]]; then
    echo "FATAL: NEMOTRON_RC3_MODEL_PATH is not set." >&2
    echo "       Mount the model directory and point this at the GGUF inside it, e.g.:" >&2
    echo "         -v /host/models:/models:ro -e NEMOTRON_RC3_MODEL_PATH=/models/<file>.gguf" >&2
    exit 1
fi
if [[ ! -f "${NEMOTRON_RC3_MODEL_PATH}" ]]; then
    echo "FATAL: NEMOTRON_RC3_MODEL_PATH does not exist inside the container: ${NEMOTRON_RC3_MODEL_PATH}" >&2
    echo "       This almost always means the volume mount is missing or points at the wrong host path." >&2
    exit 1
fi
if [[ ! -f "${NEMO_SPEECH_ASR_LIB:-}" ]]; then
    echo "FATAL: NEMO_SPEECH_ASR_LIB does not exist: ${NEMO_SPEECH_ASR_LIB:-<unset>}" >&2
    echo "       The image is supposed to place this itself -- if it's missing, the build produced the wrong artifact." >&2
    exit 1
fi
if [[ ! -x "${NEMO_SPEECH_CLI:-}" ]]; then
    echo "FATAL: NEMO_SPEECH_CLI does not exist or is not executable: ${NEMO_SPEECH_CLI:-<unset>}" >&2
    exit 1
fi

pids=()
shutdown() {
    local status="${1:-0}"
    log "stopping"
    for pid in "${pids[@]:-}"; do
        kill -TERM "${pid}" 2>/dev/null || true
    done
    wait 2>/dev/null || true
    exit "${status}"
}
trap 'shutdown 0' TERM INT

itn_args=()
if [[ -n "${NEMOTRON_ITN_MODEL_DIR:-}" ]]; then
    if [[ ! -d "${NEMOTRON_ITN_MODEL_DIR}" ]]; then
        log "FATAL: ITN grammar directory does not exist: ${NEMOTRON_ITN_MODEL_DIR}"
        exit 1
    fi
    itn_args+=( "--asr.postproc.itn_model_dir=${NEMOTRON_ITN_MODEL_DIR}" )
fi

log "starting RC6 on ${RC6_PORT} (right_context=6, model=${NEMOTRON_RC3_MODEL_PATH})"
NEMO_SPEECH_ITN_LOG_SOURCE=rc6 "${NEMO_SPEECH_CLI}" serve \
    --asr.model.path="${NEMOTRON_RC3_MODEL_PATH}" \
    --asr.backend.gpu=0 \
    --asr.batching.enabled=true \
    --asr.decoder.blank_penalty=0.0 \
    --asr.endpointing.enable=false \
    --asr.streaming.rnnt_right_context=6 \
    "${itn_args[@]}" \
    --http.host=127.0.0.1 \
    --http.port="${RC6_PORT}" &
pids+=($!)

log "waiting for RC6 to answer /ready"
for _ in $(seq 1 "${READY_TIMEOUT}"); do
    if curl -fsS -m 2 "http://127.0.0.1:${RC6_PORT}/ready" >/dev/null 2>&1; then
        log "RC6 ready"
        break
    fi
    if ! kill -0 "${pids[0]}" 2>/dev/null; then
        log "FATAL: RC6 exited during startup"
        exit 1
    fi
    sleep 1
done
if ! curl -fsS -m 2 "http://127.0.0.1:${RC6_PORT}/ready" >/dev/null 2>&1; then
    log "FATAL: RC6 did not become ready within ${READY_TIMEOUT}s"
    exit 1
fi

# The orchestrator reaches RC6 over this container's own loopback now -- RC6
# is no longer an out-of-container dependency, so this is NOT
# host.docker.internal the way an earlier version of this image had it.
export NEMOTRON_RC6_URL="${NEMOTRON_RC6_URL:-ws://127.0.0.1:${RC6_PORT}/v1/audio/transcriptions/realtime}"

log "starting orchestrator on ${ORCH_PORT} (language ${NEMOTRON_SERVER_LANGUAGE:-hi-IN})"
cd /app/orchestrator
NEMO_SPEECH_ITN_LOG_SOURCE=rc3 python3 app.py &
pids+=($!)

log "waiting for the orchestrator to answer /ready"
for _ in $(seq 1 "${READY_TIMEOUT}"); do
    if curl -fsS -m 2 "http://127.0.0.1:${ORCH_PORT}/ready" >/dev/null 2>&1; then
        log "orchestrator ready"
        break
    fi
    if ! kill -0 "${pids[1]}" 2>/dev/null; then
        log "FATAL: the orchestrator exited during startup"
        exit 1
    fi
    sleep 1
done
if ! curl -fsS -m 2 "http://127.0.0.1:${ORCH_PORT}/ready" >/dev/null 2>&1; then
    log "FATAL: the orchestrator did not become ready within ${READY_TIMEOUT}s"
    exit 1
fi

log "both ready: RC6 on ${RC6_PORT} (internal), orchestrator on ${ORCH_PORT}"

# Return as soon as EITHER exits. `|| status=$?`, not a bare `wait -n`: under
# `set -e` a non-zero return would otherwise terminate the script before the
# status is read, and the container would exit silently on exactly the crash
# this is meant to report.
status=0
wait -n || status=$?
log "a process exited (status ${status}); stopping the container"
shutdown "${status}"
