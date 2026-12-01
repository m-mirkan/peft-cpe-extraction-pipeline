"""NVD-grounded fresh test: titles whose true CPE is known, for Stage 1 AND end-to-end scoring.

Every item is one entry of the NVD dictionary file ("<title> - cpe:2.3:..."), so the true part, vendor, product and
version are known without hand labeling.

Product-level split (fixed forever): bucket = sha256(product) % 100.
  buckets 0-4  -> DEV pool    (used now: scores and errors may be read to improve the resolver and the data design)
  buckets 5-9  -> FINAL pool  (sealed: built and run once, at the very end, never used to tune anything)
  buckets 10-99 -> training pool (the only NVD products any future training data may use)
So a test product can never be in a future training set, whatever the generator does. Products that were already used in
any existing training or validation file are excluded as well (the old adapters have seen them), and so are gold titles.
At most --per_vendor items per vendor, so a vendor with thousands of products cannot dominate.

  build : python scripts/nvd_fresh_test.py build --pool dev --n 300 --cpe data/cpe_index/extracted_cpe_targets.json \
              --train data/synthetic*/synthetic_train.jsonl --val data/synthetic*/synthetic_val.jsonl
          writes data/gold/nvd_dev_inputs.json (titles, for infer_and_resolve.py --input_file) and nvd_dev_truth.json
  score : python scripts/nvd_fresh_test.py score --truth data/gold/nvd_dev_truth.json --pred name=outputs/file.json [--pred ...]
          prints, per model: Stage 1 and end to end P / R / F1 with a 95% bootstrap interval, by part (h/a/o), exact titles.

Stage 1 key = (part, product slug, version slug). End-to-end key = (part, vendor, product, version) of the resolver output,
an exact CPE match. "Lenient" Stage 1 also accepts a product that is a whole-word prefix of the NVD product or the reverse
(for example securemail for securemail_suite); it is reported separately and never replaces the strict number.
"""
import argparse
import hashlib
import json
import random
import re
import sys
from collections import Counter, defaultdict


def slug(s):
    s = (s or "-").lower().replace("®", "").replace("™", "").replace("\\", "")
    s = re.sub(r"\s+", "_", s.strip())
    s = re.sub(r"_-_", "_", s)
    if re.match(r"^v\d", s):
        s = s[1:]
    return s or "-"


def bucket(product):
    return int(hashlib.sha256(product.encode()).hexdigest(), 16) % 100


def used_products(paths):
    seen = set()
    for p in paths:
        for line in open(p, encoding="utf-8"):
            if not line.strip():
                continue
            st = json.loads(json.loads(line)["output_json"])
            for cl in st["clauses"]:
                for t in cl["targets"]:
                    seen.add(slug(t["product"]))
                for c in cl["companions"]:
                    seen.add(slug(c["product"]))
    return seen


def build(a):
    gold_inputs = {r["input"].strip().lower()
                   for r in json.load(open(a.gold, encoding="utf-8")) if r.get("input")}
    used = used_products((a.train or []) + (a.val or []))
    by_product = defaultdict(list)
    for entry in json.load(open(a.cpe, encoding="utf-8")):
        i = entry.rfind(" - cpe:2.3:")
        if i == -1:
            continue
        title, cpe = entry[:i].strip(), entry[i + 3:]
        f = cpe.split(":")
        if len(f) < 6:
            continue
        part, vendor, product, version = f[2], f[3], f[4], f[5]
        if part not in ("h", "a", "o") or version in ("*", "") or not title.isascii():
            continue
        if not (12 <= len(title) <= 110) or title.lower() in gold_inputs:
            continue
        by_product[(part, vendor, product)].append((title, version))
    cands = []
    lo, hi = {"dev": (0, 5), "final": (5, 10)}[a.pool]
    for (part, vendor, product), vs in by_product.items():
        if not (lo <= bucket(product) < hi):
            continue
        if slug(product) in used or len(product) < 3:
            continue
        # one entry per product; prefer a versioned one
        vs.sort(key=lambda x: (x[1] == "-", x[0]))
        cands.append((part, vendor, product, vs[0][1], vs[0][0]))
    rnd = random.Random(a.seed)
    rnd.shuffle(cands)
    # stratify: hardware / application / OS in the proportions of the gold set (54 / 24 / 22)
    quota = {"h": round(a.n * 0.54), "a": round(a.n * 0.24)}
    quota["o"] = a.n - quota["h"] - quota["a"]
    picked, cnt, per_vendor = [], Counter(), Counter()
    for c in cands:
        if cnt[c[0]] < quota[c[0]] and per_vendor[c[1]] < a.per_vendor:
            picked.append(c)
            cnt[c[0]] += 1
            per_vendor[c[1]] += 1
        if len(picked) == a.n:
            break
    truth = [{"id": f"{dict(dev='D', final='F')[a.pool]}{i + 1:03d}", "input": t, "part": p, "vendor": v, "product": pr, "version": ver}
             for i, (p, v, pr, ver, t) in enumerate(picked)]
    json.dump([x["input"] for x in truth], open(a.out_inputs, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    json.dump(truth, open(a.out_truth, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    print(f"{a.pool} pool: {len(truth)} titles ({dict(cnt)}); {len(cands)} candidate products in this pool after excluding {len(used)} used product slugs")


def prf(tp, npred, ngold):
    p = tp / npred if npred else 0.0
    r = tp / ngold if ngold else 0.0
    return p, r, (2 * p * r / (p + r) if p + r else 0.0)


def lenient_eq(a, b):
    return a == b or a.startswith(b + "_") or b.startswith(a + "_")


def items_of(p):
    st = p.get("extracted_structure") or {"clauses": []}
    out = []
    for cl in st.get("clauses", []):
        for u in cl.get("targets", []):
            out.append((u["part"], slug(u["product"]), slug(u.get("version", "-"))))
        for c in cl.get("companions", []):
            for v in (c.get("versions") or ["-"]):
                out.append((c["part"], slug(c["product"]), slug(v)))
    return out


def per_title(t, p):
    items = items_of(p)
    g1 = (t["part"], slug(t["product"]), slug(t["version"]))
    hit1 = g1 in items
    hitl = any(i[0] == g1[0] and i[2] == g1[2] and lenient_eq(i[1], g1[1]) for i in items)
    cp = [(c["part"], c["vendor"], c["product"], slug(c["version"])) for c in p.get("cpes", [])]
    g2 = (t["part"], t["vendor"], t["product"], slug(t["version"]))
    hit2 = g2 in cp
    return dict(hit1=hit1, hitl=hitl, hit2=hit2, n1=len(items), n2=len(cp),
                ex1=hit1 and len(items) == 1, ex2=hit2 and len(cp) == 1)


def f1_of(rows, hit, n):
    tp = sum(r[hit] for r in rows)
    return prf(tp, sum(r[n] for r in rows), len(rows))


def score(a):
    import random
    truth = json.load(open(a.truth, encoding="utf-8"))
    for t in truth:  # NVD escapes special characters (\+ \( \/); compare on the unescaped form
        t["product"] = t["product"].replace("\\", "")
        t["version"] = t["version"].replace("\\", "")
    for spec in a.pred:
        name, path = spec.split("=", 1)
        preds = {p["input"]: p for p in json.load(open(path, encoding="utf-8"))}
        rows = [per_title(t, preds.get(t["input"], {})) for t in truth]
        print(f"\n== {name}  ({len(preds)} predictions for {len(truth)} titles)")
        rnd = random.Random(7)
        for label, hit, n, ex in (("Stage 1 strict   (part, product, version)", "hit1", "n1", "ex1"),
                                  ("Stage 1 lenient  (product prefix allowed)", "hitl", "n1", "ex1"),
                                  ("End to end       (part, vendor, product, version)", "hit2", "n2", "ex2")):
            P, R, F = f1_of(rows, hit, n)
            bs = sorted(f1_of([rows[rnd.randrange(len(rows))] for _ in rows], hit, n)[2] for _ in range(500))
            print(f"  {label}: P {P:.2f}  R {R:.2f}  F1 {F:.2f}  [95% {bs[12]:.2f}-{bs[487]:.2f}]  exact titles {sum(r[ex] for r in rows)}/{len(rows)}")
        for part in ("h", "a", "o"):
            idx = [i for i, t in enumerate(truth) if t["part"] == part]
            sub = [rows[i] for i in idx]
            if sub:
                print(f"  part {part} ({len(sub)} titles): stage 1 F1 {f1_of(sub, 'hit1', 'n1')[2]:.2f}, end to end F1 {f1_of(sub, 'hit2', 'n2')[2]:.2f}")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--cpe", default="data/cpe_index/extracted_cpe_targets.json")
    b.add_argument("--gold", default="data/gold/gold_template.json")
    b.add_argument("--train", nargs="*", default=[])
    b.add_argument("--val", nargs="*", default=[])
    b.add_argument("--pool", choices=["dev", "final"], default="dev")
    b.add_argument("--final_run", action="store_true", help="required to build the sealed FINAL pool")
    b.add_argument("--n", type=int, default=300)
    b.add_argument("--per_vendor", type=int, default=2)
    b.add_argument("--seed", type=int, default=2026)
    b.add_argument("--out_inputs", default=None)
    b.add_argument("--out_truth", default=None)
    s = sub.add_parser("score")
    s.add_argument("--truth", default="data/gold/nvd_dev_truth.json")
    s.add_argument("--pred", action="append", required=True, help="name=path, repeat for several models")
    a = ap.parse_args()
    if a.cmd == "build":
        if a.pool == "final" and not a.final_run:
            sys.exit("The FINAL pool is sealed: build it only at the very end, with --final_run")
        a.out_inputs = a.out_inputs or f"data/gold/nvd_{a.pool}_inputs.json"
        a.out_truth = a.out_truth or f"data/gold/nvd_{a.pool}_truth.json"
    build(a) if a.cmd == "build" else score(a)


if __name__ == "__main__":
    sys.exit(main())
