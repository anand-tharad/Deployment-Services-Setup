# Deployment-Services-Setup

Containerized versions of the four services that make up the streaming
ASR + translation stack: `asr/` (Nemotron orchestrator + RC6), `nmt/`
(the translation model server + service, either backend), `bridge/` (the
dev/test relay), and `gateway/` (the actual production entry point).

Each one was built, broken, fixed, and verified end-to-end on an aarch64 DGX
Spark (GB10) box. This document covers both getting it running there again
from scratch, and what to check when moving it to a different machine --
specifically an **H200** (x86_64, Hopper), the real production target.

## Architecture

```
clinician / app
      |  WS, raw PCM16 frames
      v
 gateway  (:5020 -> published as 9416)
      |                        |
      | ws                     | ws/http
      v                        v
   asr  (:8090 -> 9413)    nmt  (:8100 -> 9414)
      |                        |
      | ws (internal only)     | (model loaded in-process)
      v
  RC6 (:8082, internal only)

bridge (:8200 -> 9415) -- standalone test path only. Talks to the same
asr/nmt containers but is NOT what gateway/ uses; gateway/ talks to asr/nmt
directly. Keep both running if you want both the dev path (bridge +
scripts/stream_wav.py) and the production path (gateway) available.
```

`asr/` and `nmt/` each bundle a model-loading process with the
lightweight process that depends on it (RC6+orchestrator;
model-server+translation-service respectively) -- a deliberate choice,
with a known tradeoff: restarting either container reloads its model too
(cheap for RC6/ONNX, ~2.5 minutes for vLLM). `bridge/` and `gateway/` are
pure HTTP/WebSocket clients with no GPU at all.

## Prerequisites (any machine)

- Docker with the NVIDIA Container Toolkit installed and working
  (`docker run --rm --gpus all nvidia/cuda:13.0.0-base-ubuntu24.04 nvidia-smi`
  should print your GPU).
- Network access to GitHub at build time -- `asr/docker/Dockerfile` clones
  `anand-tharad/NeMo-Speech.cpp` (branch `feat/per-request-blank-penalty`)
  fresh during the build; the source tree itself is not vendored in this
  repo.
- The model weights themselves, placed somewhere accessible -- these are
  never committed here (see each component's `docker/.env` below):
  - ASR: the RC3/RC6 GGUF checkpoint (same file serves both).
  - NMT: either the ONNX export directory + the checkpoint directory
    carrying the tokenizer (`onnx` profile), or the bodhan-ai vLLM
    checkpoint directory (`vllm` profile).
- Free host ports. This session used `9413`-`9416` specifically because
  `8090`/`8091`/`8100`/`8200`/`5020` were already bound by bare-metal
  processes on the DGX box. **Check `ss -ltn` on whatever machine you're
  deploying to** -- on a clean H200 box you may not need to remap at all,
  and could use each service's own natural default port instead.

## Build order

Dependency order: `asr` and `nmt` first (gateway/bridge need them
reachable), then `bridge`/`gateway` in either order.

### 1. `asr/`

```bash
cd asr/docker
cat > .env <<'EOF'
NEMOTRON_RC3_MODEL_PATH=/models/<path under the mounted model dir>.gguf
NEMOTRON_SERVER_PORT=9413
EOF
sudo ./build.sh --plain   # detects CUDA_ARCH from nvidia-smi, APPENDS it to
                          # this same .env -- don't hand-set it, and don't
                          # assume last box's value (121 on this DGX) still
                          # applies after a move (90 on Hopper/H200)
sudo docker run --rm --gpus all -p 9413:8090 \
    -v /path/to/models:/models:ro \
    -e NEMOTRON_RC3_MODEL_PATH=/models/<file>.gguf \
    nemotron-orchestrator:latest
curl http://127.0.0.1:9413/ready
```

**On DGX 3 (this box)**, the real, already-confirmed-working values:
```bash
sudo docker run --rm --gpus all -p 9413:8090 \
    -v /home/user1/ASR/anand/exp/models:/models:ro \
    -e NEMOTRON_RC3_MODEL_PATH=/models/from-spark-finetune_hi/FastConformer-Transducer-BPE-Prompt-Streaming-new-1-averaged.gguf \
    nemotron-orchestrator:latest
```

`NEMOTRON_SERVER_PORT=9413` matters even if you start the container with a
plain `docker run -p 9413:8090` (as above) rather than `docker compose`:
`asr/docker/docker-compose.yml`'s own port mapping defaults to
`${NEMOTRON_SERVER_PORT:-8090}:8090`, which collides with whatever
bare-metal process already owns `8090` on a box like this one -- setting it
here means compose and a plain `docker run` agree on the same port instead
of one of them silently falling back to a taken one.

### 2. `nmt/` -- pick one profile

```bash
cd nmt/docker
cat > .env <<'EOF'
ONNX_MODEL_DIR=/path/to/onnx_fp16_v20
ONNX_TOKENIZER_DIR=/path/to/checkpoint_dir
# or, for the vllm profile instead:
# VLLM_MODEL_PATH=/path/to/bodhan-ai-translate
SERVICE_PORT=9414
EOF
sudo docker compose --env-file .env --profile onnx up -d --build
curl http://127.0.0.1:9414/health
curl -X POST http://127.0.0.1:9414/v1/translate -H 'Content-Type: application/json' \
    -d '{"text": "मुझे चार दिन से बुखार है"}'
```
**On DGX 3 (this box)**, the real, already-confirmed-working `.env` --
both backends' paths can sit in the same file at once, since Compose only
ever reads the one belonging to whichever `--profile` you actually start:

    cat > .env <<'EOF'
    ONNX_MODEL_DIR=/home/user1/NeMo/IndicLLM_Awadhi/onnx_fp16_v20
    ONNX_TOKENIZER_DIR=/home/user1/NeMo/IndicLLM_Awadhi/checkpoint_hindi_fp16_v20
    VLLM_MODEL_PATH=/home/user1/nmt/bodhan-ai-translate
    SERVICE_PORT=9414
    EOF

**Postprocessing (ITN/punctuation + post-translation cleanup), optional --
off by default.** Two services the container reaches on the HOST (not
containerized, not part of this repo), via `host.docker.internal` the same
way `bridge/`/`gateway/` already reach `asr/`/`nmt/`. Only add these to
`.env` once both services are actually running on the box:

```bash
cat >> .env <<'EOF'
POSTPROCESS_ENABLED=true
POSTPROCESS_ITN_URL=http://host.docker.internal:5012/process
POSTPROCESS_POST_TRANSLATE_URL=http://host.docker.internal:5013/postprocess
EOF
```

With this on, `translation_final` events and `/v1/translate` responses gain
`raw_text`/`raw_translation` fields alongside the now-postprocessed
`text`/`translation` -- see `nmt/indic_translate_stream/postprocess.py`. If
either service is down or times out, the pipeline falls back to the
unprocessed values rather than failing the utterance.

### 3. `bridge/` (optional -- standalone/dev testing only)

```bash
cd bridge/docker
sudo docker compose up -d --build
curl http://127.0.0.1:9415/health
python3 scripts/stream_wav.py some.wav --combined --url ws://127.0.0.1:9415/v1/realtime
```

### 4. `gateway/` -- the production entry point

`gateway/scripts/gateway_client.py` (copied into this repo from
`asr_gateway/scripts/`, same reasoning as every other copied source file
here -- so testing this component doesn't depend on a path outside this
repo that won't exist on a different machine) is the real test client:

```bash
cd gateway/docker
sudo docker compose up -d --build
curl http://127.0.0.1:9416/healthz
curl http://127.0.0.1:9416/readyz    # proves asr+nmt are actually reachable
python3 ../scripts/gateway_client.py \
    --file some.wav --type nemotron-streaming --url ws://127.0.0.1:9416/v1/asr
```

## Moving to a different machine (e.g. the H200)

Nothing here was hardcoded to aarch64 on purpose -- the design already
avoids baking in architecture, but a few things are genuinely worth
checking rather than assuming, in order of how likely they are to matter:

1. **`CUDA_VERSION` build arg (all three CUDA Dockerfiles: `asr/`,
   `nmt/Dockerfile.onnx`, `nmt/Dockerfile.vllm`) is pinned to `13.0.0`,
   matching the DGX box's actual driver.** Run `nvidia-smi` on the H200
   first -- if its CUDA version differs, pass
   `--build-arg CUDA_VERSION=<version>` (or edit the `ARG` default) to
   match. The base images (`nvcr.io/nvidia/cuda:*-ubuntu24.04`) are
   multi-arch manifests, so Docker pulls the x86_64 variant automatically --
   this is about the CUDA *version* matching the host driver, not the CPU
   architecture.

2. **`CUDA_ARCH` needs no manual change** -- `asr/docker/build.sh` detects
   it from `nvidia-smi --query-gpu=compute_cap` at build time. On the DGX
   it resolved to `121`; on an H200 (Hopper) it should resolve to `90`
   automatically. Just re-run `./build.sh --plain` on the new box, don't
   hardcode the old value.

3. **`nmt/Dockerfile.vllm`'s `GPU_MEMORY_UTILIZATION` default is `0.90`,
   overridden to `0.22` in `docker-compose.yml` specifically because the
   DGX box shares its GPU with the ASR process and other tenants.** If the
   H200 is dedicated to this stack, `0.22` is almost certainly too
   conservative -- reconsider the override (`VLLM_GPU_MEMORY_UTILIZATION`
   in `nmt/docker/.env`) based on what's actually sharing that GPU there.

4. **Compiler fixes in both `nmt/Dockerfile.onnx`
   (`indictranstoolkit`'s Cython extension) and `nmt/Dockerfile.vllm`
   (Triton's JIT-compiled kernels) both need `build-essential`/
   `python3-dev` in the image regardless of CPU architecture** -- this
   isn't aarch64-specific, don't remove it when porting.

5. **Wheel availability should, if anything, get *better* on x86_64** --
   `onnxruntime-gpu`, `torch`, and `vllm` all target x86_64 as their primary
   platform; the friction hit this session (aarch64-specific wheel gaps)
   is not expected to recur.

6. **Published ports (`9413`-`9416`) were chosen to dodge the DGX box's
   *own* bare-metal processes.** On a clean H200 with nothing else running,
   there's no reason to keep avoiding `8090`/`8100`/`8200`/`5020` --
   simpler to just use each service's natural default port there, but
   check `ss -ltn` first rather than assuming.

7. **Nothing to change for `bridge/` or `gateway/`** -- both are plain
   `python:3.12-slim`, no GPU, no CUDA version or architecture dependency
   at all.

