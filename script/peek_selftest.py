#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run peek() on one representative file per extension from the inventory."""
import json, os, sys
sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import peek

inv = json.load(open(os.path.join(ROOT, "docs", "inventory.json"), encoding="utf-8"))
picks = {}
for d in inv["folders"]:
    for f in d["files"]:
        if f["kind"] != "data":
            continue
        ext = f["ext"] if f["ext"] != ".ßsv" else ".csv"
        if ext not in picks:
            picks[ext] = os.path.join(ROOT, d["rel_path"], f["rel"].replace("/", os.sep))
fails = 0
for ext, path in sorted(picks.items()):
    print("=" * 90)
    print(f"### {ext}  ->  {os.path.relpath(path, ROOT)}")
    print("=" * 90)
    try:
        rc = peek.peek(path, rows=4)
        if rc not in (0, None):
            fails += 1
    except Exception as e:
        print(f"SELFTEST_FAIL {ext}: {type(e).__name__}: {e}")
        fails += 1
    print()
print(f"\nSELFTEST: {len(picks)} formats, {fails} failures")
sys.exit(1 if fails else 0)
