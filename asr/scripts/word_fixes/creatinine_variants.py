# Word-fix rows mapping creatinine misspellings to क्रिएटिनिन. See WORD_FIXES.md.
# python creatinine_variants.py wordfreq.tsv > rows.tsv
import itertools, re, sys, unicodedata

CANON = "क्रिएटिनिन"
ONSET = ["क्र", "कैर", "केर", "कर"]
VOWEL1 = ["", "ि", "ी", "े", "ै", "ें", "िए", "िये", "ीए", "ए"]
STOP = ["ट", "ट्र"]
VOWEL2 = ["", "ि", "ी", "े"]
TAIL = ["न", "निन", "नीन", "नाइन", "नाईन", "नेन", "निनन", "ाइन", "िन", "ीन"]
SEEN_ELSEWHERE = ["थ्रेटनिन"]  # seen in the 6k outputs, outside the pattern
MAX_TRAIN = 2  # more often than this in training = a real word, left alone

nfc = lambda s: unicodedata.normalize("NFC", s)
freq = {}
for line in open(sys.argv[1], encoding="utf-8"):
    w, _, c = line.rstrip("\n").partition("\t")
    freq[nfc(w)] = freq.get(nfc(w), 0) + int(c)

forms = {nfc("".join(p)) for p in itertools.product(ONSET, VOWEL1, STOP, VOWEL2, TAIL)}
forms = {w for w in forms if not re.search("[\u093e-\u094c]{2}", w)}  # two vowel signs in a row
forms |= {nfc(w) for w in SEEN_ELSEWHERE}
for w in sorted(forms):
    if w != CANON and freq.get(w, 0) <= MAX_TRAIN:
        print(f"{w}\t{CANON}")
skipped = sorted(w for w in forms if freq.get(w, 0) > MAX_TRAIN)
print("left alone (real words):", " ".join(f"{w}={freq[w]}" for w in skipped), file=sys.stderr)
