#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Walk results/<category> and emit docs/inventory.json: one entry per dataset
folder (leaf folder ending in "[id8]"), listing its data files.

A "dataset folder" is a leaf whose basename ends in "]" (the "[id8]" suffix
the fetcher adds). Files inside *_extracted/ subdirs are attributed to the
owning dataset folder. _info.md and the .zip archives themselves are recorded
separately (zips are just containers; we read their extracted contents).
"""
import os, json, sys, re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_EXT = {".csv", ".xlsx", ".xls", ".json", ".xml", ".ods", ".ssv"}  # tabular/structured
DOC_EXT = {".pdf", ".docx", ".doc", ".rtf", ".gif", ".txt", ".md"}     # likely non-data


def norm_ext(name):
    ext = os.path.splitext(name)[1].lower()
    # sanitize artifact: some CSVs got a mangled extension (.ßsv). Treat as csv.
    if ext in (".ßsv", ".ßsv"):
        return ".csv"
    return ext


def dataset_folders(category_root):
    """Yield leaf dataset folders (basename ends with ']')."""
    for dirpath, dirnames, _ in os.walk(category_root):
        base = os.path.basename(dirpath)
        if base.endswith("]") and "[" in base:
            # don't descend into nested dataset folders (there are none, but be safe)
            yield dirpath


def scan_folder(folder):
    files = []
    for dp, dn, fnames in os.walk(folder):
        dn[:] = [d for d in dn if d != "_history"]   # superseded snapshots, see datagovua_fetch.py
        for fn in fnames:
            full = os.path.join(dp, fn)
            rel = os.path.relpath(full, folder).replace("\\", "/")
            ext = norm_ext(fn)
            try:
                size = os.path.getsize(full)
            except OSError:
                size = -1
            if fn in ("_info.md", "_resources.json"):
                kind = "info"
            elif ext == ".zip":
                kind = "archive"
            elif ext in DATA_EXT:
                kind = "data"
            elif ext in DOC_EXT:
                kind = "doc"
            else:
                kind = "other"
            files.append({"rel": rel, "ext": ext, "bytes": size, "kind": kind})
    files.sort(key=lambda f: f["rel"])
    return files


def main():
    category = sys.argv[1] if len(sys.argv) > 1 else "plates"
    croot = os.path.join(ROOT, "results", category)
    out = []
    for folder in sorted(dataset_folders(croot)):
        base = os.path.basename(folder)
        m = re.search(r"\[([0-9a-f]{8})\]$", base)
        ds_id = m.group(1) if m else base[-8:]
        org = os.path.basename(os.path.dirname(folder))
        files = scan_folder(folder)
        data_files = [f for f in files if f["kind"] == "data"]
        out.append({
            "id8": ds_id,
            "org": org,
            "title": re.sub(r"\s*\[[0-9a-f]{8}\]$", "", base),
            "rel_path": os.path.relpath(folder, ROOT).replace("\\", "/"),
            "n_data": len(data_files),
            "data_exts": sorted({f["ext"] for f in data_files}),
            "files": files,
        })
    docs = os.path.join(ROOT, "docs")
    os.makedirs(docs, exist_ok=True)
    dest = os.path.join(docs, "inventory.json")
    with open(dest, "w", encoding="utf-8") as fh:
        json.dump({"category": category, "n_folders": len(out), "folders": out},
                  fh, ensure_ascii=False, indent=1)
    # summary
    exts = {}
    n_data = 0
    for d in out:
        for f in d["files"]:
            if f["kind"] == "data":
                exts[f["ext"]] = exts.get(f["ext"], 0) + 1
                n_data += 1
    print(f"{len(out)} dataset folders, {n_data} data files -> {os.path.relpath(dest, ROOT)}")
    print("data ext counts:", dict(sorted(exts.items(), key=lambda x: -x[1])))
    only_docs = [d["id8"] for d in out if d["n_data"] == 0]
    print(f"folders with 0 data files (doc-only): {len(only_docs)} {only_docs[:10]}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
