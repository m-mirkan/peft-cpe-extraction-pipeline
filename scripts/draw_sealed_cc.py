"""Draw the sealed Common Criteria test (50 titles) from the unused part of the real-title pool.

RULE (fixed before the draw, no hand picking):
  pool      = distinct titles of data/benchmarks/reverse_benchmark_dict.json that are not gold titles and not in names.json
  eligible  = pool minus titles with word-set Jaccard >= 0.5 to any gold title, minus titles found in any training/validation file
  strata    = length bin (<=45, 46-80, >80 characters) x list-like (comma, slash, '&' or ' and ' in the title)
  draw      = 50 titles, proportional allocation (largest remainder), random.Random(20261202) inside each stratum
Also writes the titles that stay available for training: eligible minus the sealed titles minus titles with Jaccard >= 0.5
to any sealed title.  The sealed file is inputs only (no labels) and is never used for tuning.

Usage (from the repository root):
  python scripts/draw_sealed_cc.py
"""
import argparse, collections, glob, hashlib, json, os, random, re

ap = argparse.ArgumentParser()
ap.add_argument("--pool", default="data/benchmarks/reverse_benchmark_dict.json")
ap.add_argument("--names", default="data/benchmarks/names.json")
ap.add_argument("--gold", default="data/gold/gold_template.json")
ap.add_argument("--train_glob", default="data/synthetic*/synthetic_*.jsonl")
ap.add_argument("--n", type=int, default=50)
ap.add_argument("--seed", type=int, default=20261202)
ap.add_argument("--out_sealed", default="data/gold/cc_sealed_inputs.json")
ap.add_argument("--out_trainable", default="data/cc_pool/cc_trainable_inputs.json")
a = ap.parse_args()

nm = lambda s: re.sub(r"\s+", " ", s.strip().lower())
toks = lambda s: set(re.findall(r"[a-z0-9]+", s.lower()))
J = lambda x, y: len(x & y) / len(x | y)
lst = lambda t: bool(re.search(r",|/|&| and ", t))
bn = lambda t: "short" if len(t) <= 45 else ("mid" if len(t) <= 80 else "long")

rb = json.load(open(a.pool, encoding="utf-8"))
names = json.load(open(a.names, encoding="utf-8"))
gold = [g["input"] for g in json.load(open(a.gold, encoding="utf-8"))]
known = {nm(t) for t in gold} | {nm(t) for t in names}
pool = list(dict.fromkeys(t for t in rb if nm(t) not in known))
train = set()
for f in glob.glob(a.train_glob):
    for line in open(f, encoding="utf-8"):
        if line.strip():
            train.add(nm(json.loads(line)["input"]))
gt = [toks(g) for g in gold]
elig = [t for t in pool if nm(t) not in train and max(J(toks(t), g) for g in gt) < 0.5]
print("distinct unused", len(pool), "| eligible", len(elig))

strata = collections.defaultdict(list)
for t in elig:
    strata[(bn(t), lst(t))].append(t)
quota = {k: len(v) * a.n / len(elig) for k, v in strata.items()}
alloc = {k: int(x) for k, x in quota.items()}
for k in sorted(quota, key=lambda k: quota[k] - alloc[k], reverse=True)[: a.n - sum(alloc.values())]:
    alloc[k] += 1
rng = random.Random(a.seed)
sealed = []
for k in sorted(strata):
    sealed += rng.sample(sorted(strata[k]), alloc[k])
print("allocation (drawn/available):", {f'{k[0]}/{"list" if k[1] else "single"}': (alloc[k], len(strata[k])) for k in sorted(strata)})

st = [toks(t) for t in sealed]
rest = [t for t in elig if t not in sealed]
trainable = [t for t in rest if max(J(toks(t), s) for s in st) < 0.5]
print("sealed", len(sealed), "| removed from training as near-duplicates of sealed", len(rest) - len(trainable), "| trainable", len(trainable))

for path, data in ((a.out_sealed, sealed), (a.out_trainable, trainable)):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    json.dump(data, open(path, "w", encoding="utf-8"), indent=2, ensure_ascii=False)
print("sha256 of", a.out_sealed, hashlib.sha256(open(a.out_sealed, "rb").read()).hexdigest())
