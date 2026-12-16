# v1 vs v2 through the same deployment at each start pad; WER vs prod non-VAD (col 3)
import csv, json, sys, random, unicodedata, os
SRC = sys.argv[1]; D = sys.argv[2]; OUT = sys.argv[3] if len(sys.argv) > 3 else None
PADS = [0, 80, 160, '160e80']

def norm(s):
    s = unicodedata.normalize('NFC', s or '').replace('़', '').replace('ँ', 'ं')
    s = ''.join(' ' if unicodedata.category(c)[0] in 'PS' or c in '।॥' else c for c in s)
    return ' '.join(s.lower().split())

def ed(a, b):
    if not a: return len(b)
    if not b: return len(a)
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]

rows = list(csv.reader(open(SRC, encoding='utf-8-sig')))[1:]
ref = {r[0]: norm(r[3]) for r in rows}
csv_v1 = {r[0]: norm(r[4]) for r in rows}
raw = {r[0]: r for r in rows}
paths = [r[0] for r in rows]

def load(f):
    out = {}
    for l in open(f, encoding='utf-8'):
        d = json.loads(l); out[d['audio_filepath']] = d.get('text') or ''
    return out

runs = {}
for m, pre in (('v1', 'v1det_s'), ('v2', 'det_s')):
    for p in PADS:
        f = os.path.join(D, f'{pre}{p}.jsonl')
        if os.path.exists(f): runs[(m, p)] = load(f)
runs[('v1-CSV', '-')] = {k: v for k, v in csv_v1.items()}

def per_row(hyp):
    e = {}
    for k in paths:
        if not ref[k]: continue
        rw = ref[k].split(); e[k] = (ed(rw, norm(hyp.get(k, '')).split()), len(rw))
    return e

grp = lambda k: 'recording_*' if os.path.basename(k).startswith('recording_') else 'other'
scored = {key: per_row(h) for key, h in runs.items()}
print(f"{'model':7s} {'pad':>4s} {'WER':>7s} {'rec_*':>7s} {'other':>7s} {'blank|ref':>9s} {'text|refblank':>13s} {'n':>6s}")
for (m, p), e in scored.items():
    tot = lambda s: 100 * sum(x[0] for x in s) / max(1, sum(x[1] for x in s))
    allv = list(e.values())
    g = {n: [v for k, v in e.items() if grp(k) == n] for n in ('recording_*', 'other')}
    h = runs[(m, p)]
    blank = sum(1 for k in e if not norm(h.get(k, '')))
    extra = sum(1 for k in paths if not ref[k] and norm(h.get(k, '')))
    print(f"{m:7s} {str(p):>4s} {tot(allv):7.2f} {tot(g['recording_*']):7.2f} {tot(g['other']):7.2f} {blank:9d} {extra:13d} {len(e):6d}")

def boot(a, b, n=2000):
    ks = [k for k in a if k in b]; random.seed(0)
    d0 = (sum(b[k][0] for k in ks) - sum(a[k][0] for k in ks)) / sum(a[k][1] for k in ks) * 100
    ds = []
    for _ in range(n):
        s = [random.choice(ks) for _ in ks]
        ds.append((sum(b[k][0] for k in s) - sum(a[k][0] for k in s)) / sum(a[k][1] for k in s) * 100)
    ds.sort(); return d0, ds[int(.025 * n)], ds[int(.975 * n)]

print('\nPaired bootstrap, WER delta (negative = second is better), 95% CI')
pairs = [(('v1', p), ('v2', p)) for p in PADS] + [(('v1', 0), ('v1', p)) for p in PADS[1:]] + \
        [(('v2', 0), ('v2', p)) for p in PADS[1:]] + [(('v1', 0), ('v2', p)) for p in PADS[1:]]
pairs += [((m, 160), (m, '160e80')) for m in ('v1', 'v2')]
for a, b in pairs:
    if a in scored and b in scored:
        d0, lo, hi = boot(scored[a], scored[b]); print(f"  {a[0]}@{a[1]} -> {b[0]}@{b[1]}: {d0:+.2f} [{lo:+.2f}, {hi:+.2f}]")

for p in PADS:
    if ('v1', p) in scored and ('v2', p) in scored:
        a, b = scored[('v1', p)], scored[('v2', p)]
        w2 = sum(b[k][0] < a[k][0] for k in a); w1 = sum(a[k][0] < b[k][0] for k in a)
        print(f"  rows pad {p}: v2 better {w2}, v1 better {w1}, tie {len(a) - w1 - w2}")

if OUT:
    with open(OUT, 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f); keys = [k for k in runs if k[0] != 'v1-CSV']
        w.writerow(['audio_filepath', 'file', 'prod_non_vad'] + [f'{m}_pad{p}' for m, p in keys])
        for k in paths: w.writerow([k, os.path.basename(k), raw[k][3]] + [runs[x].get(k, '') for x in keys])
