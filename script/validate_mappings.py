#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Prove the ETL extractor against real bytes: for every in-scope file, run
extract.extract_file (the SAME code the ETL uses) over a sample and confirm it
yields identifiable vehicle rows (a plausible plate, or a VIN for the plate-less
registry variant). Writes docs/validation.json and exits non-zero on any FAIL,
so the DB is never built on a source we can't actually parse.

  PASS  sample yields rows with a plate (or VIN)
  WARN  rows parsed but no plate/VIN in sample (low value, still loadable)
  FAIL  nothing extracted / read error  -> must be fixed before ETL
"""
import json, os, sys, glob
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import extract
from normalize import norm_plate, clean, plausible_plate

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 60 was too small: one file (e446a3a1) lists its plate-less trolleybus depot
# rows FIRST, so a 60-row window saw no plate and reported WARN on a file whose
# 171 real plates the ETL loads correctly. The window has to outrun a leading
# block of junk rows, and 500 rows costs nothing on any source we have.
SAMPLE = 500


def validate_file(id8, fo, kind):
    res = {"id8": id8, "rel": fo["rel"], "kind": kind, "status": "PASS",
           "detail": "", "n": 0, "n_plate": 0, "n_vin": 0, "sample": []}
    try:
        rows = list(extract.extract_file(id8, fo, kind, limit=SAMPLE))
    except Exception as e:
        res["status"] = "FAIL"; res["detail"] = f"{type(e).__name__}: {e}"; return res
    res["n"] = len(rows)
    if not rows:
        res["status"] = "FAIL"
        res["detail"] = "extractor yielded 0 rows (no resolvable header/plate?)"
        return res
    for r in rows:
        if plausible_plate(norm_plate(r.get("plate"))):
            res["n_plate"] += 1
            if len(res["sample"]) < 3:
                res["sample"].append({k: v for k, v in r.items() if clean(v)})
        if clean(r.get("vin")):
            res["n_vin"] += 1
    if res["n_plate"] == 0 and res["n_vin"] == 0:
        res["status"] = "WARN"
        res["detail"] = "parsed rows but no plate/VIN in sample"
    return res


def main():
    out, nf = [], {"PASS": 0, "WARN": 0, "FAIL": 0}
    for rp in sorted(glob.glob(os.path.join(ROOT, "docs", "folders", "*.json"))):
        rep = json.load(open(rp, encoding="utf-8"))
        if not rep.get("in_scope"):
            continue
        kind = rep.get("dataset_kind")
        for fo in rep.get("files", []):
            if not fo.get("in_scope"):
                continue
            r = validate_file(rep["id8"], fo, kind)
            out.append(r); nf[r["status"]] += 1
    json.dump({"summary": nf, "results": out},
              open(os.path.join(ROOT, "docs", "validation.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    print(f"in-scope files: PASS {nf['PASS']}  WARN {nf['WARN']}  FAIL {nf['FAIL']}")
    for r in out:
        if r["status"] == "FAIL":
            print(f"  FAIL {r['id8']} {r['rel']} :: {r['detail']}")
    for r in out:
        if r["status"] == "WARN":
            print(f"  WARN {r['id8']} {r['rel']} :: {r['detail']}")
    return 1 if nf["FAIL"] else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
