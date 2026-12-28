"""Stream every audio file in a folder to two gateways (or one) and write a text report of the finals.

    python gateway/scripts/compare_gateways.py <folder> \
        --a ws://spark-d341:9416/v1/asr --a-name spark \
        --b ws://127.0.0.1:15020/v1/asr --b-name prod --b-parallel 1

    python gateway/scripts/compare_gateways.py <folder> --a ws://127.0.0.1:15020/v1/asr --a-name prod

Writes <out>/<clip>_<name>.jsonl (every event) and <out>/finals_<a>_vs_<b>.txt (finals_<a>.txt with one gateway).
Clips already holding a final are skipped, so a rerun resumes. --report-only rebuilds the text file.
See gateway/README.md (Comparing two gateways).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

import websockets

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gateway_client import pcm_from_file, send_pcm  # noqa: E402

AUDIO = {".wav", ".mp3", ".m4a", ".flac", ".ogg", ".webm", ".aac"}


def events(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


def has_final(path: Path) -> bool:
    return any(e.get("is_final") is True for e in events(path))


async def stream(url: str, audio: Path, out: Path, args) -> str:
    """One session: start, paced audio, commit, wait for the final (or close / timeout)."""
    pcm = pcm_from_file(audio)
    t0 = time.monotonic()
    status = "no final"
    with out.open("w", encoding="utf-8") as f:
        def log(e: dict) -> None:
            f.write(json.dumps(e, ensure_ascii=False) + "\n"); f.flush()
        try:
            async with websockets.connect(url, max_size=None, open_timeout=20) as ws:
                await ws.send(json.dumps({"type": "session.start", "assessment_id": audio.stem, "lang": args.lang,
                                          "asr_type": "nemotron-streaming", "endpointing": False}))
                log(json.loads(await ws.recv()))
                final = asyncio.Event()

                async def rx():
                    try:
                        async for raw in ws:
                            e = json.loads(raw); log(e)
                            if e.get("is_final") is True or e.get("type") == "error":
                                final.set()
                    except websockets.ConnectionClosed:
                        final.set()

                task = asyncio.create_task(rx())
                await send_pcm(ws, pcm, "nemotron-streaming", args.chunk_ms)
                await ws.send(json.dumps({"type": "commit"}))
                try:
                    await asyncio.wait_for(final.wait(), timeout=args.timeout)
                except asyncio.TimeoutError:
                    status = f"timeout {args.timeout:.0f}s"
                task.cancel()
        except Exception as error:  # noqa: BLE001 -- recorded, the run goes on
            log({"_client_error": repr(error)})
            status = "error " + repr(error)[:120]
    if has_final(out):
        status = "final"
    return f"{status} ({time.monotonic() - t0:.0f}s)"


async def run_target(name: str, url: str, clips: list[Path], out_dir: Path, parallel: int, args) -> None:
    gate = asyncio.Semaphore(parallel)

    async def one(audio: Path):
        out = out_dir / f"{audio.stem}_{name}.jsonl"
        if has_final(out) and not args.force:
            return
        async with gate:
            print(f"[{name}] {audio.name}: {await stream(url, audio, out, args)}", flush=True)

    await asyncio.gather(*(one(c) for c in clips))


def pick(clip: str, out_dir: Path, name: str) -> list[dict]:
    """The finals, or else the last partial marked as such."""
    ev = events(out_dir / f"{clip}_{name}.jsonl")
    finals = [e for e in ev if e.get("is_final") is True]
    if finals:
        return finals
    partials = [e for e in ev if e.get("is_final") is False]
    if not partials:
        err = next((e["_client_error"] for e in ev if "_client_error" in e), "")
        return [{"_note": "NO OUTPUT " + err}]
    e = dict(partials[-1]); e.setdefault("raw_text", e.get("text", ""))
    e["_note"] = "NO FINAL; last partial shown (no ITN/punctuation, no final translation)"
    return [e]


def report(clips: list[Path], out_dir: Path, names: list[str], urls: dict) -> Path:
    """Side by side for two names; the finals alone for one."""
    w = max(len(n) for n in names)
    pair = len(names) == 2
    lines = [("SIDE BY SIDE  " if pair else "FINALS  ") + "   ".join(f"{n} = {urls.get(n, '')}" for n in names), ""]
    totals = {"clips": 0, "same_asr": 0, **{n: 0 for n in names}}
    jsonl = {n: [] for n in names}
    for clip in (c.stem for c in clips):
        ev = {n: pick(clip, out_dir, n) for n in names}
        totals["clips"] += 1
        for name in names:
            totals[name] += any("_note" not in e for e in ev[name])
            jsonl[name] += [e for e in ev[name] if "_note" not in e]
        lines += ["=" * 100, clip, "=" * 100]
        n = max(len(ev[name]) for name in names)
        for k in range(n):
            row = {name: ev[name][k] if k < len(ev[name]) else {} for name in names}
            if n > 1:
                lines.append(f"-- utterance {k + 1}")
            for name, e in row.items():
                if e.get("_note"):
                    lines.append(f"{name.upper():<{w}} NOTE            : {e['_note']}")
            for field, label in (("text", "text"), ("raw_text", "raw_text"),
                                 ("translation", "translation"), ("raw_translation", "raw_translation")):
                for name, e in row.items():
                    lines.append(f"{name.upper():<{w}} {label:<16}: {e.get(field, '')}")
            if pair:
                x, y = row.values()
                same = bool(x.get("raw_text")) and x.get("raw_text") == y.get("raw_text")
                totals["same_asr"] += same and k == 0
                lines.append("same ASR (raw_text): " + ("YES" if same else "NO"))
        lines.append("")
    summary = f"clips {totals['clips']}   finals: " + ", ".join(f"{n} {totals[n]}" for n in names)
    if pair:
        summary += f"   identical ASR: {totals['same_asr']}"
    lines[1:1] = [summary, ""]
    for name in names:
        lines += ["", "#" * 100, f"{name.upper()}  {urls.get(name, '')}  is_final JSON", "#" * 100]
        lines += [json.dumps(e, ensure_ascii=False) for e in jsonl[name]]
    path = out_dir / ("finals_" + "_vs_".join(names) + ".txt")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig", newline="\r\n")  # BOM + CRLF for Notepad
    return path


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("folder", type=Path)
    p.add_argument("--a", required=True, help="first gateway URL")
    p.add_argument("--a-name", default="a")
    p.add_argument("--a-parallel", type=int, default=4)
    p.add_argument("--b", help="second gateway URL; omit to stream to --a only")
    p.add_argument("--b-name", default="b")
    p.add_argument("--b-parallel", type=int, default=1)
    p.add_argument("--out", type=Path, help="default: <folder>/compare_<a>_vs_<b>, or <folder>/finals_<a> with one gateway")
    p.add_argument("--timeout", type=float, default=60, help="seconds to wait for the final after commit")
    p.add_argument("--chunk-ms", type=int, default=200)
    p.add_argument("--lang", default="hi-IN")
    p.add_argument("--force", action="store_true", help="re-run clips that already have a final")
    p.add_argument("--report-only", action="store_true")
    args = p.parse_args()
    targets = [(args.a_name, args.a, args.a_parallel)]
    if args.b:
        if args.a_name == args.b_name:
            p.error("--a-name and --b-name must differ: each names its output files")
        targets.append((args.b_name, args.b, args.b_parallel))
    names = [t[0] for t in targets]

    clips = sorted((f for f in args.folder.iterdir() if f.suffix.lower() in AUDIO), key=lambda f: f.stat().st_size)
    if not clips:
        sys.exit(f"no audio files in {args.folder}")
    out_dir = args.out or args.folder / (f"compare_{names[0]}_vs_{names[1]}" if args.b else f"finals_{names[0]}")
    out_dir.mkdir(parents=True, exist_ok=True)
    if not args.report_only:
        print(f"{len(clips)} clips, shortest first -> {out_dir}", flush=True)

        async def run_all():
            await asyncio.gather(*(run_target(n, url, clips, out_dir, par, args) for n, url, par in targets))
        asyncio.run(run_all())
    print(report(sorted(clips, key=lambda f: f.name), out_dir, names, {n: url for n, url, _ in targets}))


if __name__ == "__main__":
    main()
