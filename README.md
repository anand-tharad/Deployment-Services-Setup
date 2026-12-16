# Deployment-Services-Setup

Containerized versions of the four services that make up the streaming
ASR + translation stack: `asr/` (Nemotron orchestrator + RC6), `nmt/`
(the translation model server + service, either backend), `bridge/` (the
dev/test relay), and `gateway/` (the actual production entry point).

Each one was built, broken, fixed, and verified end-to-end on an aarch64 DGX
Spark (GB10) box. This document covers both getting it running there again
from scratch, and what to check when moving it to a different machine --
specifically an **H200** (x86_64, Hopper), the real production target.

## Module guides

| Module | Guide |
| --- | --- |
| Nemotron ASR and native RC3/RC6 | [ASR](asr/README.md) |
| Hindi number normalization | [ITN](asr/ITN.md) |
| Hindi-Punk FP16 | [Punctuation](asr/PUNCTUATION.md) |
| Turn padding and invented tail words | [Stream padding](asr/STREAM_PADDING.md) |
| ONNX and vLLM translation | [Translation](nmt/README.md) |
| Standalone ASR and translation relay | [Bridge](bridge/README.md) |
| Public WebSocket | [Gateway](gateway/README.md) |
| Request IDs, timings, and JSON payloads | [Observability](common/README.md) |
| Independent smoke tests | [Tests](tests/README.md) |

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
directly. Run the bridge only when you need its standalone API or tests.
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

## RHEL and other Linux hosts

Use the same Compose files on Docker Engine with the Compose v2 plugin and
BuildKit. The CUDA images supply their own Ubuntu userspace. Use a Compose
release that supports `build.additional_contexts` for gateway, bridge, and NMT.

- Model, tokenizer, and ITN grammar mounts are read-only with the shared
  SELinux label (`ro,z`). Log mounts are writable (`rw,z`).
  Docker ignores relabeling on hosts without SELinux.
- Use dedicated host directories for model and grammar mounts. Docker can
  relabel their contents on SELinux hosts. Set `MODEL_DIR` and
  `ITN_GRAMMARS_DIR` for ASR, and the profile-specific model and tokenizer
  paths for NMT. If you set `LOG_DIR`, create it before startup and give
  the container user (UID/GID `1000:1000`) write access. SELinux labels do
  not change ownership or file permissions.
- `host.docker.internal` resolves via Docker's `host-gateway` by default.
  Set `HOST_GATEWAY_ADDRESS` in the gateway, bridge, or NMT dotenv file
  if that host requires an explicit reachable IP. Check the gateway's
  `/readyz` after startup to verify upstream connectivity.
- Install the NVIDIA Container Toolkit for the host distribution and verify
  GPU access with the container smoke test above. Set `CUDA_VERSION` in
  the ASR or NMT Compose dotenv file if the host driver and chosen backend
  require another image tag. For ASR's plain build, export it in the shell.
  ASR still detects the GPU architecture on the target host.

## New server (setup_server.py)

One command, run on the new server from a checkout of this repo:

```bash
git clone -b release-v2-20261216 <repo-url> ~/services/Deployment-Services-Setup
cd ~/services/Deployment-Services-Setup

python3 setup_server.py \
    --asr-model  /data/FastConformer-Transducer-BPE-Prompt-Streaming-new-2.gguf \
    --punct-dir  /data/hindi-punk \
    --ct2-model  /data/ct2_int8_v20
```

It runs five steps and stops at the first one that fails, saying what to fix:

1. **Host checks.** Docker, Compose 2.17+, the NVIDIA runtime, the driver's
   CUDA version, free ports, disk space, write access to `--root`, and
   whether GitHub, PyPI, nvcr.io and openfst.org are reachable.
2. **Copy.** Models go under `--root` (default `/srv`) in the same layout as
   spark-d341:
   - `/srv/nemotron/models/<model>.gguf`
   - `/srv/nemotron/models/hindi-punk/`
   - `/srv/translation/<ct2 dir>`

   Files already there with the same size are skipped, so a re-run after a
   failure goes straight to where it stopped.
3. **Check.** The copied model files are complete: GGUF header, Hindi-Punk
   model and tokenizer, ct2 `model.bin` and `hf_tokenizer/`, Hindi FARs.
4. **Config.** It writes `site-<hostname>.yaml` from `config.yaml`, using
   this server's paths and ports.
5. **Deploy.** `deploy.py --config site-<hostname>.yaml` builds, starts and
   waits for gateway `/readyz`.

Sources can be on another machine as `user@host:/path`. These are copied with
rsync over ssh and resume after an interruption, so nothing has to be staged
by hand first:

```bash
python3 setup_server.py \
    --asr-model user1@spark-d341:/srv/nemotron/models/FastConformer-Transducer-BPE-Prompt-Streaming-new-2.gguf \
    --punct-dir user1@spark-d341:/srv/nemotron/models/hindi-punk \
    --ct2-model user1@spark-d341:/srv/translation/ct2_int8_v20
```

This needs passwordless ssh to that host (`ssh-copy-id user1@spark-d341`);
the host checks test it.

| Option | Use |
| --- | --- |
| `--dry-run` | host checks and the plan only; nothing is copied or written |
| `--no-deploy` | copy files and write the config, then stop (`deploy.py --check` still runs) |
| `--root DIR` | place models somewhere other than `/srv` |
| `--base-config site-ct2.yaml` | start from another site's settings (only paths and ports change); default `config.yaml` |
| `--move` | move local sources instead of copying (same disk: instant) |
| `--backend onnx --onnx-model DIR --onnx-tokenizer DIR` | ONNX translation instead of ct2 |
| `--backend vllm --vllm-model DIR` | vLLM translation |
| `--ct2-device cpu` | ct2 on CPU (PyPI wheel image) |
| `--ports 9413,9414,9415,9416` | host ports for asr, nmt, bridge, gateway |
| `--cuda-version 12.8.1` | CUDA image tag when the driver is older than 13.0 |
| `--grammars DIR` | Hindi ITN FARs from elsewhere (default: `asr/itn-grammars` in the checkout) |
| `--no-keep-decimal-words` | Hindi ITN writes decimals as digits (default keeps words; English ITN writes the digits) |
| `--no-punct`, `--no-itn`, `--no-bridge` | leave that part out |
| `--no-build` | reuse images already built on this host |

If `/srv` is not writable, the host check prints the command to fix it
(`sudo mkdir -p /srv && sudo chown $USER /srv`). The script itself never
uses sudo. Later changes: edit `site-<hostname>.yaml` and run
`python3 deploy.py --config site-<hostname>.yaml`. Use `--no-build` when only
runtime settings changed.

After deployment, run the smoke test with a short Hindi WAV:

```bash
python3 -m pip install 'websockets>=13,<18'
python3 tests/test_gateway.py --config site-<hostname>.yaml --wav sample.wav --end close
```

## Build order

### One-command deployment

Edit `config.yaml` at the checkout root and run:

```bash
python3 deploy.py
```

The launcher uses the existing Compose files, detects the CUDA architecture,
checks the configured model assets, builds the images, and starts ASR and the
selected translation backend before the optional bridge and the gateway. It
waits for container health and then checks gateway `/readyz`. The YAML
is the source of deployment settings, so separate component `.env` files
are unnecessary for this path.

- Select `onnx` or `vllm` under `translation.backend`.
  Only the selected backend's model directories are needed.
- Set ASR's model directory and GGUF path. For Hindi ITN, enable it and
  supply the directory containing the `hi/` FAR bundle. Alternatively,
  set the fork checkout and its Pynini-enabled Python executable to export
  missing FARs during deployment. For Hindi-Punk, enable punctuation and
  supply the converted FP16 model and matching tokenizer under the ASR
  model directory.
- Set `asr.nemo_speech_ref` to the branch or tag containing the native
  changes you want in the image. The source is fetched during the build.
- Use `python3 deploy.py --check` for validation without starting
  services, `--no-build` to reuse images, or
  `--config /path/to/site.yaml` for a different host's settings.

Change values in the master YAML when using the launcher. It derives
container model paths and the downstream ASR/NMT URLs from that file.
Use `--no-build` for runtime-only settings when the required images
already exist. Rebuild for a new NeMo-Speech.cpp ref, CUDA image, or
punctuation GPU dependencies. The module guides cover manual Compose
overrides and the matching client or test settings.

### Manual deployment

Edit `config.yaml` and generate the four component dotenv files from the
checkout root on the deployment host:

```bash
python3 generate_env.py
```

The script creates `asr/docker/.env`, `nmt/docker/.env`,
`bridge/docker/.env`, and `gateway/docker/.env`. It derives upstream
URLs from the configured ports and selects the NMT profile with
`COMPOSE_PROFILES`. It generates a bridge file even when the master
launcher leaves the bridge disabled. Use `--force` to replace existing
files after editing the YAML, or `--config /path/to/site.yaml` for a
different host. The generated files are ignored by Git.

Start ASR and NMT before the gateway or bridge:

```bash
docker compose --env-file asr/docker/.env -f asr/docker/docker-compose.yml up -d --build --wait
docker compose --env-file nmt/docker/.env -f nmt/docker/docker-compose.yml up -d --build --wait
docker compose --env-file gateway/docker/.env -f gateway/docker/docker-compose.yml up -d --build --wait
curl -fsS http://127.0.0.1:9416/readyz
```

If generation leaves `CUDA_ARCH` empty, run `bash asr/docker/build.sh`
on the GPU host before starting ASR. The generator writes files only.
For manual deployment with Hindi ITN enabled, export the FARs first using
the [ITN guide](asr/ITN.md). Use the [bridge guide](bridge/README.md) to
start the optional bridge, and the [smoke tests](tests/README.md) to verify
each service.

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

