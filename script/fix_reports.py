#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Deterministic post-orchestration patches for the 8 folders the checklist
flagged, decided by direct inspection of the files (see notes per fix). Kept as
a script (not hand-edits) so the whole flow stays repeatable: re-running the
workflow + this script reproduces green reports. Idempotent.
"""
import json, os, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
F = os.path.join(ROOT, "docs", "folders")


def load(id8):
    return json.load(open(os.path.join(F, f"{id8}.json"), encoding="utf-8"))


def save(id8, rep):
    json.dump(rep, open(os.path.join(F, f"{id8}.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)


def dataset_oos(id8, reason):
    """Whole dataset has no plate-keyed data -> out of scope."""
    rep = load(id8)
    rep["in_scope"] = False
    rep["dataset_kind"] = "other"
    rep["scope_reason"] = reason
    rep["files"] = []
    save(id8, rep)


def find_file(rep, sub):
    for fo in rep.get("files", []):
        if sub.lower() in fo.get("rel", "").lower():
            return fo
    raise KeyError(f"no file matching {sub!r} in {rep['id8']}")


def file_oos(id8, sub, reason):
    """One file in an otherwise-in-scope folder is not plate-keyed."""
    rep = load(id8)
    fo = find_file(rep, sub)
    fo["in_scope"] = False
    fo["skip_reason"] = reason
    fo["field_map"] = {}
    save(id8, rep)


def dataset_in(id8, kind, reason, files):
    """Re-scope a dataset back IN. dataset_oos() wipes files=[], so a folder that
    was wrongly excluded needs its file entries reinstated, not just the flag
    flipped. `files` is [(rel, ext, sheet)]; sheet may be None.
    Idempotent: an existing entry for the same rel is updated, never duplicated."""
    rep = load(id8)
    rep["in_scope"] = True
    rep["dataset_kind"] = kind
    rep["scope_reason"] = reason
    for rel, ext, sheet in files:
        try:
            fo = find_file(rep, rel)
        except KeyError:
            fo = {"rel": rel, "ext": ext}
            rep.setdefault("files", []).append(fo)
        fo.update(in_scope=True, ext=ext, sheet=sheet, skip_reason=None)
    save(id8, rep)


def reclassify(id8, kind, reason=None):
    rep = load(id8)
    rep["dataset_kind"] = kind
    if reason:
        rep["scope_reason"] = reason
    save(id8, rep)


def file_map(id8, sub, field_map, sheet=None, delimiter=None, header_row=0,
             layout="flat", quirks=""):
    """Set/repair a file's mapping so it becomes ingestable."""
    rep = load(id8)
    rep["in_scope"] = True
    fo = find_file(rep, sub)
    fo["in_scope"] = True
    fo["skip_reason"] = None
    fo["field_map"] = field_map
    fo["header_row"] = header_row
    fo["layout"] = layout
    if sheet is not None:
        fo["sheet"] = sheet
    if delimiter is not None:
        fo["delimiter"] = delimiter
    if quirks:
        fo["quirks"] = quirks
    save(id8, rep)


FIXES = [
    # --- whole datasets with no plate/VIN anywhere (not lookup-able) ---
    ("dataset", "c66338d4", "sole data file (1.xlsx) is 0 bytes (empty download)"),
    # d4a10da4 was here as out-of-scope "no plate/VIN". Its own report notes said
    # the opposite ("Only Автобус sheet contains license plates") — see dataset_in below.
    ("dataset", "2891bae5", "route-level schedule table (route/operator/brand); no plate/VIN column"),
    ("dataset", "d573aee9", "route-level schedule tables (route/operator/brand summary); no plate/VIN column"),
    # --- single files to drop inside otherwise-good folders ---
    ("file_oos", "a14945df", "vehicles.csv",
     "header truncated (starts at 'model'); no vehicleNumber/plate column"),
    ("file_oos", "94c0af10", "spetstekhnika-kp-mukachivske-kar-ieroupravlinnia.xlsx",
     "spec-equipment list (name/year/count); no plate column"),
    # --- confirmed plate-less by extractor (inspected): drop the file ---
    ("file_oos", "54b4e521", "movableproperty.csv",
     "communal movable-property inventory (VIN only, no plate); not plate-lookup-able"),
    ("file_oos", "63757932", "vidomosti-pro-transportni-zasobi-iaki-obslugovuiut-pasazhirski-avtobusni-marshruti.csv",
     "route table (route/operator/brand); no plate column"),
    ("file_oos", "63757932", "vidomosti-pro-transportni-zasobi-iaki-obslugovuiut-pasazhirski-avtobusni-marshruti-1.csv",
     "route table (route/operator/brand); no plate column"),
    ("file_oos", "94c0af10", "mekhanizmi-mmkp-rbu.ods", "mechanisms list (name/maker); no plate"),
    ("file_oos", "94c0af10", "perelik-avtom-tekhniki-stanom-na-sichen-rbu-2022.xlsx", "spec-equipment list (name/count); no plate"),
    ("file_oos", "94c0af10", "perelik-spetstransportu-mmkp-rbu-2020.xlsx", "spec-equipment list (name only); no plate"),
    ("file_oos", "94c0af10", "spetstekhnika-mmkp-remontno-budivelne-upravlinnia.xlsx", "spec-equipment list (name only); no plate"),
]

# 7dbe77fe: agent mislabelled the border-crossing e-queue as 'carrier'. It is
# really per-crossing vehicle sightings (vehicleNum plate, brand, type) — route
# it through the municipal resolver so the plates load.
RECLASSIFY = [("7dbe77fe", "municipal_fleet",
               "border-crossing e-queue: per-vehicle sightings (plate, brand, type)")]


def main():
    for fx in FIXES:
        if fx[0] == "dataset":
            dataset_oos(fx[1], fx[2])
        elif fx[0] == "file_oos":
            file_oos(fx[1], fx[2], fx[3])
    for id8, kind, reason in RECLASSIFY:
        reclassify(id8, kind, reason)

    # 030cb1f6: communal-property .xls where "Номер" holds state plates ("д.н. 00122").
    file_map("030cb1f6", "СМУ Транспортні засоби", {
        "plate": "Номер",
        "kind": "Характеристика об'єкта",
        "model": "Модель",
        "make_year": "Рік випуску (будівництва)",
    }, sheet="СМУ транспортні засоби", header_row=0,
        quirks="plate values prefixed 'д.н.'/'д/н' (=держ. номер); old special-equipment plates")

    # 50771ba3: standard municipal vehicles.csv; vehicleNumber column exists (often 'null').
    file_map("50771ba3", "25383769_vehicles.csv", {
        "plate": "vehicleNumber", "vin": "vehicleVin", "kind": "bodyType",
        "brand": "brand", "model": "model", "make_year": "year",
        "operator": "agencyName", "route": "routeId", "seats": "capacity",
    }, delimiter=",", header_row=0,
        quirks="vehicleNumber/vehicleVin frequently 'null'; such rows drop at ETL")

    # d4a10da4: was excluded as "no plate/VIN", but the report's OWN notes field
    # said "Only Автобус sheet contains license plates (Державний номер)". The
    # scope_reason described the Тролейбус/Трамвай sheets (inventory numbers, no
    # plates) and wrongly generalised it to the whole workbook. The Автобус sheet
    # nests a real vehicle table (Державний номер | Марка, модель | сидячих місць)
    # beside the route table. No new parsing needed: naming the sheet is enough —
    # detect_header finds row 1 and _plate_col_by_value locks onto col 6, yielding
    # 483 rows, 483 with a plausible plate.
    dataset_in("d4a10da4", "municipal_fleet",
               "Автобус sheet carries per-vehicle plates (Державний номер) beside the "
               "route table; Тролейбус/Трамвай sheets are inventory-number rosters only",
               [("1-vidomosti-pro-transportni-zasobi.xls", ".xls", "Автобус")])

    print("applied", len(FIXES) + len(RECLASSIFY) + 3, "fixes")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
