# Sort Spell-Correction confusions into word-fix candidates vs rejects.
# python triage_confusions.py confusions.json wordfreq.tsv corpus.txt out.csv
import csv, json, re, sys, unicodedata
from collections import Counter

conf = json.load(open(sys.argv[1], encoding="utf-8"))
freq = Counter()
for line in open(sys.argv[2], encoding="utf-8"):
    w, _, c = line.rstrip("\n").partition("\t")
    freq[unicodedata.normalize("NFC", w)] += int(c)
corpus = [l.strip() for l in open(sys.argv[3], encoding="utf-8") if l.strip()]

RARE, COMMON = 2, 5  # wrong form seen <= RARE times; fix seen >= COMMON times


def ed(a, b):
    d = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        p, d[0] = d[0], i
        for j in range(1, len(b) + 1):
            p, d[j] = d[j], min(d[j] + 1, d[j - 1] + 1, p + (a[i - 1] != b[j - 1]))
    return d[-1]


rows = []
for wrong, fixes in conf.items():
    wrong = unicodedata.normalize("NFC", wrong.strip())
    fix = unicodedata.normalize("NFC", max(fixes.items(), key=lambda x: x[1])[0].strip())
    wt, ft = wrong.split(), fix.split()
    dist = ed(wrong.replace(" ", ""), fix.replace(" ", "")) / max(len(fix.replace(" ", "")), 1)
    pat = re.compile(r"(?<!\S)" + re.escape(wrong) + r"(?!\S)")
    hits = [l for l in corpus if pat.search(l)]
    if not wt or not ft:
        why = "empty"
    elif wrong == fix:
        why = "maps to itself"
    elif re.search(r"[^\u0900-\u097F\s]", wrong + fix):
        why = "punctuation or Latin"
    elif min(freq[t] for t in ft) < COMMON:
        why = "fix is rare in training"
    elif all(freq[t] > RARE for t in wt):
        why = "real word(s)" if len(wt) == 1 else "all words real"
    elif dist > 0.5:
        why = "too different"
    else:
        why = ""
    rows.append([wrong, fix, " ".join(str(freq[t]) for t in wt), " ".join(str(freq[t]) for t in ft),
                 f"{dist:.2f}", len(hits), why or "candidate", hits[0][:120] if hits else ""])

rows.sort(key=lambda r: (r[6] != "candidate", -r[5]))
with open(sys.argv[4], "w", encoding="utf-8-sig", newline="") as f:
    w = csv.writer(f)
    w.writerow(["heard", "fix", "heard_train_count", "fix_train_count", "edit_ratio", "hits_6k", "verdict", "example"])
    w.writerows(rows)
print(Counter(r[6] for r in rows).most_common())
cand = [r for r in rows if r[6] == "candidate"]
print("candidates firing on 6k:", sum(1 for r in cand if r[5]), "total hits", sum(r[5] for r in cand))
for r in cand[:40]:
    print(r[:6])
