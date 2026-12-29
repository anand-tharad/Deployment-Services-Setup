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

# The stack's GPU processes share one daemon, so their kernels run together instead
# of taking turns. Without a daemon at the pipe directory CUDA silently runs without
# MPS, so wait for it (it may be restarting too), then say so.
MPS="off"
if [[ -n "${CUDA_MPS_PIPE_DIRECTORY:-}" ]]; then
    if mps_wait; then
        MPS="on"
    else
        log "WARNING: no MPS daemon answers at ${CUDA_MPS_PIPE_DIRECTORY}; GPU processes will take turns"
    fi
fi
export NEMOTRON_MPS="${MPS}"
log "MPS ${MPS}"

itn_args=()
if [[ -n "${NEMOTRON_ITN_MODEL_DIR:-}" ]]; then
    if [[ ! -d "${NEMOTRON_ITN_MODEL_DIR}" ]]; then
        log "FATAL: ITN grammar directory does not exist: ${NEMOTRON_ITN_MODEL_DIR}"
        exit 1
    fi
    # ITN runs on the postproc workers, each borrowing one of the pooled normalizers.
    # One per stream an instance serves, so no stream's ITN waits for another's.
    itn_workers="${NEMOTRON_ITN_WORKERS:-3}"
    export NEMO_SPEECH_ITN_INSTANCES="${itn_workers}"
    # A per-language root loads its grammar on the first final (all pooled copies at
    # once: ~2.5 s for 10). Pointing at the server language's dir loads it at startup.
    itn_dir="${NEMOTRON_ITN_MODEL_DIR}"
    # Grammar variant that leaves spoken decimals as words (translation reads them).
    if [[ "${NEMOTRON_ITN_KEEP_DECIMAL_WORDS:-0}" == "1" ]]; then
        itn_dir="${NEMOTRON_ITN_MODEL_DIR}/keep_decimal_words"
        if [[ ! -d "${itn_dir}" ]]; then
            log "FATAL: NEMOTRON_ITN_KEEP_DECIMAL_WORDS=1 but ${itn_dir} does not exist"
            exit 1
        fi
        log "ITN: spoken decimals kept as words (${itn_dir})"
    fi
    lang_dir="${itn_dir}/${NEMOTRON_SERVER_LANGUAGE%%-*}"
    if [[ ! -f "${itn_dir}/tokenize_and_classify.far" && -f "${lang_dir}/tokenize_and_classify.far" ]]; then
        itn_dir="${lang_dir}"
    fi
    itn_args+=( "--asr.postproc.itn_model_dir=${itn_dir}"
                "--asr.postproc.cpu_workers=${itn_workers}" )
fi

log "starting RC6 on ${RC6_PORT} (right_context=6, model=${NEMOTRON_RC3_MODEL_PATH})"
# Every realtime ASR stream holds one HTTP worker for its whole life, so the
# worker count is the number of concurrent streams RC6 accepts; the next one
# waits in the handshake until the orchestrator gives up (10 s). The default
# is 4. It must be set as --http.threads: once any --http.* option is given,
# the plain --threads flag is silently ignored (verified on spark-d341,
# 2026-12-10: --threads=10 still capped at 4, --http.threads=10 accepted 10).
#
# Batching is OFF: with it on, concurrent streams change each other's
# transcripts, opening words included. Verified on spark-d341, 2026-12-10:
# the same clip streamed 2/4/8 times at once came back as "नई पश्चिमी नाने ..."
# instead of "नई बस नींद ..." in most copies with batching, and identical and
# correct in 8/8 without. Unbatched, 10 concurrent 32.7 s streams still finish
# in real time on the GB10, so batching buys nothing here.
#
# Several RC6 instances (NEMOTRON_RC6_INSTANCES, on consecutive ports from
# RC6_PORT): one nemo-speech process decodes its streams one after another, so
# streams-per-process sets the latency, not GPU load. Measured on spark-d341
# (GB10), 2026-12-10, final p95 after audio end: 10 streams on 1 process 0.11 s,
# 20 on 1 process 1.59 s, 20 over 2 processes 0.22 s, 30 over 2 processes 0.34 s.
# With MPS, 2026-12-18, 60 sessions: p95 1.28 s on 2 processes, 0.80 s on 3, same
# transcripts. The orchestrator sends each stream to the least-loaded instance.
RC6_INSTANCES="${NEMOTRON_RC6_INSTANCES:-3}"
# Streams one RC6 process can hold: its encoder keeps each stream's cache in a
# GPU arena of this many rows, reserved at startup. The engine default, 16, made
# the 17th concurrent stream on a process fail with "state arena is full" (the
# orchestrator saw a dropped socket): spark-d341, 2026-12-29, 2 RC6 dropped 14 of
# 720 streams at 40 sessions, 3 RC6 dropped 10 at 60. 64 holds the whole gateway
# cap on one process, with room for batch requests.
RC6_STATE_SLOTS="${NEMOTRON_RC6_STATE_SLOTS:-64}"
rc6_urls=()
for i in $(seq 0 $((RC6_INSTANCES - 1))); do
    port=$((RC6_PORT + i))
    log "starting RC6 instance $((i + 1))/${RC6_INSTANCES} on ${port}"
    # Partials get ITN too (incremental, see docker/nemo-overlay.md); finals reuse its cache.
    NEMO_SPEECH_ITN_PARTIALS="${NEMOTRON_ITN_PARTIALS:-1}" NEMO_SPEECH_ITN_LOG_SOURCE=rc6 \
        "${NEMO_SPEECH_CLI}" serve \
        --asr.model.path="${NEMOTRON_RC3_MODEL_PATH}" \
        --asr.backend.gpu=0 \
        --asr.batching.enabled="${NEMOTRON_RC6_BATCHING:-false}" \
        --asr.batching.state_arena_slots="${RC6_STATE_SLOTS}" \
        --asr.decoder.blank_penalty=0.0 \
        --asr.endpointing.enable=false \
        --asr.streaming.rnnt_right_context=6 \
        "${itn_args[@]}" \
        --http.threads="${NEMOTRON_RC6_THREADS:-100}" \
        --http.host=127.0.0.1 \
        --http.port="${port}" &
    pids+=($!)
    rc6_urls+=("ws://127.0.0.1:${port}/v1/audio/transcriptions/realtime")
done

for i in $(seq 0 $((RC6_INSTANCES - 1))); do
    port=$((RC6_PORT + i))
    log "waiting for RC6 on ${port} to answer /ready"
    for _ in $(seq 1 "${READY_TIMEOUT}"); do
        if curl -fsS -m 2 "http://127.0.0.1:${port}/ready" >/dev/null 2>&1; then
            log "RC6 on ${port} ready"
            break
        fi
        if ! kill -0 "${pids[$i]}" 2>/dev/null; then
            log "FATAL: RC6 on ${port} exited during startup"
            exit 1
        fi
        sleep 1
    done
    if ! curl -fsS -m 2 "http://127.0.0.1:${port}/ready" >/dev/null 2>&1; then
        log "FATAL: RC6 on ${port} did not become ready within ${READY_TIMEOUT}s"
        exit 1
    fi
done

# The orchestrator reaches RC6 over this container's own loopback now -- RC6
# is no longer an out-of-container dependency, so this is NOT
# host.docker.internal the way an earlier version of this image had it.
# Comma-separated: one URL per instance.
default_rc6_url=$(IFS=,; echo "${rc6_urls[*]}")
export NEMOTRON_RC6_URL="${NEMOTRON_RC6_URL:-${default_rc6_url}}"

log "starting orchestrator on ${ORCH_PORT} (language ${NEMOTRON_SERVER_LANGUAGE:-hi-IN})"
cd /app/orchestrator
NEMO_SPEECH_ITN_LOG_SOURCE=rc3 python3 app.py &
orch_pid=$!
pids+=("${orch_pid}")

log "waiting for the orchestrator to answer /ready"
for _ in $(seq 1 "${READY_TIMEOUT}"); do
    if curl -fsS -m 2 "http://127.0.0.1:${ORCH_PORT}/ready" >/dev/null 2>&1; then
        log "orchestrator ready"
        break
    fi
    if ! kill -0 "${orch_pid}" 2>/dev/null; then
        log "FATAL: the orchestrator exited during startup"
        exit 1
    fi
    sleep 1
done
if ! curl -fsS -m 2 "http://127.0.0.1:${ORCH_PORT}/ready" >/dev/null 2>&1; then
    log "FATAL: the orchestrator did not become ready within ${READY_TIMEOUT}s"
    exit 1
fi

log "all ready: ${RC6_INSTANCES} RC6 instance(s) from ${RC6_PORT} (internal), orchestrator on ${ORCH_PORT}, MPS ${MPS}"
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

# Return as soon as EITHER exits. `|| status=$?`, not a bare `wait -n`: under
# `set -e` a non-zero return would otherwise terminate the script before the
# status is read, and the container would exit silently on exactly the crash
# this is meant to report.
status=0
wait -n || status=$?
log "a process exited (status ${status}); stopping the container"
shutdown "${status}"
