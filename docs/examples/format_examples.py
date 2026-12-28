"""Format captured exchanges (raw/) into the files the document embeds.

raw/ is filled by capture.py (and the log/startup grabs in README.md) against a
running stack. Values are kept as returned; long message sequences are cut to
representative messages, long payloads in log lines are replaced by "...",
and JSON is indented.
"""
import json
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
RAW = HERE / "raw"
REPO = HERE.parent.parent


def load(name):
    return json.loads((RAW / name).read_text(encoding="utf-8"))


def pretty(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2)


def compact(obj):
    return json.dumps(obj, ensure_ascii=False)


def write(name, text):
    (HERE / name).write_text(text.rstrip() + "\n", encoding="utf-8")


def bodies():
    for name in ["gw_readyz", "asr_ready", "asr_transcribe", "asr_transcribe_diag", "nmt_translate"]:
        write(f"{name}.json", pretty(load(f"{name}.json")["body"]))
    for name in ["gw_healthz", "asr_health", "nmt_health", "nmt_translate_400"]:
        write(f"{name}.json", compact(load(f"{name}.json")["body"]))
    write("gw_error_protocol.json", compact(load("gw_error_protocol.json")))
    write("ct2_stats.json", pretty(json.loads((RAW / "ct2_stats.json").read_text(encoding="utf-8"))))


def at(t):
    return "      " if t is None else f"{t:6.2f}"


def gateway_stream():
    d = load("gw_stream.json")
    msgs = d["messages"]
    partials = [x for x in msgs if x["msg"].get("is_final") is False]
    finals = [x for x in msgs if x["msg"].get("is_final") is True]
    first = partials[0]
    first_tr = next(x for x in partials if x["msg"].get("translation"))
    changes = sum(1 for a, b in zip(partials, partials[1:]) if a["msg"]["translation"] != b["msg"]["translation"])
    frames = round(d["audio_end_t"] / 0.1)
    out = [
        "  t (s)  direction and message",
        '     -> {"type": "session.start", "assessment_id": "doc-example-1", "lang": "hi-IN", "asr_type": "nemotron-streaming"}',
        f"     <- {compact(msgs[0]['msg'])}",
        f"  0.00 -> binary PCM16 frames, 16 kHz mono, 100 ms each, at real-time pace ({frames} frames)",
        f"{at(first['t'])} <- {compact(first['msg'])}",
        f"{at(first_tr['t'])} <- {compact(first_tr['msg'])}",
        f"          ... {len(partials)} partial snapshots in all, one per ASR partial; the English preview changed {changes} times ...",
        f"{at(d['audio_end_t'])} -> " + '{"type": "commit"}',
        f"{at(finals[0]['t'])} <- " + pretty(finals[0]["msg"]).replace("\n", "\n         "),
        "       -> " + '{"type": "close"}',
        f"{at(finals[1]['t'])} <- {compact(finals[1]['msg'])}",
    ]
    write("gw_stream.txt", "\n".join(out))
    write("gw_final.json", pretty(finals[0]["msg"]))


def gateway_other():
    d = load("gw_batch.json")
    m = d["messages"]
    write("gw_batch.txt", "\n".join([
        '-> {"type": "session.start", "assessment_id": "doc-example-3", "lang": "hi-IN", "asr_type": "nemotron-batch"}',
        f"<- {compact(m[0]['msg'])}",
        "-> binary PCM16 frames (6.7 s of audio, sent as fast as possible)",
        '-> {"type": "commit"}',
        f"<- {pretty(m[1]['msg'])}   (0.83 s after commit)".replace("\n", "\n   "),
    ]))
    d = load("gw_stream_close.json")
    fin = [x for x in d["messages"] if x["msg"].get("is_final")]
    write("gw_close_final.json", pretty(fin[-1]["msg"]))


def asr_stream():
    d = load("asr_stream.json")
    msgs = d["messages"]
    by = lambda kind: [x for x in msgs if x["msg"].get("type") == kind]
    itn = next(x for x in by("partial_transcript") if x["msg"]["text"] != x["msg"]["text_no_itn"])
    finals = by("final_transcript")
    f1 = json.loads(json.dumps(finals[0]["msg"]))
    for a in f1.get("attempts", []):
        a["text"] = "... (= text_no_itn) ..."
    out = [
        "  t (s)  direction and message (orchestrator /v1/realtime, no session.update: server defaults)",
        f"  0.00 -> binary PCM16 frames, 100 ms each, at real-time pace",
        f"{at(by('session_started')[0]['t'])} <- {compact(by('session_started')[0]['msg'])}",
        f"{at(itn['t'])} <- {compact(itn['msg'])}",
        f"          ... {len(by('partial_transcript'))} partial_transcript events in all ...",
        f"{at(d['audio_end_t'])} -> " + '{"type": "commit"}',
        f"{at(finals[0]['t'])} <- " + pretty(f1).replace("\n", "\n         "),
        "       -> " + '{"type": "close"}',
    ]
    for x in msgs:
        if x["msg"].get("type") in ("endpoint_detected",) and x["msg"].get("utterance_id") == 2:
            out.append(f"{at(x['t'])} <- {compact(x['msg'])}")
    out.append(f"{at(finals[1]['t'])} <- {compact(finals[1]['msg'])}")
    out.append(f"{at(by('session_ended')[0]['t'])} <- {compact(by('session_ended')[0]['msg'])}")
    write("asr_stream.txt", "\n".join(out))


def shorten(rec):
    rec = dict(rec)
    for k in ("payload",):
        if k in rec:
            rec[k] = "..."
    for k in ("request_received_at", "ts", "level", "logger"):
        rec.pop(k, None)
    return rec


def logs():
    pick = {
        "log_gateway.txt": lambda r: r.get("event") in ("session_started", "stream_final", "gateway.translation_fallback", "session_closed", "websocket.end"),
        "log_nemotron-orchestrator.txt": lambda r: r.get("event") in ("asr_itn_incremental", "asr.websocket.close")
        or (r.get("event") == "asr.websocket.send" and r.get("type") == "final_transcript"),
        "log_nmt-ct2.txt": lambda r: r.get("event") == "translation.backend.response" and str(r.get("backend_request_id", "")).endswith("final0"),
    }
    for name, keep in pick.items():
        lines = []
        for raw in (RAW / name).read_text(encoding="utf-8").splitlines():
            start = raw.find("{")
            if start < 0:
                continue
            try:
                rec = json.loads(raw[start:])
            except json.JSONDecodeError:
                continue
            if keep(rec):
                lines.append(compact(shorten(rec)))
        write(name.replace("log_", "logx_"), "\n".join(lines))


def startup():
    raw = (RAW / "startup_asr.txt").read_text(encoding="utf-8").splitlines()
    keep = [ln for ln in raw if ln[:2].isdigit() or ln.startswith(("[text_normalization]", "[asr] model", "[nemo-speech]"))]
    write("startup_asr.txt", "\n".join(keep))
    raw = (RAW / "startup_nmt.txt").read_text(encoding="utf-8").splitlines()
    keep = [ln for ln in raw if ln[:2].isdigit() and "INFO" not in ln or "loading CTranslate2" in ln]
    write("startup_nmt.txt", "\n".join(keep))


def configs():
    for tag, ref in (("v1", "07648db"), ("v2", "64ecabe")):
        text = subprocess.run(["git", "-C", str(REPO), "show", f"{ref}:config.yaml"],
                              capture_output=True, text=True, encoding="utf-8", check=True).stdout
        write(f"config_{tag}.yaml", text)


if __name__ == "__main__":
    bodies()
    gateway_stream()
    gateway_other()
    asr_stream()
    logs()
    startup()
    configs()
    print("written:", ", ".join(sorted(p.name for p in HERE.iterdir() if p.is_file() and p.suffix in (".json", ".txt", ".yaml"))))
