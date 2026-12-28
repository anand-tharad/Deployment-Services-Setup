# Word counts over the new-2 training text (non-augmented shar dirs only).
import collections, glob, gzip, json, sys, yaml

cfg = yaml.safe_load(open(sys.argv[1]))
paths = (cfg.get("model") or cfg.get("cfg") or cfg)["train_ds"]["shar_path"]
cnt = collections.Counter()
for p in paths:
    if "offline_aug" in p:
        continue
    for f in sorted(glob.glob(p + "/cuts.*.jsonl.gz")):
        for line in gzip.open(f, "rt", encoding="utf-8"):
            for s in json.loads(line).get("supervisions", []):
                cnt.update((s.get("text") or "").split())
    print(p, sum(cnt.values()), file=sys.stderr, flush=True)
with open(sys.argv[2], "w", encoding="utf-8") as out:
    for w, c in cnt.most_common():
        out.write(f"{w}\t{c}\n")
