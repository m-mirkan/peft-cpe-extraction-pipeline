"""Build the v5 training set into data/synthetic_v5/ and run every safety gate and the label audit.

Run from the repo root (needs data/cpe_index/extracted_cpe_targets.json on your PC):
    python scripts/build_training_data_v5.py
Side runs (different folders, same gates):
    python scripts/build_training_data_v5.py --out_dir data/synthetic_v5_real2 --real_repeat 2
    python scripts/build_training_data_v5.py --out_dir data/synthetic_v5_synonly --no_real

Gates: A gold product/code overlap, B gold title leakage (train and val), S sealed-title leakage (train and val),
C baseline data/synthetic untouched, D label audit (conventions of codebook v1.2 + the 2026-12-03 rules).
Exit code 0 only if all gates pass.
"""
import argparse, hashlib, json, os, re, subprocess, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OLD_DIR = os.path.join("data", "synthetic")
PROTECTED = ("data/synthetic", "data/synthetic_v2", "data/synthetic_v3", "data/synthetic_v4")
GENERIC = {"firmware", "software", "operating system", "os", "system software", "bios"}
HUAWEI_V = re.compile(r"^V\d+R\d+C\d+", re.I)
CLASS_TAIL = re.compile(r"\b(series|software|edition)$", re.I)
# trailing words that are a real part of a component name (reviewed in the v4 audit)
TAIL_OK = re.compile(r"(security|support|control|asa|firmware|system|operating|crypto\w*|library|toolbox|data protection|java card|embedded|dedicated)\s+software$", re.I)


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run(cmd):
    print("\n$", " ".join(cmd))
    return subprocess.run(cmd, cwd=ROOT).returncode


def norm(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def audit(path):
    """Label audit on one jsonl file. Returns (hard_failures, soft_warnings, n_items)."""
    hard, soft, n = [], [], 0
    for ln, line in enumerate(open(path, encoding="utf-8"), 1):
        if not line.strip():
            continue
        r = json.loads(line)
        out = r["output_json"]
        out = json.loads(out) if isinstance(out, str) else out
        inp, ninp = r["input"], norm(r["input"])
        for cl in out["clauses"]:
            items = [(t, "target", [t["version"]]) for t in cl["targets"]] + [(c, "companion", c["versions"]) for c in cl["companions"]]
            for it, role, vers in items:
                n += 1
                prod, vend = it["product"] or "", it["vendor"]
                where = f"{os.path.basename(path)}:{ln} [{role}] {prod!r}"
                for v in vers:
                    if v and v != "-" and re.match(r"^v\d", v) and not HUAWEI_V.match(v):
                        hard.append(f"{where}: leading V in version {v!r}")
                    if v and v != "-" and v.lower() in re.split(r"[\s/_-]+", prod.lower()):
                        hard.append(f"{where}: version {v!r} also inside the product")
                    if v and v != "-" and norm(v) not in ninp:
                        soft.append(f"{where}: version {v!r} not found in the title")
                if vend and re.match(re.escape(vend) + r"[\s\-]", prod, re.I):
                    hard.append(f"{where}: vendor {vend!r} repeated at the start of the product")
                if vend and norm(vend) not in ninp:
                    hard.append(f"{where}: vendor {vend!r} not in the title")
                if CLASS_TAIL.search(prod) and not TAIL_OK.search(prod):
                    soft.append(f"{where}: product ends in a class word")
                if prod.lower() not in GENERIC and "_" not in prod and not all(norm(w) in ninp for w in re.split(r"[\s\-/]+", prod) if norm(w)):
                    soft.append(f"{where}: product not found literally in the title")
    return hard, soft, n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out_dir", default=os.path.join("data", "synthetic_v5"))
    ap.add_argument("--gold", default=os.path.join("data", "gold", "gold_template.json"))
    ap.add_argument("--sealed", default=os.path.join("data", "gold", "cc_sealed_inputs.json"))
    ap.add_argument("--cache", default=os.path.join("data", "cpe_index", "cpe_lookup_cache.json"))
    ap.add_argument("--cpe", default=os.path.join("data", "cpe_index", "extracted_cpe_targets.json"))
    ap.add_argument("--real_labels", default=os.path.join("data", "cc_pool", "cc_labels_final.json"))
    ap.add_argument("--real_val_ids", default=os.path.join("data", "cc_pool", "cc_val_ids.json"))
    ap.add_argument("--real_repeat", type=int, default=1)
    ap.add_argument("--no_real", action="store_true")
    ap.add_argument("--n_train", type=int, default=2200)
    ap.add_argument("--n_val", type=int, default=200)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--no_cpe", action="store_true", help="local test only (NOT for the real build)")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()

    if os.path.normpath(a.out_dir).replace("\\", "/") in PROTECTED:
        sys.exit("REFUSED: out_dir is a protected baseline/v2/v3/v4 folder")
    tr, va = os.path.join(a.out_dir, "synthetic_train.jsonl"), os.path.join(a.out_dir, "synthetic_val.jsonl")
    if os.path.exists(os.path.join(ROOT, tr)) and not a.force:
        sys.exit(f"{tr} already exists; use --force to regenerate")

    old_files = [os.path.join(ROOT, OLD_DIR, n) for n in ("synthetic_train.jsonl", "synthetic_val.jsonl")]
    before = {p: sha(p) for p in old_files if os.path.exists(p)}

    cmd = [sys.executable, "src/generate_synthetic_dataset_v5.py", "--gold", a.gold, "--sealed", a.sealed, "--cache", a.cache,
           "--cpe", a.cpe, "--real_labels", a.real_labels, "--real_val_ids", a.real_val_ids, "--real_repeat", str(a.real_repeat),
           "--n_train", str(a.n_train), "--n_val", str(a.n_val), "--seed", str(a.seed), "--out_dir", a.out_dir]
    cmd += (["--no_cpe"] if a.no_cpe else []) + (["--no_real"] if a.no_real else [])
    if run(cmd):
        sys.exit("GENERATION FAILED")

    ok = True
    rc = run([sys.executable, "-I", "scripts/check_gold_clean.py", "--gold", a.gold, "--records", tr, va,
              "--sources", "src/generate_synthetic_dataset_v5.py"])
    print("Gate A (gold product/code overlap):", "PASS" if rc == 0 else "FAIL"); ok &= rc == 0
    for f in (tr, va):
        rc = run([sys.executable, "-I", "scripts/check_leakage.py", "--gold", a.gold, "--train", f])
        print(f"Gate B (gold title leakage, {os.path.basename(f)}):", "PASS" if rc == 0 else "FAIL"); ok &= rc == 0
    if os.path.exists(os.path.join(ROOT, a.sealed)):
        sealed_tmp = os.path.join(a.out_dir, "_sealed_as_gold.json")   # check_leakage wants {id,input} rows
        json.dump([{"id": f"S{i:02d}", "input": x if isinstance(x, str) else x["input"]} for i, x in
                   enumerate(json.load(open(os.path.join(ROOT, a.sealed), encoding="utf-8")), 1)], open(os.path.join(ROOT, sealed_tmp), "w"))
        for f in (tr, va):
            rc = run([sys.executable, "-I", "scripts/check_leakage.py", "--gold", sealed_tmp, "--train", f])
            print(f"Gate S (sealed title leakage, {os.path.basename(f)}):", "PASS" if rc == 0 else "FAIL"); ok &= rc == 0
    else:
        print("Gate S: sealed file not found -> FAIL"); ok = False
    sealed_tmp_path = os.path.join(ROOT, a.out_dir, "_sealed_as_gold.json")
    if os.path.exists(sealed_tmp_path):
        os.remove(sealed_tmp_path)
    after = {p: sha(p) for p in old_files if os.path.exists(p)}
    print("Gate C (baseline data/synthetic untouched):", "PASS" if before == after else "FAIL"); ok &= before == after

    hard_all, soft_all, n_items = [], [], 0
    for f in (tr, va):
        h, s, n = audit(os.path.join(ROOT, f))
        hard_all += h; soft_all += s; n_items += n
    print(f"\nGate D (label audit, {n_items} items): {len(hard_all)} hard problems, {len(soft_all)} soft warnings")
    for x in hard_all[:25]:
        print("  HARD", x)
    for x in soft_all[:15]:
        print("  soft", x)
    rate = len(soft_all) / max(n_items, 1)
    print(f"  soft-warning rate {rate:.3%} (fails above 2%)")
    ok &= not hard_all and rate <= 0.02

    def inputs(path):
        return {json.loads(l)["input"].strip().lower() for l in open(path, encoding="utf-8") if l.strip()} if os.path.exists(path) else set()
    t, v = inputs(os.path.join(ROOT, tr)), inputs(os.path.join(ROOT, va))
    print(f"\ntrain inputs: {len(t)}  val inputs: {len(v)}  shared train/val: {len(t & v)}")
    ok &= not (t & v)
    n_nvd = sum(1 for l in open(os.path.join(ROOT, a.out_dir, "meta_train.jsonl"), encoding="utf-8") if '"source": "nvd"' in l)
    print(f"NVD-style titles in train: {n_nvd} (needs >= 200 unless --no_cpe)")
    ok &= a.no_cpe or n_nvd >= 200
    print("\nALL GATES PASSED" if ok else "\nSOME GATES FAILED - do not train on this data")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
