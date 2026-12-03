"""
Training-data generator v5 (codebook v1.2, unchanged): real Common Criteria titles + controlled synthetic titles.

Built on generate_synthetic_dataset_v4.py (v1 to v4 are left untouched). Same SYSTEM_PROMPT, same record format and
same file names, so train_qwen.py and the notebooks work unchanged.

Why v5 exists (report sections 7.4, 9.4, 9.5): v4 titles were far longer than real Common Criteria titles (median 86
against 56 characters; 19% short against 38%), real list patterns were missing (brand-repeat lists with a trailing
version code, shared-prefix lists, software on a chip) and a few versions kept a leading V.

What is in the training file (all numbers are arguments):
  real      labeled real Common Criteria titles (data/cc_pool/cc_labels_final.json), the validation ids stay out of
            train; repeated --real_repeat times (side run: 1 against 2); --no_real replaces them by synthetic titles
  nvd       about 10%: NVD-style titles in codebook form, mined only from NVD products of the training buckets 10-99
  synthetic the rest: invented vocabulary, drawn from a large candidate pool so that three things match the targets:
              length   35% short (<=45 characters), 30% medium (46-80), 35% long (>80)
              difficulty 35% easy, 40% medium, 25% hard (written rule in difficulty())
              domain   the shares of the real titles (smart card / printer / network / software / other hardware)
            the quotas are met by iterative proportional fitting of sampling weights, then a weighted draw.

Codebook decisions applied (report 9.5): software on a chip -> the certified item named first is the target, the
platform and the chip are companions; E-1.01 style codes go in the version of every model; leading V is stripped from
plain versions; options without a version are noise.

Usage (never writes into data/synthetic*, never reads the sealed labels because there are none):
  python src/generate_synthetic_dataset_v5.py --sample 40 --no_cpe
  python src/generate_synthetic_dataset_v5.py --out_dir data/synthetic_v5
"""
import argparse
import hashlib
import json
import os
import random
import re
import string
from collections import Counter, defaultdict
from typing import Dict, List, Optional, Tuple

import generate_synthetic_dataset_v2 as v2
import generate_synthetic_dataset_v4 as v4
from cpe_resolver import ClauseGroup, CompanionComponent, ExtractedUnit, TOEExtraction
from generate_synthetic_dataset import clean_title_product, format_chatml_record

mk, add_noise, glue, unit, comp, vtext, rand_ver, rand_code = (
    v2.mk, v2.add_noise, v2.glue, v4.unit, v4.comp, v4.vtext, v4.rand_ver, v4.rand_code)

# ---------------------------------------------------------------------------
# Targets (agreed 2026-12-03)
# ---------------------------------------------------------------------------
LENGTH_TARGET = {"short": 0.35, "mid": 0.30, "long": 0.35}
DIFFICULTY_TARGET = {"easy": 0.35, "medium": 0.40, "hard": 0.25}


def length_band(text: str) -> str:
    return "short" if len(text) <= 45 else ("mid" if len(text) <= 80 else "long")


def n_items(ext: TOEExtraction) -> int:
    return sum(len(c.targets) + len(c.companions) for c in ext.clauses)


def difficulty(ext: TOEExtraction, kind: str) -> str:
    """easy: one target, at most 2 items, no companion; hard: 6 or more items or several target vendors or a brand-repeat
    list; medium: everything else."""
    targets = [t for c in ext.clauses for t in c.targets]
    items = n_items(ext)
    vendors = {t.vendor for t in targets if t.vendor}
    if items >= 6 or len(vendors) >= 2 or kind == "brand_repeat":
        return "hard"
    if items <= 2 and not any(c.companions for c in ext.clauses) and len(targets) <= 2:
        return "easy"
    return "medium"


DOMAIN_OF_KIND = {
    "chip_dedsw": "smartcard", "chip_ref": "smartcard", "chip_libs": "smartcard", "chip_rev": "smartcard", "applet": "smartcard",
    "card_os": "smartcard", "bare_chip": "smartcard", "sw_on_chip": "smartcard",
    "mfp": "printer", "mfp_kit": "printer", "mfp_long": "printer", "oem": "printer", "func_rom": "printer",
    "module_table": "printer", "brand_repeat": "printer",
    "network": "network", "series_list": "network", "gateway_sw": "network", "multiword_vendor": "network",
    "shared_prefix_os": "network", "os_for_models": "network",
    "standalone": "software", "brand_version": "software", "edition_patch": "software", "vendor_boundary": "software",
    "release_os": "software", "acronym_suite": "software", "short_sw": "software", "multilingual": "software", "inline": "software",
    "class_strip": "other_hw",
}

REAL_DOMAIN_RULES = [
    ("smartcard", r"\b(ST\d{2}\w+|SLE\s?\d+\w*|P\d{2}[A-Z]\w+|S3[A-Z0-9]{5,}|JCOP|applet|smart ?card|chip|passport|MULTOS|Cosmo|IC Dedicated|microcontroller|IFX_CCI|secure element|TCOS|IAS)\b"),
    ("printer", r"(MFP|multi ?function|printer|bizhub|imageRUNNER|ricoh|kyocera|xerox|konica|sharp|canon|epson|lexmark|\bIM C|\bMX-|TASKalfa|ApeosPort|ECOSYS|AltaLink)"),
    ("network", r"(switch|router|firewall|gateway|junos|\bIOS\b|\bASA\b|VPN|appliance|proxy|sidewinder|fortigate|catalyst|network)"),
]


def real_domain(text: str) -> str:
    for name, rx in REAL_DOMAIN_RULES:
        if re.search(rx, text, re.I):
            return name
    return "software"


# ---------------------------------------------------------------------------
# NVD mining restricted to the training buckets (the v1 loader took every product)
# ---------------------------------------------------------------------------

def nvd_bucket(product_slug: str) -> int:
    return int(hashlib.sha256(product_slug.encode()).hexdigest(), 16) % 100


def load_cpe_families_train_buckets(cpe_path: str, max_entries: int = 1700000):
    """Same mining as generate_synthetic_dataset.load_cpe_families, but products of the NVD dev buckets (0-4) and final
    buckets (5-9) are skipped, so the NVD tests keep fresh products."""
    print(f"[v5] mining NVD families from {cpe_path} (buckets 10-99 only)")
    with open(cpe_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):  # sample file of the repository: {"total": n, "head": [...]}
        data = data.get("head", [])
    hw_families = defaultdict(lambda: defaultdict(list))
    hw_seen, app_seen, os_seen = set(), set(), set()
    apps, oss = [], []
    skipped = 0
    for entry in data[:max_entries]:
        idx = entry.rfind(" - cpe:2.3:")
        if idx == -1:
            continue
        title = entry[:idx].strip()
        if any(ord(ch) > 127 and ch not in "®™" for ch in title):
            continue
        parts = entry[idx + 3:].split(":")
        if len(parts) < 6:
            continue
        part, vendor, product, version = parts[2], parts[3], parts[4], parts[5]
        if "\\" in product or len(product) < 3:
            continue
        if nvd_bucket(product) < 10:
            skipped += 1
            continue
        if part == "h" and (vendor, product) not in hw_seen:
            hw_seen.add((vendor, product))
            v_disp, p_disp = clean_title_product(title, vendor)
            if version not in ("-", "*"):
                p_disp = re.sub(r"\s+" + re.escape(version) + r"$", "", p_disp, flags=re.I).strip()
            toks = p_disp.split()
            if len(toks) >= 2 and any(c.isdigit() for c in toks[-1]) and len(toks[-1]) >= 2:
                hw_families[vendor][" ".join(toks[:-1])].append((product, p_disp, v_disp))
            elif len(toks) == 1 and any(c.isdigit() for c in toks[0]):
                m = re.match(r"^([A-Za-z\-]+)\d", toks[0])
                if m and len(m.group(1)) >= 2:
                    hw_families[vendor][m.group(1)].append((product, p_disp, v_disp))
        elif part == "a" and version not in ("-", "*") and len(version) <= 18:
            if (vendor, product) not in app_seen and len(apps) < 8000:
                app_seen.add((vendor, product))
                v_disp, p_disp = clean_title_product(title, vendor)
                p_disp = re.sub(r"\s+(v|version\s+|release\s+)?" + re.escape(version) + r".*$", "", p_disp, flags=re.I).strip()
                if p_disp and len(p_disp) >= 3 and not any(c.isdigit() for c in p_disp[-3:]):
                    apps.append((v_disp, p_disp, version))
        elif part == "o" and version not in ("-", "*") and not product.endswith("_firmware"):
            if (vendor, product, version) not in os_seen and len(oss) < 5000:
                os_seen.add((vendor, product, version))
                v_disp, p_disp = clean_title_product(title, vendor)
                p_disp = re.sub(r"\s+(v|version\s+|release\s+)?" + re.escape(version) + r".*$", "", p_disp, flags=re.I).strip()
                if p_disp and len(p_disp) >= 3:
                    oss.append((v_disp, p_disp, version))
    fams = [(v, p, m) for v, d in hw_families.items() for p, m in d.items() if len(m) >= 2]
    print(f"[v5] {len(fams)} families, {len(apps)} apps, {len(oss)} OS entries; {skipped} NVD entries of buckets 0-9 skipped")
    return fams, apps, oss


# ---------------------------------------------------------------------------
# Version clean-up (decision: a leading V is stripped from plain versions)
# ---------------------------------------------------------------------------
PLAIN_V = re.compile(r"^[vV](\d[\d.]*[A-Za-z]?)$")


def strip_v(v: str) -> str:
    m = PLAIN_V.match(v.strip())
    return m.group(1) if m else v


def drop_vendor_prefix(vendor, product: str) -> str:
    """'Sidewinder G2 Software' with vendor Sidewinder -> 'G2 Software' (the vendor is its own field)."""
    if vendor:
        m = re.match(re.escape(vendor) + r"[\s\-]+(.+)$", product, re.I)
        if m:
            return m.group(1)
    return product


PRINTER_KINDS = {"mfp", "mfp_kit", "mfp_long", "oem", "func_rom", "module_table", "brand_repeat"}


def drop_unversioned_options(ext: TOEExtraction) -> TOEExtraction:
    """Agreed rule (2026-12-03): options/kits without a version of their own are not extracted."""
    return TOEExtraction(clauses=[ClauseGroup(targets=c.targets, companions=[k for k in c.companions if any(v and v != "-" for v in k.versions)])
                                  for c in ext.clauses])


def vendor_boundary_v5():
    """v4's 'Brand ABC XYZ 1.0' mode put an acronym into the vendor; re-roll those (vendor must be the brand only)."""
    for _ in range(8):
        text, ext = v4.p_vendor_boundary()
        v = ext.clauses[0].targets[0].vendor or ""
        if not re.match(r"^\S+ [A-Z]{3}$", v):
            return text, ext
    raise ValueError("vendor_boundary")


def label_is_bad(ext: TOEExtraction) -> bool:
    """Same hard rules as the build-script audit, applied while generating: a version token inside the product (NVD titles whose
    product the miner mis-split, e.g. '1.0.0 for Jenkins', '12.2SW'), or a product that starts with a version number."""
    for c in ext.clauses:
        for it in list(c.targets) + list(c.companions):
            vers = [it.version] if hasattr(it, "version") else it.versions
            toks = re.split(r"[\s/_-]+", it.product.lower())
            for v in vers:
                if v and v != "-" and v.lower() in toks:
                    return True
            if re.match(r"^\d+(\.\d+)+\w*(\s|$)", it.product):
                return True
    return False


MULTIWORD_VENDORS_OK = {"red hat", "check point", "palo alto networks", "bae systems", "dell emc", "teltonika networks", "trend micro",
                        "juniper networks", "western digital", "sun microsystems", "hewlett packard", "hitachi vantara", "pulse secure",
                        "arista networks", "extreme networks", "d-link systems", "tp-link technologies", "sophos group", "forcepoint llc",
                        "zyxel communications", "citrix systems", "vmware inc", "blue coat", "fuji xerox", "konica minolta"}


def nvd_row_ok(text: str, ext: TOEExtraction) -> bool:
    """The v1 NVD-style mode joins unrelated NVD entries, keeps '(aka com.x.y) for Android' junk and lets product words slip into the
    vendor ('Cisco IOS 12.0'). Keep only clean rows: one vendor, a vendor of at most two words (several only from a short allow list),
    no underscores, no 'aka', no mobile-app junk."""
    if "(aka" in text or re.search(r"for android|application for|[a-z]+_[a-z_]+", text, re.I):
        return False
    vendors = {t.vendor for c in ext.clauses for t in c.targets if t.vendor}
    if len(vendors) > 1:
        return False
    for it in [x for c in ext.clauses for x in list(c.targets) + list(c.companions)]:
        v = it.vendor or ""
        if "_" in v or "(" in v or len(it.product) > 45:
            return False
        if len(v.split()) >= 2 and v.lower() not in MULTIWORD_VENDORS_OK:
            return False
    return True


def fix_versions(ext: TOEExtraction) -> TOEExtraction:
    clauses = []
    for c in ext.clauses:
        ts = [ExtractedUnit(vendor=t.vendor, product=drop_vendor_prefix(t.vendor, t.product), part=t.part, version=strip_v(t.version)) for t in c.targets]
        ks = [CompanionComponent(vendor=k.vendor, product=drop_vendor_prefix(k.vendor, k.product), part=k.part, versions=[strip_v(v) for v in k.versions]) for k in c.companions]
        clauses.append(ClauseGroup(targets=ts, companions=ks))
    return TOEExtraction(clauses=clauses)


# ---------------------------------------------------------------------------
# New patterns (invented vocabulary; real structures of the labeled real titles)
# ---------------------------------------------------------------------------
SW_BASES2 = ["Quorum", "Atlas", "Ember", "Harbor", "Lattice", "Mosaic", "Sentinel", "Tidepool", "Foxglove", "Cobalt Ridge",
             "Willow", "Anvil", "Meridian", "Larkspur", "Granite", "Junebank", "Kestrel", "Saffron", "Ballast", "Origami"]
CLASS_KEEP = ["Server", "Client", "Manager", "Gateway", "Platform", "Console", "Agent", "Portal", "Suite", "Appliance"]
OEM_BRANDS = ["RICOH", "Savin", "Lanier", "nashuatec", "Rex Rotary", "Gestetner", "infotec"]
TRAIL_CODES = ["E-1.01", "E-1.02", "J-1.00", "E-1.00-H", "A-2.00", "G-3.01"]
OPTION_NOISE = [" with Fax Option Type M{n} and HDD Option Type M{n} 320GB", " with Data Security Kit Type {n}", " with FAX Unit and FIPS HDD kit"]
OEM_PREFIX = ["IM C", "MP", "SP", "IM", "Pro C", "SC"]
NEW_OS = ["Velos", "Quartzo", "NimbusCard", "Orlix", "Tamarind"]
NEW_APPLETS = ["PayWallet", "eVisa Pass", "IdentiPass", "KeyVault Card", "MediPass", "TransitPurse"]
NEW_OS_NET = ["Nexus", "Ember", "Vertex", "Quanta", "Stratus"]


def p_short_sw():
    """Short software titles with matched pairs: class words (Server, Client, Gateway ...) stay, Software / Edition go."""
    vendor = random.choice(v4.VB_VENDORS_1 + v4.VB_VENDORS_2)
    base, ver = random.choice(SW_BASES2), rand_ver("plain")
    mode = random.choice(["keep", "keep", "drop_software", "drop_edition", "brand_only"])
    if mode == "keep":
        prod = core = f"{base} {random.choice(CLASS_KEEP)}"
    elif mode == "drop_software":
        prod, core = base, f"{base} Software"
    elif mode == "drop_edition":
        prod, core = base, f"{base} {random.choice(v4.EDITIONS)}"
    else:
        prod = core = base
    show = random.random() < 0.75
    text = f"{vendor + ' ' if show else ''}{core} {vtext(ver)}"
    return add_noise(glue(text, vendor if show else None)), mk([unit(vendor if show else None, prod, "a", ver)])


def p_bare_chip():
    """Chip code with a revision in the title, certification ids are noise (D10, D17)."""
    code = rand_code(random.choice(["LLDDLDD", "LLDDDLDD", "LLDDLLDD"]))
    rev = random.choice(["A01", "B1", "C", "G11", "VB", "A02", "2.1"])
    cert = random.choice(["", "", f" (ANSSI-CC-{random.randint(2015, 2025)}/{random.randint(1, 99):02d})",
                          f" (BSI-DSZ-CC-{random.randint(1000, 1300)}-{random.randint(2018, 2025)})"])
    text = random.choice([f"{code} ({rev})", f"{code} {rev}", f"{code} rev. {rev}"]) + cert
    return text, mk([unit(None, code, "h", rev)])


def p_brand_repeat():
    """OEM brand-repeat lists with a trailing version code that goes on every model (real titles of the printer family)."""
    code = random.choice(TRAIL_CODES)
    mode = random.choice(["repeat", "single_list", "parenthesis"])
    pref = random.choice(OEM_PREFIX)
    models = []
    while len(models) < random.randint(1, 4):
        m = f"{random.randint(1000, 9999)}"
        if m not in models:
            models.append(m)
    noise = random.choice([""] * 3 + OPTION_NOISE).format(n=random.randint(10, 99))
    if mode == "single_list":
        brand = random.choice(OEM_BRANDS)
        models = models + [str(random.randint(1000, 9999))] if len(models) < 2 else models
        names = [f"{pref} {m}" for m in models]
        text = f"{brand} {pref} " + "/".join(models) + f" {code}{noise}"
        return add_noise(text), mk([unit(brand, n, "h", code) for n in names])
    brands = random.sample(OEM_BRANDS, random.randint(2, 5))
    if mode == "repeat":
        models = models[: random.choice([1, 1, 2])]
        parts, units = [], []
        for b in brands:
            for m in models:
                parts.append(f"{b} {pref} {m}")
                units.append(unit(b, f"{pref} {m}", "h", code))
        sep = random.choice([",", ", "])
        return add_noise(sep.join(parts) + f" {code}{noise}"), mk(units)
    # parenthesis: model names of two brands, the brand in parentheses after the list
    pref2 = random.choice(["CS", "TASKalfa", "Pro", "Aficio"])
    b1, b2 = brands[:2]
    nums = models[:3]
    units = [unit(b1, f"{pref} {m}", "h", code) for m in nums] + [unit(b2, f"{pref2} {m}", "h", code) for m in nums]
    t1 = ", ".join(f"{pref} {m}" for m in nums) + f"({b1})"
    t2 = ", ".join(f"{pref2} {m}" for m in nums) + f"({b2})"
    return add_noise(f"{t1}, {t2} {code}{noise}"), mk(units)


def p_shared_prefix_os():
    """'<Vendor> <Family> SG510, SG600 ... running <OS> v6.1': family prefix inherited, OS is a companion (D7)."""
    vendor = random.choice(v4.VB_VENDORS_1 + v4.VB_VENDORS_2)
    fam = random.choice(["ProxyGate", "EdgeWall", "CoreFilter", "NetGuard", "PortSentry"])
    letters = random.choice(["SG", "PX", "EW", "NF"])
    nums = random.sample([300, 400, 510, 600, 810, 900, 1200, 9000], random.randint(3, 5))
    codes = [f"{letters}{n}" for n in nums]
    osn, osv = random.choice(["SGOS", "PXOS", "EWOS", "NGOS"]), rand_ver("plain")
    lst = ", ".join(codes[:-1]) + random.choice([", and ", " and "]) + codes[-1]
    text = f"{vendor} {fam} {lst} {random.choice(['running', 'running', 'with'])} {osn} {vtext(osv)}"
    return add_noise(text), mk([unit(vendor, f"{fam} {c}", "h") for c in codes], [comp(osn, "o", osv)])


def p_sw_on_chip():
    """Software on a chip: the certified item named first is the target; platform and chip are companions."""
    mode = random.choice(["lib_on_chips", "applet_os_chip", "os_chip", "platform_chip"])
    chips = [rand_code("LLDDLDDL") for _ in range(random.choice([1, 2, 2]))]
    rev = random.choice(["-", "-", "B03", "C02", "A01"])
    if mode == "lib_on_chips":
        lib, ver = random.choice(["NesLib", "CryptoLibX", "SecureMath", "Kryptos"]) + random.choice(["", " 2"]), rand_ver("plain")
        vendor = random.choice(["STMicroelectronics", "Infineon", "NXP", None])
        text = f"{vendor + ' ' if vendor else ''}{lib} {vtext(ver)} on " + " and ".join(chips) + ("" if rev == "-" else f" {rev}")
        return text, mk([unit(vendor, lib, "a", ver)], [comp(c, "h", rev) for c in chips])
    if mode == "applet_os_chip":
        app, ver = random.choice(NEW_APPLETS), rand_ver("plain")
        osn, osv = random.choice(NEW_OS), rand_ver("plain")
        text = f"{app} {vtext(ver)} on {osn} {vtext(osv)} on {chips[0]}"
        return text, mk([unit(None, app, "a", ver)], [comp(osn, "o", osv), comp(chips[0], "h")])
    if mode == "os_chip":
        osn = random.choice(NEW_OS) + random.choice([" Identity Card", " Passport", ""])
        n, m = random.randint(1, 3), random.randint(1, 4)
        rel = f"{n}.{random.randint(0, 3)} Release {m}"
        text = f"{osn} Version {rel}{random.choice(['/', ' / ', ' on '])}{chips[0]}"
        return text, mk([unit(None, osn, "o", rel)], [comp(chips[0], "h")])
    plat = random.choice(["LinkUs", "SimGate", "CardBridge", "Tessera"]) + " " + random.choice(["USIM", "eSIM", "SIM"]) + f" {random.choice([64, 128, 256])}k"
    text = f"Java Card Virtual Machine of {plat} platform on {chips[0]}"
    return text, mk([unit(None, plat, "o")], [comp(chips[0], "h")])


def p_os_for_models():
    """'<Vendor> <OS> 18.1R2 for QX10002, QX10008 and QX10016': the OS is the target, the models are companions."""
    vendor = random.choice(v4.VB_VENDORS_1 + v4.VB_VENDORS_2)
    osn = f"{random.choice(NEW_OS_NET)} OS"
    osv = random.choice([f"{random.randint(10, 24)}.{random.randint(1, 4)}R{random.randint(1, 9)}", rand_ver("plain")])
    letters = random.choice(["QX", "RX", "TZ", "MV"])
    codes = [f"{letters}{random.choice([5110, 5120, 5200, 10002, 10008, 10016, 4650, 3400])}{random.choice(['', '-48S', '-32C', '-64C'])}"
             for _ in range(random.randint(2, 5))]
    codes = list(dict.fromkeys(codes))
    if len(codes) < 2:
        codes.append(f"{letters}9999")
    lst = ", ".join(codes[:-1]) + random.choice([" and ", ", and "]) + codes[-1]
    text = f"{vendor} {osn} {osv} for {lst}"
    return add_noise(text), mk([unit(vendor, osn, "o", osv)], [comp(c, "h") for c in codes])


NEW_MAKERS = {
    "short_sw": p_short_sw, "bare_chip": p_bare_chip, "brand_repeat": p_brand_repeat, "shared_prefix_os": p_shared_prefix_os,
    "sw_on_chip": p_sw_on_chip, "os_for_models": p_os_for_models,
}


# ---------------------------------------------------------------------------
# Blocklists: gold (as before) and the sealed CC titles
# ---------------------------------------------------------------------------
TOKEN = re.compile(r"[a-z0-9]+")


class SealedBlock:
    def __init__(self, path: Optional[str]):
        self.titles, self.tokens = [], set()
        if path and os.path.exists(path):
            for t in json.load(open(path, encoding="utf-8")):
                self.titles.append(set(TOKEN.findall(t.lower())))
                self.tokens |= v2.model_tokens(t)
        self.tokens -= v2.GENERIC_OK

    def hit(self, text: str) -> Optional[str]:
        toks = set(TOKEN.findall(text.lower()))
        for tt in self.titles:
            if toks and len(toks & tt) / len(toks | tt) >= 0.7:
                return "sealed title overlap"
        bad = v2.model_tokens(text) & self.tokens
        return f"sealed model code {sorted(bad)[0]}" if bad else None


# ---------------------------------------------------------------------------
# Real labeled titles
# ---------------------------------------------------------------------------

def ext_from_label(gold: dict) -> TOEExtraction:
    clauses = []
    for c in gold["clauses"]:
        ts = [ExtractedUnit(vendor=t["vendor"], product=t["product"], part=t["part"], version=t["version"]) for t in c["targets"]]
        ks = [CompanionComponent(vendor=k["vendor"], product=k["product"], part=k["part"], versions=list(k["versions"])) for k in c["companions"]]
        clauses.append(ClauseGroup(targets=ts, companions=ks))
    return TOEExtraction(clauses=clauses)


def load_real(labels_path: str, val_ids_path: str):
    rows = [r for r in json.load(open(labels_path, encoding="utf-8")) if r.get("include", r["review"] != "ambiguous")]
    val_ids = set(json.load(open(val_ids_path, encoding="utf-8")))
    train = [(r["input"], ext_from_label(r["gold"])) for r in rows if r["id"] not in val_ids]
    val = [(r["input"], ext_from_label(r["gold"])) for r in rows if r["id"] in val_ids]
    return train, val


# ---------------------------------------------------------------------------
# Pool, quotas, selection
# ---------------------------------------------------------------------------

v4.OS_NAMES_V4[:] = ["z/VSE", "z/TPF", "i/OS", "p/OS", "s/390 OS"]   # real-looking OS names (none of them is a gold title)


def build_pool(n_pool: int, gold_path: str, sealed_path: str, cache_path: str, cpe_path: str, use_cpe: bool, stats: Counter, exclude=()):
    block, sealed, nvd = v2.GoldBlocklist(gold_path), SealedBlock(sealed_path), v2.NvdPart(cache_path)
    gold_tok = [set(re.sub(r"[^a-z0-9]+", " ", g["input"].lower()).split()) for g in json.load(open(gold_path, encoding="utf-8"))]
    if use_cpe:
        fams, apps, oss = load_cpe_families_train_buckets(cpe_path)
    else:
        fams, apps, oss = [], [], []
        print("[v5] --no_cpe: NVD-mined modes disabled (local test only)")

    def nvd_style():
        for _ in range(10):
            try:
                return v2.p_standalone(fams, apps, oss, nvd, stats)
            except IndexError:
                continue
        return v4.p_brand_version()

    old = {
        "mfp": lambda: v2.p_mfp(), "mfp_kit": lambda: v2.p_mfp(), "mfp_long": lambda: v2.p_mfp(long_list=True), "oem": v2.p_oem,
        "network": v2.p_network, "chip_libs": v4.p_chip_libs_v3, "inline": v2.p_inline_versions, "applet": v2.p_applet,
        "card_os": v2.p_card_os, "chip_rev": v2.p_chip_rev, "multilingual": lambda: v2.p_multilingual(nvd),
        "chip_dedsw": v4.p_chip_dedsw, "chip_ref": v4.p_chip_ref, "class_strip": v4.p_class_strip, "series_list": v4.p_series_list,
        "gateway_sw": v4.p_gateway_sw, "edition_patch": v4.p_edition_patch, "func_rom": v4.p_func_rom,
        "brand_version": v4.p_brand_version, "multiword_vendor": v4.p_multiword_vendor, "module_table": v4.p_module_table,
        "acronym_suite": v4.p_acronym_suite, "vendor_boundary": vendor_boundary_v5, "release_os": v4.p_release_os,
    }
    makers = dict(old, **NEW_MAKERS)
    # candidate mix: wide on purpose, the quotas below decide what is kept
    w = {k: 1.0 for k in makers}
    for k in NEW_MAKERS:
        w[k] = 2.0
    w["mfp"] = w["mfp_kit"] = 0.5          # Lexmark-style lists dominated v2/v4; keep them rarer
    w["mfp_long"] = 1.2
    w["module_table"] = 0.7
    w["brand_version"] = 0.5               # vendor stays null there; keep it a minority until the vendor rule is settled
    w["oem"] = w["series_list"] = w["shared_prefix_os"] = 2.0   # real list shapes (R010/R015, R002/R030) for hard/long titles
    names, ws = zip(*w.items())
    pool, nvd_pool, seen, attempts = [], [], set(exclude), 0
    n_nvd_pool = n_pool // 3 if (use_cpe or True) else 0
    while (len(pool) < n_pool or len(nvd_pool) < n_nvd_pool) and attempts < (n_pool + n_nvd_pool) * 30:
        attempts += 1
        want_nvd = len(nvd_pool) < n_nvd_pool and (len(pool) >= n_pool or random.random() < 0.25)
        kind = "nvd" if want_nvd else random.choices(names, ws)[0]
        try:
            text, ext = nvd_style() if want_nvd else makers[kind]()
        except (IndexError, ValueError):
            stats["generator_error:" + kind] += 1
            continue
        if text in seen:
            stats["rejected_duplicate"] += 1
            continue
        tt = set(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())
        near_gold = any(len(tt & g) / max(len(tt | g), 1) >= 0.6 for g in gold_tok)   # stricter than gate B (0.7)
        why = block.hit(text, ext) or sealed.hit(text) or ("near_gold" if near_gold else None)
        if why:
            stats["rejected_" + ("sealed" if why.startswith("sealed") else "gold_overlap")] += 1
            continue
        seen.add(text)
        ext = fix_versions(ext)
        if kind in PRINTER_KINDS:
            ext = drop_unversioned_options(ext)
        if label_is_bad(ext):
            stats["rejected_bad_label"] += 1
            continue
        if want_nvd and not nvd_row_ok(text, ext):
            stats["rejected_nvd_junk"] += 1
            continue
        rec = dict(text=text, ext=ext, kind=kind, vendor=(ext.clauses[0].targets[0].vendor if ext.clauses and ext.clauses[0].targets else None), len_band=length_band(text),
                   diff=difficulty(ext, kind), domain=DOMAIN_OF_KIND.get(kind, "software"))
        (nvd_pool if want_nvd else pool).append(rec)
    print(f"[v5] candidate pool: {len(pool)} synthetic, {len(nvd_pool)} NVD-style (clean rows kept)")
    return pool, nvd_pool


def ipf_weights(items: List[dict], targets: Dict[str, Dict[str, float]], iters: int = 60) -> List[float]:
    """Iterative proportional fitting of sampling weights so the weighted marginals meet the targets."""
    w = [1.0] * len(items)
    for _ in range(iters):
        for dim, tgt in targets.items():
            tot = sum(w)
            sums = defaultdict(float)
            for i, it in enumerate(items):
                sums[it[dim]] += w[i]
            for i, it in enumerate(items):
                c = it[dim]
                if sums[c] > 0 and c in tgt:
                    w[i] *= tgt[c] / (sums[c] / tot)
    return w


def weighted_sample(items: List[dict], w: List[float], n: int, vendor_cap: float = 0.035) -> List[dict]:
    """Weighted draw without replacement; no single first-target vendor may hold more than vendor_cap of the titles."""
    keyed = sorted(((random.random() ** (1.0 / max(x, 1e-12)), i) for i, x in enumerate(w)), reverse=True)
    cap = max(12, int(vendor_cap * n))
    used: Counter = Counter()
    out = []
    for _, i in keyed:
        v = items[i].get("vendor")
        if v and used[v] >= cap:
            continue
        used[v] += 1
        out.append(items[i])
        if len(out) == n:
            break
    return out


def marginals(items: List[dict]) -> Dict[str, Dict[str, float]]:
    out = {}
    for dim in ("len_band", "diff", "domain"):
        c = Counter(i[dim] for i in items)
        out[dim] = {k: round(v / len(items), 3) for k, v in sorted(c.items())}
    return out


def to_record(text: str, ext: TOEExtraction) -> dict:
    return format_chatml_record(text, ext)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gold", default="data/gold/gold_template.json")
    ap.add_argument("--sealed", default="data/gold/cc_sealed_inputs.json")
    ap.add_argument("--cache", default="data/cpe_index/cpe_lookup_cache.json")
    ap.add_argument("--cpe", default="data/cpe_index/extracted_cpe_targets.json")
    ap.add_argument("--real_labels", default="data/cc_pool/cc_labels_final.json")
    ap.add_argument("--real_val_ids", default="data/cc_pool/cc_val_ids.json")
    ap.add_argument("--real_repeat", type=int, default=1, help="times the real train titles are repeated (side run: 1 or 2)")
    ap.add_argument("--no_real", action="store_true", help="side run: no real titles, synthetic titles take their place")
    ap.add_argument("--n_train", type=int, default=2200)
    ap.add_argument("--n_val", type=int, default=200)
    ap.add_argument("--n_nvd", type=int, default=230)
    ap.add_argument("--n_nvd_val", type=int, default=20)
    ap.add_argument("--pool_size", type=int, default=15000)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--sample", type=int, default=0)
    ap.add_argument("--no_cpe", action="store_true")
    ap.add_argument("--out_dir", default=None)
    a = ap.parse_args()
    random.seed(a.seed)
    stats: Counter = Counter()

    real_tr, real_va = ([], []) if a.no_real else load_real(a.real_labels, a.real_val_ids)
    # real titles sharing a product or model code with the frozen gold are left out of training (same rule as the synthetic data)
    gblock = v2.GoldBlocklist(a.gold)
    n_before = len(real_tr) + len(real_va)
    real_tr = [(t, e) for t, e in real_tr if not gblock.hit(t, e)]
    real_va = [(t, e) for t, e in real_va if not gblock.hit(t, e)]
    stats["real_dropped_gold_overlap"] = n_before - len(real_tr) - len(real_va)
    print(f"[v5] real titles kept: {len(real_tr)} train + {len(real_va)} val ({stats['real_dropped_gold_overlap']} dropped for gold product/code overlap)")
    n_real_tr = len(real_tr) * a.real_repeat
    n_syn_val = a.n_val - len(real_va) - a.n_nvd_val
    n_syn_tr = a.n_train - n_real_tr - a.n_nvd
    if a.sample:
        n_syn_tr, n_syn_val = a.sample, 0
    pool, nvd_pool = build_pool(max(a.pool_size, 2 * (n_syn_tr + n_syn_val)), a.gold, a.sealed, a.cache, a.cpe, not a.no_cpe, stats, exclude=[t for t, _ in real_tr + real_va])

    # domain targets = shares of the real labeled titles (or an even split when there are none)
    if real_tr or real_va:
        dc = Counter(real_domain(t) for t, _ in real_tr + real_va)
        dom_t = {k: v / sum(dc.values()) for k, v in dc.items()}
    else:
        dom_t = {k: 0.2 for k in ("smartcard", "printer", "network", "software", "other_hw")}
    targets = {"len_band": LENGTH_TARGET, "diff": DIFFICULTY_TARGET, "domain": dom_t}
    w = ipf_weights(pool, targets)
    chosen = weighted_sample(pool, w, n_syn_tr + n_syn_val)
    random.shuffle(chosen)
    syn_tr, syn_va = chosen[:n_syn_tr], chosen[n_syn_tr:]
    nvd_chosen = random.sample(nvd_pool, min(len(nvd_pool), a.n_nvd + a.n_nvd_val)) if nvd_pool else []
    nvd_tr, nvd_va = nvd_chosen[: a.n_nvd], nvd_chosen[a.n_nvd:]

    if a.sample:
        for i, r in enumerate(syn_tr + nvd_tr[:5], 1):
            print(f"--- {i} [{r['kind']} | {r['len_band']} | {r['diff']} | {r['domain']}]\nIN : {r['text']}\nOUT: {r['ext'].model_dump_json()}")
        print("\nsynthetic marginals:", marginals(syn_tr), "\ntargets:", {k: {a_: round(b, 3) for a_, b in v.items()} for k, v in targets.items()})
        print("stats:", dict(stats))
        return
    if not a.out_dir:
        raise SystemExit("give --out_dir (never data/synthetic, synthetic_v2, synthetic_v3 or synthetic_v4) or use --sample N")
    norm = os.path.abspath(a.out_dir).rstrip("/")
    if norm.endswith(("data/synthetic", "data/synthetic_v2", "data/synthetic_v3", "data/synthetic_v4")):
        raise SystemExit("refusing to overwrite baseline / v2 / v3 / v4 data")
    os.makedirs(a.out_dir, exist_ok=True)

    def rows(real, nvd_part, syn):
        out = []
        for t, e in real:
            out.append((to_record(t, e), dict(input=t, kind="real", source="real", len_band=length_band(t), diff=difficulty(e, "real"), domain=real_domain(t))))
        for r in nvd_part:
            out.append((to_record(r["text"], r["ext"]), dict(input=r["text"], kind=r["kind"], source="nvd", len_band=r["len_band"], diff=r["diff"], domain=r["domain"])))
        for r in syn:
            out.append((to_record(r["text"], r["ext"]), dict(input=r["text"], kind=r["kind"], source="synthetic", len_band=r["len_band"], diff=r["diff"], domain=r["domain"])))
        random.shuffle(out)
        return out

    train_rows = rows(real_tr * a.real_repeat, nvd_tr, syn_tr)
    val_rows = rows(real_va, nvd_va, syn_va)
    for name, part in (("train", train_rows), ("val", val_rows)):
        with open(os.path.join(a.out_dir, f"synthetic_{name}.jsonl"), "w", encoding="utf-8") as f:
            for rec, _ in part:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        with open(os.path.join(a.out_dir, f"meta_{name}.jsonl"), "w", encoding="utf-8") as f:
            for _, meta in part:
                f.write(json.dumps(meta, ensure_ascii=False) + "\n")
    summary = {}
    for name, part in (("train", train_rows), ("val", val_rows)):
        metas = [m for _, m in part]
        summary[name] = {"n": len(part), "source": dict(Counter(m["source"] for m in metas))}
        for dim in ("len_band", "diff", "domain"):
            c = Counter(m[dim] for m in metas)
            summary[name][dim] = {k: round(v / len(metas), 3) for k, v in sorted(c.items())}
    json.dump({"args": vars(a), "summary": summary, "synthetic_only_marginals": marginals(syn_tr), "stats": dict(stats)},
              open(os.path.join(a.out_dir, "manifest.json"), "w"), indent=2)
    print(f"[v5] wrote {len(train_rows)} train + {len(val_rows)} val -> {a.out_dir}")
    print("[v5] summary:", json.dumps(summary))
    print("[v5] stats:", dict(stats))


if __name__ == "__main__":
    main()
