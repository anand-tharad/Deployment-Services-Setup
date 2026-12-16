#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Set up a fresh deployment server in one command.

Checks the host, copies the model files into one layout under --root, writes
a site config from config.yaml, then runs deploy.py (build + start + readiness).
Run from the repository root of a checkout on the deployment server:

    python3 setup_server.py \\
        --asr-model  /data/FastConformer-Transducer-BPE-Prompt-Streaming-new-2.gguf \\
        --punct-dir  /data/hindi-punk \\
        --ct2-model  /data/ct2_int8_v20

Sources can also be user@host:/path, copied with rsync over ssh (resumable):

    python3 setup_server.py --asr-model user1@spark-d341:/srv/nemotron/models/X.gguf ...

Layout under --root (default /srv), the same as spark-d341:
    <root>/nemotron/models/<model>.gguf
    <root>/nemotron/models/hindi-punk/{model_ort_fp16.onnx,tokenizer.json,...}
    <root>/translation/<ct2 model dir name> | onnx/ + tokenizer/ | vllm/

Hindi ITN grammars come from the checkout (asr/itn-grammars) unless --grammars.
Safe to re-run: files already in place with the same size are skipped.
--dry-run only checks and prints the plan. Details: README.md (New server).
"""

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.request import Request, build_opener

ROOT = Path(__file__).resolve().parent
FAR_FILES = ("tokenize_and_classify.far", "verbalize.far", "post_process.far")
OUR_CONTAINERS = {"nemotron-orchestrator", "nmt-onnx", "nmt-ct2", "nmt-vllm", "bridge", "gateway"}
MIN_COMPOSE = (2, 17)  # build.additional_contexts


class Problems:
    def __init__(self):
        self.errors, self.warnings = [], []

    def error(self, text):
        self.errors.append(text)

    def warn(self, text):
        self.warnings.append(text)

    def report(self):
        for text in self.warnings:
            print(f"  WARN  {text}")
        for text in self.errors:
            print(f"  ERROR {text}")
        if not self.errors and not self.warnings:
            print("  ok")


def run(command, **kwargs):
    return subprocess.run(command, text=True, capture_output=True, **kwargs)


def is_remote(source):
    return bool(re.match(r"^[^/\\]+:", source)) and not re.match(r"^[A-Za-z]:[/\\]", source)


# ---------------------------------------------------------------------------
# Assets: (label, source, destination, kind) with kind "file" or "dir"
# ---------------------------------------------------------------------------
def plan_assets(args):
    root = Path(args.root).resolve()
    models = root / "nemotron" / "models"
    translation = root / "translation"
    assets = [("ASR model", args.asr_model, models / basename(args.asr_model), "file")]
    if not args.no_punct:
        assets.append(("Hindi-Punk", args.punct_dir, models / "hindi-punk", "dir"))
    if args.backend == "ct2":
        assets.append(("ct2 model", args.ct2_model, translation / basename(args.ct2_model), "dir"))
    elif args.backend == "onnx":
        assets.append(("ONNX model", args.onnx_model, translation / "onnx", "dir"))
        assets.append(("ONNX tokenizer", args.onnx_tokenizer, translation / "tokenizer", "dir"))
    else:
        assets.append(("vLLM model", args.vllm_model, translation / "vllm", "dir"))
    if args.grammars:
        assets.append(("ITN grammars", args.grammars, root / "nemotron" / "itn-grammars", "dir"))
    return assets


def basename(source):
    return re.split(r"[/\\:]", source.rstrip("/\\"))[-1]


def local_size(path):
    path = Path(path)
    if path.is_file():
        return path.stat().st_size
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def same_tree(source, destination):
    """True when every source file exists at the destination with the same size."""
    source, destination = Path(source), Path(destination)
    if source.is_file():
        return destination.is_file() and destination.stat().st_size == source.stat().st_size
    for path in source.rglob("*"):
        if path.is_file():
            target = destination / path.relative_to(source)
            if not target.is_file() or target.stat().st_size != path.stat().st_size:
                return False
    return destination.is_dir()


def copy_asset(label, source, destination, kind, move):
    destination.parent.mkdir(parents=True, exist_ok=True)
    remote = is_remote(source)
    if not remote and not move and same_tree(source, destination):
        print(f"  {label}: already in place ({destination})")
        return
    print(f"  {label}: {source} -> {destination}", flush=True)
    if move and not remote:
        if destination.exists():
            raise ValueError(f"--move: {destination} already exists; remove it or copy instead")
        shutil.move(str(source), str(destination))
        return
    if shutil.which("rsync"):
        src = source.rstrip("/") + "/" if kind == "dir" else source
        dst = str(destination) + "/" if kind == "dir" else str(destination)
        command = ["rsync", "-a", "--partial", "--info=progress2"]
        if remote:
            command += ["-e", "ssh"]
        subprocess.run([*command, src, dst], check=True)
    elif remote:
        raise ValueError("rsync is needed for user@host: sources (apt install rsync)")
    elif kind == "dir":
        shutil.copytree(source, destination, dirs_exist_ok=True)
    else:
        shutil.copy2(source, destination)


def make_readable(path):
    # Containers run as UID 1000 and mount models read-only.
    for item in [path, *(path.rglob("*") if path.is_dir() else [])]:
        mode = item.stat().st_mode
        wanted = mode | 0o444 | (0o111 if item.is_dir() else 0)
        if wanted != mode:
            item.chmod(wanted)


def check_asset(label, path, kind, args, problems):
    if kind == "file" and not path.is_file():
        problems.error(f"{label}: {path} is not a file")
        return
    if kind == "dir" and not path.is_dir():
        problems.error(f"{label}: {path} is not a directory")
        return
    need = {
        "ASR model": [],
        "Hindi-Punk": ["model_ort_fp16.onnx", "tokenizer.json"],
        "ct2 model": ["model.bin", "config.json", "hf_tokenizer"],
        "ONNX model": ["encoder_model.onnx", "decoder_model.onnx"],
        "ONNX tokenizer": ["tokenizer_config.json"],
        "vLLM model": ["config.json"],
        "ITN grammars": [f"hi/{name}" for name in FAR_FILES]
        + ([f"keep_decimal_words/hi/{name}" for name in FAR_FILES] if args.keep_decimal_words else []),
    }[label]
    missing = [name for name in need if not (path / name).exists()]
    if missing:
        problems.error(f"{label}: {path} is missing {', '.join(missing)}")
    if label == "ASR model":
        with open(path, "rb") as handle:
            if handle.read(4) != b"GGUF":
                problems.error(f"ASR model: {path} is not a GGUF file")


# ---------------------------------------------------------------------------
# Host checks
# ---------------------------------------------------------------------------
def preflight(args, assets, problems):
    if sys.version_info < (3, 8):
        problems.error("Python 3.8 or newer is needed")
    if not shutil.which("docker"):
        problems.error("docker is not installed (Docker Engine + Compose v2 plugin)")
        return
    info = run(["docker", "info", "--format", "{{json .}}"])
    if info.returncode:
        problems.error("docker info failed; is the daemon running and is this user in the docker group? "
                       f"({info.stderr.strip().splitlines()[-1] if info.stderr.strip() else ''})")
        return
    details = json.loads(info.stdout)
    # GPU via the nvidia runtime or via CDI specs (no runtime entry on CDI-only hosts).
    cdi_specs = [p for d in (details.get("CDISpecDirs") or []) + ["/var/run/cdi"]
                 for p in Path(d).glob("nvidia*.y*ml")] if details.get("CDISpecDirs") else []
    if "nvidia" not in (details.get("Runtimes") or {}) and not cdi_specs:
        problems.error("Docker has no nvidia runtime or nvidia CDI spec; install the NVIDIA Container Toolkit and restart docker")
    version = run(["docker", "compose", "version", "--short"])
    if version.returncode:
        problems.error("docker compose (v2 plugin) is not installed")
    else:
        numbers = tuple(int(n) for n in re.findall(r"\d+", version.stdout)[:2])
        if numbers < MIN_COMPOSE:
            problems.error(f"docker compose {version.stdout.strip()} is too old; need {'.'.join(map(str, MIN_COMPOSE))}+")
    if run(["docker", "buildx", "version"]).returncode:
        problems.warn("docker buildx is missing; BuildKit builds may fail (apt install docker-buildx-plugin)")

    smi = run(["nvidia-smi"]) if shutil.which("nvidia-smi") else None
    if not smi or smi.returncode:
        problems.error("nvidia-smi failed; the ASR container needs an NVIDIA GPU and driver")
    else:
        driver_cuda = re.search(r"CUDA Version:\s*([\d.]+)", smi.stdout)
        if driver_cuda and version_tuple(driver_cuda.group(1)) < version_tuple(args.cuda_version)[:2]:
            problems.error(f"driver supports CUDA {driver_cuda.group(1)} but images use {args.cuda_version}; "
                           f"pass --cuda-version {driver_cuda.group(1)}.0 (or matching nvcr.io tag)")

    busy = our_ports()
    for name, port in zip(("asr", "nmt", "bridge", "gateway"), args.ports):
        if name == "bridge" and args.no_bridge:
            continue
        if port_in_use(port):
            if port in busy:
                problems.warn(f"port {port} ({name}) is held by our container {busy[port]}; it will be recreated")
            else:
                problems.error(f"port {port} ({name}) is in use by another process; pick others with --ports")

    remote = [a for a in assets if is_remote(a[1])]
    if remote and not shutil.which("rsync"):
        problems.error("rsync is needed for user@host: sources (apt install rsync)")
    for host in sorted({a[1].split(":", 1)[0] for a in remote}):
        if run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, "true"]).returncode:
            problems.error(f"cannot ssh to {host} without a password; run: ssh-copy-id {host}")
    if args.move and remote:
        problems.warn("--move applies to local sources only; remote ones are copied")
    for label, source, _, _ in assets:
        if not is_remote(source) and not Path(source).exists():
            problems.error(f"{label}: {source} does not exist")

    root = Path(args.root)
    existing = next((p for p in [root, *root.parents] if p.exists()), None)
    if existing and not os.access(existing, os.W_OK):
        problems.error(f"cannot write under {existing}; run: sudo mkdir -p {root} && sudo chown $USER {root}"
                       f"  (or pass --root to a directory you own)")
    if existing and not args.move:
        need = sum(local_size(s) for _, s, d, _ in assets
                   if not is_remote(s) and Path(s).exists() and not same_tree(s, d))
        free = shutil.disk_usage(existing).free
        if need > free:
            problems.error(f"{need / 2**30:.1f} GiB to copy but only {free / 2**30:.1f} GiB free under {existing}")
    if shutil.disk_usage(ROOT).free < 40 * 2**30:
        problems.warn("less than 40 GiB free for Docker images and build cache (docker system df)")

    hosts = ["https://github.com", "https://pypi.org", "https://nvcr.io"]
    if args.backend == "ct2":
        hosts.append("https://www.openfst.org")
    opener = build_opener()
    for url in hosts:
        try:
            opener.open(Request(url, method="HEAD"), timeout=8)
        except Exception as error:  # noqa: BLE001 - any failure means unreachable for the build
            if getattr(error, "code", None) is None:
                problems.warn(f"cannot reach {url} ({error.__class__.__name__}); image builds download from it")


def version_tuple(text):
    return tuple(int(n) for n in re.findall(r"\d+", str(text)))


def port_in_use(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("0.0.0.0", port))
        except OSError:
            return True
    return False


def our_ports():
    result = run(["docker", "ps", "--format", "{{.Names}}\t{{.Ports}}"])
    held = {}
    for line in result.stdout.splitlines():
        name, _, ports = line.partition("\t")
        if name in OUR_CONTAINERS:
            for port in re.findall(r":(\d+)->", ports):
                held[int(port)] = name
    return held


# ---------------------------------------------------------------------------
# Site config: config.yaml with this server's paths, written as YAML
# ---------------------------------------------------------------------------
def load_base_config(path):
    with tempfile.TemporaryDirectory() as directory:
        env_file = Path(directory) / "empty.env"
        env_file.touch()
        result = run(["docker", "compose", "--env-file", str(env_file), "-f", str(path), "config", "--format", "json"])
    if result.returncode:
        raise ValueError(f"cannot read {path}: {result.stderr.strip()}")
    return json.loads(result.stdout)["x-deployment"]


def site_config(args, base):
    config = json.loads(json.dumps(base))
    root = Path(args.root).resolve()
    asr, nmt = config["asr"], config["translation"]
    config["cuda"]["version"] = args.cuda_version
    asr["port"], nmt["port"], config["bridge"]["port"], config["gateway"]["port"] = args.ports
    asr["model_dir"] = str(root / "nemotron" / "models")
    asr["model"] = basename(args.asr_model)
    asr["itn"]["enabled"] = not args.no_itn
    asr["itn"]["grammar_dir"] = str(root / "nemotron" / "itn-grammars" if args.grammars else ROOT / "asr" / "itn-grammars")
    asr["itn"]["keep_decimal_words"] = args.keep_decimal_words
    asr["itn"]["source_dir"] = ""
    asr["punctuation"]["enabled"] = not args.no_punct
    asr["punctuation"]["model"] = "hindi-punk/model_ort_fp16.onnx"
    asr["punctuation"]["tokenizer"] = ""
    nmt["backend"] = args.backend
    translation = root / "translation"
    if args.backend == "ct2":
        ct2 = nmt.setdefault("ct2", {})
        ct2["model_dir"] = str(translation / basename(args.ct2_model))
        ct2["device"] = args.ct2_device
        ct2["compute_type"] = "int8_float32" if args.ct2_device == "cpu" else "int8_float16"
    elif args.backend == "onnx":
        nmt["onnx_model_dir"] = str(translation / "onnx")
        nmt["onnx_tokenizer_dir"] = str(translation / "tokenizer")
    else:
        nmt["vllm_model_dir"] = str(translation / "vllm")
    config["bridge"]["enabled"] = not args.no_bridge
    for section in ("asr", "translation", "bridge"):
        config[section]["log_dir"] = str((ROOT / config[section]["log_dir"]).resolve())
    return config


def to_yaml(value, indent=0):
    pad = "  " * indent
    lines = []
    for key, item in value.items():
        if isinstance(item, dict) and item:
            lines.append(f"{pad}{key}:")
            lines.extend(to_yaml(item, indent + 1))
        elif isinstance(item, list) and item:
            lines.append(f"{pad}{key}:")
            lines.extend(f"{pad}  - {json.dumps(element)}" for element in item)
        else:
            lines.append(f"{pad}{key}: {json.dumps(item) if not isinstance(item, (dict, list)) else '{}'}")
    return lines


def write_site_config(path, config, command):
    text = "\n".join([
        f"# Written by setup_server.py. Re-run setup_server.py, or edit",
        f"# here and run: python3 deploy.py --config {path.name}",
        f"# {command}",
        "x-deployment:",
        *to_yaml(config, 1),
        "services: {}",
        "",
    ])
    path.write_text(text, encoding="utf-8")


def prepare_log_dirs(config):
    # Containers write logs as UID 1000.
    for section in ("asr", "translation", "bridge"):
        directory = Path(config[section]["log_dir"])
        directory.mkdir(parents=True, exist_ok=True)
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            os.chown(directory, 1000, 1000)
        elif hasattr(os, "getuid") and os.getuid() != 1000:
            directory.chmod(0o777)


# ---------------------------------------------------------------------------
def parse_args():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    files = parser.add_argument_group("model files (local path or user@host:/path)")
    files.add_argument("--asr-model", required=True, help="ASR GGUF checkpoint")
    files.add_argument("--punct-dir", help="Hindi-Punk directory (model_ort_fp16.onnx + tokenizer.json)")
    files.add_argument("--ct2-model", help="converted CTranslate2 model directory (backend ct2)")
    files.add_argument("--onnx-model", help="ONNX export directory (backend onnx)")
    files.add_argument("--onnx-tokenizer", help="tokenizer/checkpoint directory (backend onnx)")
    files.add_argument("--vllm-model", help="vLLM checkpoint directory (backend vllm)")
    files.add_argument("--grammars", help="Hindi ITN grammar directory (hi/ ...); default: asr/itn-grammars in this checkout")

    place = parser.add_argument_group("placement")
    place.add_argument("--root", default="/srv", help="where models are placed (default /srv)")
    place.add_argument("--move", action="store_true", help="move local sources instead of copying")
    place.add_argument("--config-out", help="site config to write (default site-<hostname>.yaml here)")
    place.add_argument("--base-config", default="config.yaml",
                       help="settings to start from, e.g. site-ct2.yaml to match spark (only paths and ports change)")

    stack = parser.add_argument_group("stack")
    stack.add_argument("--backend", choices=("ct2", "onnx", "vllm"), default="ct2")
    stack.add_argument("--ct2-device", choices=("cuda", "cpu"), default="cuda")
    stack.add_argument("--ports", default="9413,9414,9415,9416", help="asr,nmt,bridge,gateway host ports")
    stack.add_argument("--cuda-version", help="CUDA image version (default: config.yaml's)")
    stack.add_argument("--no-punct", action="store_true", help="deploy without Hindi-Punk")
    stack.add_argument("--no-itn", action="store_true", help="deploy without Hindi ITN")
    stack.add_argument("--no-keep-decimal-words", dest="keep_decimal_words", action="store_false",
                       help="Hindi ITN writes decimals as digits (default: words, English ITN writes digits)")
    stack.add_argument("--no-bridge", action="store_true", help="skip the standalone test bridge")

    action = parser.add_argument_group("what to run")
    action.add_argument("--dry-run", action="store_true", help="check the host and print the plan only")
    action.add_argument("--no-deploy", action="store_true", help="stage files and write the config, then deploy.py --check")
    action.add_argument("--no-build", action="store_true", help="pass --no-build to deploy.py (images already built)")

    args = parser.parse_args()
    try:
        args.ports = [int(p) for p in args.ports.split(",")]
        assert len(args.ports) == 4 and len(set(args.ports)) == 4
    except (ValueError, AssertionError):
        parser.error("--ports needs four distinct numbers: asr,nmt,bridge,gateway")
    needed = {"ct2": ["ct2_model"], "onnx": ["onnx_model", "onnx_tokenizer"], "vllm": ["vllm_model"]}[args.backend]
    for name in needed:
        if not getattr(args, name):
            parser.error(f"--backend {args.backend} needs --{name.replace('_', '-')}")
    if not args.no_punct and not args.punct_dir:
        parser.error("pass --punct-dir, or --no-punct to deploy without punctuation")
    return args


def main():
    sys.stdout.reconfigure(line_buffering=True)  # keep order with deploy.py output
    args = parse_args()
    base = load_base_config((ROOT / args.base_config).resolve()) if shutil.which("docker") else None
    args.cuda_version = args.cuda_version or (base["cuda"]["version"] if base else "13.0.0")
    assets = plan_assets(args)
    config_out = Path(args.config_out or ROOT / f"site-{socket.gethostname().split('.')[0]}.yaml").resolve()

    print("1/5 Host checks")
    problems = Problems()
    preflight(args, assets, problems)
    problems.report()
    print("\nPlan")
    for label, source, destination, _ in assets:
        print(f"  {label:15s} {source}\n  {'':15s} -> {destination}")
    print(f"  {'site config':15s} {config_out}")
    print(f"  {'deploy':15s} {'skipped (--no-deploy)' if args.no_deploy else 'python3 deploy.py --config ' + config_out.name}")
    if problems.errors:
        sys.exit("\nFix the errors above and re-run.")
    if args.dry_run or base is None:
        return

    print("\n2/5 Copying model files")
    for label, source, destination, kind in assets:
        copy_asset(label, source, destination, kind, args.move)
        make_readable(destination)

    print("\n3/5 Checking model files")
    checks = Problems()
    for label, _, destination, kind in assets:
        check_asset(label, destination, kind, args, checks)
    if not args.grammars and not args.no_itn:
        check_asset("ITN grammars", ROOT / "asr" / "itn-grammars", "dir", args, checks)
    checks.report()
    if checks.errors:
        sys.exit("\nModel files are incomplete; fix the sources and re-run (copied files are kept).")

    print(f"\n4/5 Writing {config_out}")
    config = site_config(args, base)
    write_site_config(config_out, config, "python3 " + " ".join(sys.argv))
    prepare_log_dirs(config)

    print("\n5/5 deploy.py")
    deploy = [sys.executable, str(ROOT / "deploy.py"), "--config", str(config_out)]
    subprocess.run([*deploy, "--check"], check=True, cwd=ROOT)
    if args.no_deploy:
        print(f"\nStaged. Start with: python3 deploy.py --config {config_out.name}")
        return
    subprocess.run([*deploy, *(["--no-build"] if args.no_build else [])], check=True, cwd=ROOT)
    gateway = args.ports[3]
    print(f"\nDone. Gateway: ws://<this-host>:{gateway}/v1/asr  (readiness: curl -fsS http://127.0.0.1:{gateway}/readyz)")
    print(f"Smoke test:  python3 tests/test_gateway.py --config {config_out.name} --wav sample.wav --end close")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(f"setup failed: {error}")
