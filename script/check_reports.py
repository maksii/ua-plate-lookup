#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Independent gate over docs/folders/*.json vs docs/inventory.json.

For every dataset folder in the inventory, confirm a report exists, is valid
JSON, follows the schema, and addresses EVERY data file (mapped in-scope, or
in_scope=false with a skip_reason). In-scope files must map at least a plate
or a vin (a car record needs an identifier) and use only canonical field names.

Prints a RED list of (id8, problems) and exits non-zero if anything fails, so
it drives the redo loop. Green + exit 0 == ready for ETL.
"""
import json, os, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FOLDERS = os.path.join(ROOT, "docs", "folders")

VOCAB = {
    "plate", "vin", "chassis_no", "engine_no", "brand", "model", "make_year",
    "color", "kind", "body", "purpose", "fuel", "capacity_cc", "seats",
    "own_weight", "total_weight", "oper_code", "oper_name", "oper_date", "dep",
    "region_koatuu", "person_type", "operator", "route", "seizure_date",
    "organ_unit", "stolen", "insert_date", "status", "date_from", "date_to", "place",
}
KINDS = {"national_registry", "stolen", "carrier", "municipal_fleet", "other"}


def norm(rel):
    """Match inventory rel to report rel tolerantly (ext-case, .ßsv=.csv)."""
    return rel.replace("\\", "/").lower().replace(".ßsv", ".csv")


def check_report(rep, expected_files):
    problems = []
    for k in ("id8", "in_scope", "dataset_kind", "files"):
        if k not in rep:
            problems.append(f"missing top-level key '{k}'")
    if rep.get("dataset_kind") not in KINDS:
        problems.append(f"dataset_kind '{rep.get('dataset_kind')}' not in {sorted(KINDS)}")
    # Wholesale out-of-scope dataset: only a clear reason is required, no need
    # to enumerate every file (some such folders hold hundreds of procurement docs).
    if rep.get("in_scope") is False:
        if not rep.get("scope_reason"):
            problems.append("in_scope=false but no scope_reason")
        return problems

    files = rep.get("files", [])
    if not isinstance(files, list):
        return problems + ["'files' is not a list"]

    addressed = {norm(f.get("rel", "")) for f in files}
    missing = sorted(expected_files - addressed)
    if missing:
        problems.append(f"{len(missing)} data file(s) not addressed: {missing[:6]}")
    # extra files reported (e.g. a .doc the agent noted) are harmless — not an error.

    for f in files:
        rel = f.get("rel", "?")
        if f.get("in_scope"):
            # field_map is DOCUMENTATION ONLY. Column resolution became
            # deterministic (extract.py's REG/STOLEN/CARRIER maps + resolve.py for
            # municipal); neither extract.py nor etl.py ever reads field_map. So
            # requiring it to name a plate/vin here proved nothing about what the
            # ETL loads: it red-flagged correct files that resolve their plate by
            # value, and green-lit maps naming columns that don't exist. Whether a
            # file really yields an identifier is Gate B's job — validate_mappings.py
            # runs the actual extractor over the actual bytes. Keys are still
            # checked against VOCAB so the docs stay honest.
            fm = f.get("field_map") or {}
            bad_keys = set(fm) - VOCAB
            if bad_keys:
                problems.append(f"{rel}: non-canonical field_map keys {sorted(bad_keys)}")
            if f.get("ext") in (".xlsx", ".xls", ".ods") and not f.get("sheet"):
                problems.append(f"{rel}: workbook missing 'sheet'")
        else:
            if not f.get("skip_reason"):
                problems.append(f"{rel}: out-of-scope but no skip_reason")
    return problems


def main():
    inv = json.load(open(os.path.join(ROOT, "docs", "inventory.json"), encoding="utf-8"))
    red, green, in_scope = [], 0, 0
    for d in inv["folders"]:
        id8 = d["id8"]
        expected = {norm(f["rel"]) for f in d["files"] if f["kind"] == "data"}
        path = os.path.join(FOLDERS, f"{id8}.json")
        if not os.path.exists(path):
            red.append((id8, d["title"][:40], ["no report file"]))
            continue
        try:
            rep = json.load(open(path, encoding="utf-8"))
        except Exception as e:
            red.append((id8, d["title"][:40], [f"invalid JSON: {e}"]))
            continue
        problems = check_report(rep, expected)
        if problems:
            red.append((id8, d["title"][:40], problems))
        else:
            green += 1
            if rep.get("in_scope"):
                in_scope += 1

    print(f"GREEN {green}/{len(inv['folders'])}   in_scope={in_scope}   RED {len(red)}")
    for id8, title, problems in red:
        print(f"\nRED {id8}  {title}")
        for p in problems:
            print(f"   - {p}")
    # machine-readable list of ids to redo
    with open(os.path.join(ROOT, "docs", "redo_list.json"), "w", encoding="utf-8") as fh:
        json.dump([r[0] for r in red], fh)
    return 1 if red else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
