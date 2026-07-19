#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Resolve report file references to REAL paths on disk via docs/inventory.json
(which was built from os.walk, so its paths are exact). Reports are written by
agents and may carry normalised apostrophes/slashes, so never trust their paths
for I/O — match by normalised rel and return the inventory's real path.
"""
import json, os, functools

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _norm_rel(rel):
    return (rel or "").replace("\\", "/").replace("’", "'").replace("`", "'").lower().strip()


@functools.lru_cache(maxsize=1)
def _index():
    inv = json.load(open(os.path.join(ROOT, "docs", "inventory.json"), encoding="utf-8"))
    idx = {}
    for d in inv["folders"]:
        files = {}
        for f in d["files"]:
            files[_norm_rel(f["rel"])] = f["rel"]
            # also index by basename so an odd subdir spelling still resolves
            files.setdefault(os.path.basename(_norm_rel(f["rel"])), f["rel"])
        idx[d["id8"]] = {"rel_path": d["rel_path"], "files": files}
    return idx


def real_path(id8, file_rel):
    """Absolute path to the file, or None if it isn't in the inventory."""
    folder = _index().get(id8)
    if not folder:
        return None
    key = _norm_rel(file_rel)
    real = folder["files"].get(key) or folder["files"].get(os.path.basename(key))
    if not real:
        return None
    return os.path.join(ROOT, folder["rel_path"], real.replace("/", os.sep))


def folder_path(id8):
    folder = _index().get(id8)
    return os.path.join(ROOT, folder["rel_path"]) if folder else None
