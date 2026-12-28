# Pad-content comparison (zero vs noise vs dither); WER vs prod non-VAD (col 3).
# python compare_noise_pads.py combined_transcripts.csv run_dir [out.csv]
import csv, json, os, random, sys, unicodedata


def norm(s):  # same normalisation as compare_pads.py
    s = unicodedata.normalize("NFC", s or "").replace("़", "").replace("ँ", "ं")
    s = "".join(" " if unicodedata.category(c)[0] in "PS" or c in "।॥" else c for c in s)
    return " ".join(s.lower().split())


def ed(a, b):
    if not a or not b:
        return len(a) or len(b)
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]


SRC, D = sys.argv[1], sys.argv[2]
OUT = sys.argv[3] if len(sys.argv) > 3 else None
RUNS = ["zero160_80", "white70_160_80", "white60_160_80", "pink60_160_80", "nopad_dither1",
        "earlier_det_s160e80"]  # last: 2026-12-11 run, older image, retry 1.5 (cross-check only)

rows = list(csv.reader(open(SRC, encoding="utf-8-sig")))[1:]
ref = {r[0]: norm(r[3]) for r in rows}
paths = [r[0] for r in rows]


def load(f):
    return {json.loads(l)["audio_filepath"]: json.loads(l) for l in open(f, encoding="utf-8")}


runs = {n: load(os.path.join(D, n + ".jsonl")) for n in RUNS if os.path.exists(os.path.join(D, n + ".jsonl"))}
# Score raw ASR: newer runs carry ITN in "text", older runs only have "text".
text = {n: {k: v.get("text_no_itn") or v.get("text") or "" for k, v in r.items()} for n, r in runs.items()}
common = [k for k in paths if all(k in t for t in text.values())]


def per_row(hyp):
    return {k: (ed(ref[k].split(), norm(hyp[k]).split()), len(ref[k].split())) for k in common if ref[k]}


def wer(e, keys=None):
    v = [e[k] for k in (e if keys is None else keys)]
    return 100 * sum(x[0] for x in v) / sum(x[1] for x in v) if v else float("nan")


grp = lambda k: "rec" if os.path.basename(k).startswith("recording_") else "other"
scored = {n: per_row(t) for n, t in text.items()}
print(f"clips scored: {len(common)} (with a reference: {sum(1 for k in common if ref[k])})")
print(f"{'setup':16s} {'WER':>6s} {'rec_*':>6s} {'other':>6s} {'blank|ref':>9s} {'text|blank':>10s} {'retried':>7s}")
for n, e in scored.items():
    rec = [k for k in e if grp(k) == "rec"]
    oth = [k for k in e if grp(k) == "other"]
    blank = sum(1 for k in e if not norm(text[n][k]))
    extra = sum(1 for k in common if not ref[k] and norm(text[n][k]))
    retried = sum(1 for k in common if runs[n][k].get("retried"))
    print(f"{n:16s} {wer(e):6.2f} {wer(e, rec):6.2f} {wer(e, oth):6.2f} {blank:9d} {extra:10d} {retried:7d}")


def boot(a, b, n=2000):
    ks = list(a)
    random.seed(0)
    d = lambda s: (sum(b[k][0] for k in s) - sum(a[k][0] for k in s)) / sum(a[k][1] for k in s) * 100
    ds = sorted(d([random.choice(ks) for _ in ks]) for _ in range(n))
    return d(ks), ds[int(0.025 * n)], ds[int(0.975 * n)]


base = "zero160_80"
if base in scored:
    print("\nvs zero pad (negative = better), paired bootstrap 95% CI; rows better/worse/changed text")
    for n in scored:
        if n == base:
            continue
        d0, lo, hi = boot(scored[base], scored[n])
        a, b = scored[base], scored[n]
        better = sum(b[k][0] < a[k][0] for k in a)
        worse = sum(b[k][0] > a[k][0] for k in a)
        changed = sum(norm(text[n][k]) != norm(text[base][k]) for k in common)
        print(f"  {n:16s} {d0:+.2f} [{lo:+.2f}, {hi:+.2f}]  better {better}  worse {worse}  changed {changed}")

if OUT:
    with open(OUT, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["audio_filepath", "file", "prod_non_vad"] + list(text))
        for k in common:
            w.writerow([k, os.path.basename(k), next(r[3] for r in rows if r[0] == k)] + [text[n][k] for n in text])
