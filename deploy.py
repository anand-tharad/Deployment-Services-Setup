#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Configure and start the ASR and translation stack with Docker Compose.

Run from the repository root after editing config.yaml.

    python3 deploy.py --check
    python3 deploy.py
    python3 deploy.py --no-build
    python3 deploy.py --config /path/to/site.yaml

Docker Engine, Compose v2, BuildKit, and a working NVIDIA runtime are
required to deploy. --check validates configuration and assets without
starting containers. --no-build reuses images already on the host.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener


ROOT = Path(__file__).resolve().parent
FAR_FILES = ("tokenize_and_classify.far", "verbalize.far", "post_process.far")
#: translation.backend -> compose profile / service (nmt-<backend>). Exactly one runs.
BACKENDS = ("onnx", "ct2", "vllm")


def compose_command():
    executable = os.environ.get("DOCKER_COMPOSE_EXE")
    return [executable] if executable else ["docker", "compose"]


def compose_args(file, env_file):
    return [*compose_command(), "--env-file", str(env_file), "-f", str(file)]


def output(command, **kwargs):
    return subprocess.check_output(command, text=True, **kwargs).strip()


def read_config(path, env_file):
    command = [*compose_args(path, env_file), "config", "--format", "json"]
    return json.loads(output(command))["x-deployment"]


def flag(value):
    return "1" if value else "0"


def path_at(base, path, *, directory=False):
    resolved = (base / Path(path).expanduser()).resolve()
    if directory and not resolved.is_dir():
        raise ValueError(f"Directory does not exist: {resolved}")
    return resolved


def mounted_file(model_dir, value, *, must_exist=True):
    host_file = path_at(model_dir, value)
    try:
        relative = host_file.relative_to(model_dir)
    except ValueError:
        raise ValueError(f"Model asset must be inside {model_dir}: {host_file}") from None
    if must_exist and not host_file.is_file():
        raise ValueError(f"Model asset does not exist: {host_file}")
    return f"/models/{relative.as_posix()}"


def detect_arch(value, *, optional=False):
    if value == "auto":
        try:
            capabilities = output(["nvidia-smi", "--query-gpu=compute_cap", "--format=csv,noheader"])
        except (OSError, subprocess.CalledProcessError):
            if optional:
                return ""
            raise
        value = capabilities.split("\n", 1)[0].strip().replace(".", "")
        if optional and not re.fullmatch(r"[0-9]+", value):
            return ""
    if not re.fullmatch(r"[0-9]+(?:;[0-9]+)*", str(value)):
        raise ValueError("cuda.arch must be auto or a CUDA architecture such as 90 or 121")
    return str(value)


def configure(config, base, *, for_dotenv=False):
    asr = config["asr"]
    nmt = config["translation"]
    bridge = config["bridge"]
    gateway = config["gateway"]
    cuda = config["cuda"]
    observability = config["observability"]
    profile = nmt["backend"]
    if profile not in BACKENDS:
        raise ValueError(f"translation.backend must be one of {', '.join(BACKENDS)}")
    ct2 = nmt.get("ct2", {}) or {}
    partials = nmt.get("partials", {}) or {}
    partials_enabled = partials.get("enabled", True)
    if not isinstance(partials_enabled, bool):
        raise ValueError("translation.partials.enabled must be true or false")
    for key, default in (("min_tokens", 5), ("min_request_interval_ms", 300)):
        value = partials.get(key, default)
        if type(value) is not int or value < (1 if key == "min_tokens" else 0):
            raise ValueError(f"translation.partials.{key} must be a {'positive' if key == 'min_tokens' else 'nonnegative'} integer")
    for key, default in (("intra_threads", 4), ("max_batch_size", 16), ("beam_size", 5)):
        value = ct2.get(key, default)
        if type(value) is not int or value < 1:
            raise ValueError(f"translation.ct2.{key} must be a positive integer")
    if str(ct2.get("device", "cuda")) not in ("cpu", "cuda", "auto"):
        raise ValueError("translation.ct2.device must be cpu, cuda or auto")
    ct2_cpu = str(ct2.get("device", "cuda")) == "cpu"
    use_kv_cache = nmt.get("onnx_use_kv_cache", True)
    if not isinstance(use_kv_cache, bool):
        raise ValueError("translation.onnx_use_kv_cache must be true or false")
    decode_slots = nmt.get("onnx_decode_slots", 1)
    max_sessions = gateway.get("max_active_sessions", 0)
    if type(decode_slots) is not int or decode_slots < 1:
        raise ValueError("translation.onnx_decode_slots must be a positive integer")
    if type(max_sessions) is not int or max_sessions < 0:
        raise ValueError("gateway.max_active_sessions must be a nonnegative integer")
    ports = {
        "asr": int(asr["port"]), "nmt": int(nmt["port"]),
        "gateway": int(gateway["port"]),
        **({"bridge": int(bridge["port"])} if bridge["enabled"] or for_dotenv else {}),
    }
    if any(not 1 <= port <= 65535 for port in ports.values()) or len(set(ports.values())) != len(ports):
        raise ValueError("Enabled services must have distinct host ports between 1 and 65535")

    common = {
        "COMPOSE_PROFILES": "",
        "CUDA_VERSION": str(cuda["version"]),
        "HOST_GATEWAY_ADDRESS": config["host_gateway_address"],
        "TRACE_LOG_PAYLOADS": flag(observability["log_payloads"]),
    }
    model_dir = path_at(base, asr["model_dir"], directory=not for_dotenv)
    itn = asr["itn"]
    grammar_dir = path_at(base, itn["grammar_dir"])
    export = None
    if not for_dotenv and itn["enabled"] and not all((grammar_dir / "hi" / name).is_file() for name in FAR_FILES):
        if not itn["source_dir"]:
            raise ValueError(f"Missing Hindi FAR files in {grammar_dir / 'hi'}; set asr.itn.source_dir to export them")
        source = path_at(base, itn["source_dir"], directory=True)
        exporter = source / "nemo_text_processing/inverse_text_normalization/hi/export_sparrowhawk.py"
        if not exporter.is_file():
            raise ValueError(f"Hindi Sparrowhawk exporter does not exist: {exporter}")
        export = (
            [itn["python"], "-m", "nemo_text_processing.inverse_text_normalization.hi.export_sparrowhawk",
             "--output-dir", str(grammar_dir / "hi")],
            source,
        )
    # Spoken decimals kept as words: a second grammar set under keep_decimal_words/hi.
    keep_decimal_words = bool(itn.get("keep_decimal_words", False))
    keep_dir = grammar_dir / "keep_decimal_words" / "hi"
    if not for_dotenv and itn["enabled"] and keep_decimal_words and not all(
            (keep_dir / name).is_file() for name in FAR_FILES):
        raise ValueError(f"asr.itn.keep_decimal_words needs the FAR files in {keep_dir}")
    itn_workers = int(itn.get("workers", 3))
    if itn_workers < 1:
        raise ValueError("asr.itn.workers must be at least 1")
    punctuation = asr["punctuation"]
    punct_model = punct_tokenizer = ""
    if punctuation["enabled"]:
        punct_model = mounted_file(model_dir, punctuation["model"], must_exist=not for_dotenv)
        tokenizer = punctuation["tokenizer"] or Path(punctuation["model"]).with_name("tokenizer.json")
        punct_tokenizer = mounted_file(model_dir, tokenizer, must_exist=not for_dotenv)
    cuda_arch = detect_arch(cuda["arch"], optional=for_dotenv)

    services = {
        "asr": {
            "CUDA_ARCH": cuda_arch,
            "MODEL_DIR": str(model_dir),
            "NEMOTRON_RC3_MODEL_PATH": mounted_file(model_dir, asr["model"], must_exist=not for_dotenv),
            "NEMOTRON_SERVER_PORT": str(ports["asr"]),
            "NEMOTRON_SERVER_LANGUAGE": asr["language"],
            "NEMO_SPEECH_REPO": asr["nemo_speech_repo"],
            "NEMO_SPEECH_REF": asr["nemo_speech_ref"],
            "LOG_DIR": str(path_at(base, asr["log_dir"])),
            "ITN_GRAMMARS_DIR": str(grammar_dir),
            "NEMOTRON_ITN_MODEL_DIR": "/itn-grammars" if itn["enabled"] else "",
            "NEMOTRON_ITN_KEEP_DECIMAL_WORDS": flag(keep_decimal_words),
            "NEMOTRON_ITN_WORKERS": str(itn_workers),
            "NEMO_SPEECH_TIME_ITN": flag(observability["time_itn"]),
            "NEMO_SPEECH_LOG_ITN": flag(observability["log_itn_text"]),
            "NEMOTRON_LOG_WS_PAYLOADS": flag(observability["log_payloads"]),
            "ENABLE_HINDI_PUNCTUATION": flag(punctuation["enabled"]),
            "NEMOTRON_PUNCT_MODEL_PATH": punct_model,
            "NEMOTRON_PUNCT_TOKENIZER_PATH": punct_tokenizer,
        },
        "nmt": {
            # Compose interpolates inactive profiles too. Only check paths for the selected backend.
            "ONNX_MODEL_DIR": str(path_at(base, nmt["onnx_model_dir"], directory=not for_dotenv))
            if profile == "onnx" or for_dotenv else "/unused",
            "ONNX_TOKENIZER_DIR": str(path_at(base, nmt["onnx_tokenizer_dir"], directory=not for_dotenv))
            if profile == "onnx" or for_dotenv else "/unused",
            "TRANSLATE_ONNX_USE_KV_CACHE": flag(use_kv_cache),
            "TRANSLATE_ONNX_DECODE_SLOTS": str(decode_slots),
            "VLLM_MODEL_PATH": str(path_at(base, nmt["vllm_model_dir"], directory=not for_dotenv))
            if profile == "vllm" or for_dotenv else "/unused",
            "VLLM_GPU_MEMORY_UTILIZATION": str(nmt["vllm_gpu_memory_utilization"]),
            "CT2_MODEL_DIR": str(path_at(base, ct2.get("model_dir", "/unused"), directory=not for_dotenv))
            if profile == "ct2" else "/unused",
            "CT2_DEVICE": str(ct2.get("device", "cuda")),
            # cuda/auto need CTranslate2 built with CUDA (Dockerfile.ct2-gpu);
            # plain cpu keeps the small PyPI-wheel image.
            "CT2_DOCKERFILE": "docker/Dockerfile.ct2" if ct2_cpu else "docker/Dockerfile.ct2-gpu",
            "CT2_IMAGE": "nmt-ct2:latest" if ct2_cpu else "nmt-ct2:gpu",
            # CTranslate2 spells compute capability 121 as 12.1.
            "CT2_CUDA_ARCH_LIST": ";".join(f"{a[:-1]}.{a[-1]}" for a in cuda_arch.split(";") if len(a) > 1),
            "CT2_COMPUTE_TYPE": str(ct2.get("compute_type", "int8_float32" if ct2_cpu else "int8_float16")),
            "CT2_INTRA_THREADS": str(ct2.get("intra_threads", 4)),
            "CT2_LANES": str(ct2.get("lanes", "short:64:1,long:256:1")),
            "CT2_MAX_BATCH_SIZE": str(ct2.get("max_batch_size", 16)),
            # In-flight cap from the stream service: enough to fill every lane worker's batch.
            "CT2_BACKEND_MAX_CONCURRENCY": str(ct2.get("max_batch_size", 16) * sum(
                int(lane.split(":")[2]) for lane in str(ct2.get("lanes", "short:64:1,long:256:1")).split(",")
                if lane.count(":") == 2)),
            "CT2_MAX_WAIT_MS": str(ct2.get("max_wait_ms", 10)),
            "CT2_BEAM_SIZE": str(ct2.get("beam_size", 5)),
            "TRANSLATE_PARTIAL_ENABLED": str(partials_enabled).lower(),
            "TRANSLATE_PARTIAL_MIN_TOKENS": str(partials.get("min_tokens", 5)),
            "TRANSLATE_PARTIAL_MIN_REQUEST_INTERVAL_MS": str(partials.get("min_request_interval_ms", 300)),
            "POSTPROCESS_ENABLED": str(bool(nmt["cleanup_enabled"])).lower(),
            "POSTPROCESS_POST_TRANSLATE_URL": nmt["cleanup_url"],
            "POSTPROCESS_TIMEOUT_S": str(nmt["cleanup_timeout_s"]),
            "SERVICE_PORT": str(ports["nmt"]),
            "LOG_DIR": str(path_at(base, nmt["log_dir"])),
        },
    }
    asr_ws = f"ws://host.docker.internal:{ports['asr']}/v1/realtime"
    nmt_ws = f"ws://host.docker.internal:{ports['nmt']}/v1/translation"
    if bridge["enabled"] or for_dotenv:
        services["bridge"] = {
            "ASR_URL": asr_ws, "TRANSLATION_URL": nmt_ws, "BRIDGE_PORT": str(ports["bridge"]),
            "LOG_DIR": str(path_at(base, bridge["log_dir"])),
        }
    services["gateway"] = {
        "NEMOTRON_WS_URL": asr_ws,
        "TRANSLATE_WS_URL": nmt_ws,
        "TRANSLATE_HTTP_URL": f"http://host.docker.internal:{ports['nmt']}/v1/translate",
        "GATEWAY_PORT": str(ports["gateway"]),
        "GATEWAY_TARGET_LANGUAGE": gateway["target_language"],
        "GATEWAY_MAX_ACTIVE_SESSIONS": str(max_sessions),
    }
    if for_dotenv:
        services["nmt"]["COMPOSE_PROFILES"] = profile
        return profile, ports, {name: {**common, **settings} for name, settings in services.items()}, export
    return profile, ports, {name: {**os.environ, **common, **settings} for name, settings in services.items()}, export


def wait_gateway(port, timeout):
    url = f"http://127.0.0.1:{port}/readyz"
    opener = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=5) as response:
                if json.load(response).get("status") == "ready":
                    return
        except (URLError, TimeoutError, ValueError):
            time.sleep(2)
    raise ValueError(f"Gateway readiness timed out: {url}")


def deploy(args, env_file):
    config_path = Path(args.config).resolve()
    config = read_config(config_path, env_file)
    timeout = int(config["wait_timeout_s"])
    if timeout < 1:
        raise ValueError("wait_timeout_s must be positive")
    profile, ports, services, export = configure(config, config_path.parent)
    commands = {}
    for name, env in services.items():
        compose = compose_args(ROOT / name / "docker/docker-compose.yml", env_file)
        if name == "nmt":
            compose += ["--profile", profile]
        commands[name] = compose
        subprocess.run([*compose, "config", "--quiet"], env=env, check=True)
        print(f"Validated {name}{f' ({profile})' if name == 'nmt' else ''}", flush=True)
    if args.check:
        if export:
            print("Hindi FAR export is configured and will run during deployment.")
        return

    nmt_all = [*compose_args(ROOT / "nmt/docker/docker-compose.yml", env_file), "--profile", "*"]
    running = output([*nmt_all, "ps", "--status", "running", "--services"], env=services["nmt"]).splitlines()
    for other in (f"nmt-{name}" for name in BACKENDS if name != profile):
        if other in running:
            raise ValueError(f"{other} is already running on the translation port; stop it before switching backends")
    if export:
        command, source = export
        print("Exporting Hindi ITN FAR files", flush=True)
        subprocess.run(command, cwd=source, check=True)
        grammar_dir = Path(services["asr"]["ITN_GRAMMARS_DIR"]) / "hi"
        if not all((grammar_dir / name).is_file() for name in FAR_FILES):
            raise ValueError(f"Hindi ITN export did not produce all FAR files in {grammar_dir}")
    for env in services.values():
        if "LOG_DIR" in env:
            Path(env["LOG_DIR"]).mkdir(parents=True, exist_ok=True)

    if not args.no_build:
        for name, compose in commands.items():
            print(f"Building {name}", flush=True)
            subprocess.run([*compose, "build"], env=services[name], check=True)
    for name, compose in commands.items():
        print(f"Starting {name}", flush=True)
        subprocess.run(
            [*compose, "up", "-d", "--no-build", "--wait", "--wait-timeout", str(timeout)],
            env=services[name], check=True,
        )
    wait_gateway(ports["gateway"], timeout)
    print(f"Gateway ready: ws://127.0.0.1:{ports['gateway']}/v1/asr")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default=ROOT / "config.yaml", help="deployment YAML")
    parser.add_argument("--check", action="store_true", help="validate assets and Compose files without starting services")
    parser.add_argument("--no-build", action="store_true", help="use existing component images")
    args = parser.parse_args()
    try:
        with tempfile.TemporaryDirectory(prefix="nemotron-deploy-") as directory:
            env_file = Path(directory) / "empty.env"
            env_file.touch()
            deploy(args, env_file)
    except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Deployment failed: {error}\n")


if __name__ == "__main__":
    main()
