#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Column-coverage sweep: for EVERY in-scope source file, enumerate the columns that
really exist in the bytes and classify each one as

  mapped   -> extract.py routes it to a canonical field that etl.py stores
  ignored  -> deliberately dropped, with a recorded reason (resolve.IGNORE)
  lost     -> present in the source, mapped to nothing, no reason recorded

`lost` is the deliverable. POWER_KWT in reestrtz02.07.2026.csv was found by
accident; this finds the rest by construction.

Mirrors extract.py's per-kind routing exactly (including the municipal
value-detected plate column overriding the header), so a column is only called
`mapped` if the ETL genuinely reads it.

  python script/coverage.py            # all in-scope files -> docs/coverage.json
  python script/coverage.py --kind municipal_fleet
"""
import os, sys, json, glob, argparse, traceback
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import reader, extract, resolve
from catalog import real_path
from etl import COLS, TABLE_FOR

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# canonical fields etl.py::build_row actually persists, per kind. A column can
# resolve to a canonical that no table column stores — that is still a loss, so
# classify against the DB, not against the extractor's vocabulary.
STORED = {k: set(COLS[t]) | {"plate", "vin", "brand", "model", "color", "kind",
                             "make_year", "oper_name", "dep", "body", "purpose",
                             "fuel", "brand_model"}
          for k, t in TABLE_FOR.items()}
# fields build_row reads out of rec but that never reach a column
DROPPED_BY_LOADER = {"stolen"}          # const tag from _json_explicit, unused


def headers_registry(path, ext, fo):
    """Raw header cells of a ;-delimited registry/stolen CSV."""
    enc = fo.get("encoding") or reader.detect_encoding(path)
    with open(path, "r", encoding=enc, errors="replace", newline="") as f:
        import csv
        r = csv.reader(f, delimiter=";")
        for _ in range(fo.get("header_row") or 0):
            next(r, None)
        return next(r, None) or []


def headers_json(path):
    """Union of keys over the first records — big carrier files are streamed."""
    recs = reader.json_head(path, n=25) if os.path.getsize(path) > 5_000_000 \
        else list(reader.iter_json(path, limit=25))
    seen = []
    for rec in recs:
        for k in rec:
            if k not in seen:
                seen.append(k)
    return seen


def sweep_municipal(path, ext, fo):
    """Per-sheet classification mirroring extract.py::_municipal."""
    out = []
    if ext == ".json":
        for rec in reader.iter_json(path, limit=25):
            cols = list(rec.keys())
            out.append(("<json>", cols, {c: resolve.resolve_header(c) for c in cols}, None))
            break
        return out
    sheets = [None]
    if ext in (".xlsx", ".xls", ".ods"):
        sheets = reader.sheet_names(path, ext)
        want = fo.get("sheet")
        if want and want in sheets:
            sheets = [want]
    for sh in sheets:
        sample = list(reader.raw_rows(path, ext, fo.get("encoding"), None, sh, limit=60))
        if not sample:
            continue
        hidx, cmap = resolve.detect_header(sample)
        data_start = (hidx + 1) if hidx is not None else 0
        pcol = extract._plate_col_by_value(sample, data_start)
        if pcol is not None:
            cmap = {ci: c for ci, c in cmap.items() if c != "plate"}
            cmap[pcol] = "plate"
        if "plate" not in cmap.values():
            out.append((sh, [], {}, "sheet skipped: no plate column resolved"))
            continue
        hdr = sample[hidx] if hidx is not None else []
        cols = [str(c) for c in hdr]
        per = {}
        for ci, name in enumerate(cols):
            per[f"[{ci}] {name}"] = cmap.get(ci)
        out.append((sh, list(per), per, None))
    return out


def classify(name, canon, kind):
    if canon and canon in STORED[kind] and canon not in DROPPED_BY_LOADER:
        return "mapped"
    if canon:
        return "lost"      # resolved to a field the loader never stores
    k = resolve.nkey(name.split("] ", 1)[-1] if name.startswith("[") else name)
    if not k:
        return "blank"
    # resolve.IGNORE is the MUNICIPAL resolver's list — it is the only place a
    # dropped column has a recorded reason. Applying it to the fixed government
    # schemas would excuse columns nothing ever decided to drop (it silently
    # pardoned carrier's licstatus/vhclstatus/certdatefrom via 'status'/'datefrom').
    if kind == "municipal_fleet":
        for pat in resolve.IGNORE:
            if pat in k:
                return "ignored"
    return "lost"


def sweep_file(id8, fo, kind):
    path = real_path(id8, fo["rel"])
    rec = {"id8": id8, "rel": fo["rel"], "kind": kind, "sheets": [], "error": None}
    if not path or not os.path.exists(path):
        rec["error"] = "unresolvable path"
        return rec
    ext = extract._norm_ext(fo["ext"])
    try:
        if kind == "municipal_fleet":
            groups = sweep_municipal(path, ext, fo)
        elif kind == "carrier":
            groups = [("<json>", headers_json(path), None, None)]
        elif kind == "stolen":
            groups = [("<json>", headers_json(path), None, None)] if ext == ".json" \
                else [(None, headers_registry(path, ext, fo), None, None)]
        else:
            groups = [(None, headers_registry(path, ext, fo), None, None)]
    except Exception as e:
        rec["error"] = f"{type(e).__name__}: {e}"
        return rec

    cmap_static = {"national_registry": extract.REG_MAP, "stolen": extract.STOLEN_MAP,
                   "carrier": extract.CARRIER_MAP}.get(kind)
    for sh, cols, per, note in groups:
        g = {"sheet": sh, "note": note, "mapped": [], "ignored": [], "lost": [], "blank": []}
        for name in cols:
            canon = per[name] if per is not None else cmap_static.get(reader.nkey(name))
            g[classify(name, canon, kind)].append(
                name if canon is None else f"{name} -> {canon}")
        rec["sheets"].append(g)
    return rec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--kind", nargs="*")
    ap.add_argument("--out", default=os.path.join(ROOT, "docs", "coverage.json"))
    a = ap.parse_args()

    results = []
    for rp in sorted(glob.glob(os.path.join(ROOT, "docs", "folders", "*.json"))):
        rep = json.load(open(rp, encoding="utf-8"))
        if not rep.get("in_scope"):
            continue
        kind = rep.get("dataset_kind")
        if kind not in TABLE_FOR or (a.kind and kind not in a.kind):
            continue
        for fo in rep.get("files", []):
            if not fo.get("in_scope"):
                continue
            r = sweep_file(rep["id8"], fo, kind)
            results.append(r)
            n_lost = sum(len(s["lost"]) for s in r["sheets"])
            if n_lost or r["error"]:
                print(f"  {kind[:4]} {r['id8']} {r['rel'][:50]:50} lost={n_lost}"
                      f"{' ERR ' + r['error'] if r['error'] else ''}", flush=True)

    # roll up: which distinct column names are lost, and where
    lost = {}
    for r in results:
        for s in r["sheets"]:
            for c in s["lost"]:
                lost.setdefault((r["kind"], c), []).append(f"{r['id8']}:{r['rel']}")
    json.dump({"files": results,
               "lost_columns": [{"kind": k, "column": c, "n_files": len(v),
                                 "examples": v[:5]}
                                for (k, c), v in sorted(lost.items(), key=lambda kv: -len(kv[1]))]},
              open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    print(f"\n{len(results)} in-scope files swept -> {a.out}")
    print(f"{len(lost)} distinct LOST columns:\n")
    for (k, c), v in sorted(lost.items(), key=lambda kv: -len(kv[1]))[:60]:
        print(f"  {len(v):5} files  [{k[:4]}] {c}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
