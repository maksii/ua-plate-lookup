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


def file_add(id8, rel, ext, sheet=None, quirks=""):
    """A file that appeared in an already-characterised in-scope folder on a
    later fetch (monthly registry export, a council's new roster). Adds the entry
    if missing and marks it in-scope; the extractor resolves columns itself
    (field_map is documentation only, see check_reports.py). Idempotent."""
    rep = load(id8)
    try:
        fo = find_file(rep, rel)
    except KeyError:
        fo = {"rel": rel}
        rep.setdefault("files", []).append(fo)
    fo.update(ext=ext, in_scope=True, skip_reason=None, sheet=sheet)
    if quirks:
        fo["quirks"] = quirks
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


# (id8, rel, ext, sheet) — municipal files added by later fetches; each one was
# peeked and passed gate B (validate_mappings.py) before being listed here.
NEW_FILES = [
    # 2026-08-25 refetch. Standard vehicles.csv template (Вараш, II half 2026).
    ("b67f08fe", "vehicles_2026_ii.csv", ".csv", None),
    # Fastiv: two more zips of the same 'vehicles' sheet workbook.
    ("29320365", "vidomosti-pro-transportni-zasobi-iaki-obslugovuiut-pasazhirski-avtobusni-marshruti-prevezennia_extracted/"
                 "Відомості про транспортні засоби, які обслуговують пасажирські автобусні маршрути превезення/vehicles.xlsx.xlsx", ".xlsx", "vehicles"),
    ("29320365", "vidomosti-pro-transportni-zasobi-iaki-obslugovuiut-pasazhirski-avtobusni-marshruti-prevezennia-2_extracted/"
                 "Відомості про транспортні засоби, які обслуговують пасажирські автобусні маршрути превезення/vehicles.xlsx.xlsx", ".xlsx", "vehicles"),
    # Kovel: route roster with the whole fleet of a route in ONE cell
    # ('БАЗ, А079.14, АС 5258 ВВ, 20/19 | ...'); extract.py splits it into one
    # row per plate via normalize.find_plates.
    ("68893cef", "vidomosti-pro-transportni-zasobi.xls", ".xls", "Лист1"),
    # NOT added (inspected 2026-08-25):
    #   d573aee9/p-17-dani-pro-transportni-zasobi-stanom-na-cherven-2026.xlsx —
    #     route table (route/operator/graphs/'Марка ТЗ (пасажиромісткість)'), no
    #     plate column; dataset stays out of scope.
    #   c66338d4/1.xlsx — still a 0-byte download upstream.
]


# Byte-identical second downloads of a resource (sha1-verified against the
# base copy on 2026-08-25): the first mirror run fetched three datasets twice
# because CKAN's page order was unstable and unique() treated the existing file
# as a collision (both fixed in datagovua_fetch.py). Their rows were already
# deduplicated by row_hash; they are excluded from the ETL so a rebuild does
# not read them again. NOT in this list: the 130 carrier snapshots that data.gov.ua
# no longer publishes — those are distinct content and stay in scope.
TWINS = [
    ("0ffd8b75", "reestrtz2022-4.zip", "reestrtz2022.zip"),
    ("0ffd8b75", "reestrtz2023-2.zip", "reestrtz2023.zip"),
    ("0ffd8b75", "reestrtz2024-2.zip", "reestrtz2024.zip"),
    ("0ffd8b75", "reestrtz2025-2.zip", "reestrtz2025.zip"),
    ("0ffd8b75", "tz_opendata_z01012013_po31122013-2.zip", "tz_opendata_z01012013_po31122013.zip"),
    ("0ffd8b75", "tz_opendata_z01012014_po31122014-2.zip", "tz_opendata_z01012014_po31122014.zip"),
    ("0ffd8b75", "tz_opendata_z01012015_po31122015-2.zip", "tz_opendata_z01012015_po31122015.zip"),
    ("0ffd8b75", "tz_opendata_z01012016_po31122016-2.zip", "tz_opendata_z01012016_po31122016.zip"),
    ("0ffd8b75", "tz_opendata_z01012017_po31122017-2.zip", "tz_opendata_z01012017_po31122017.zip"),
    ("0ffd8b75", "tz_opendata_z01012018_po01012019-2.zip", "tz_opendata_z01012018_po01012019.zip"),
    ("0ffd8b75", "tz_opendata_z01012019_po01012020-2.zip", "tz_opendata_z01012019_po01012020.zip"),
    ("0ffd8b75", "tz_opendata_z01012020_po01012021-2.zip", "tz_opendata_z01012020_po01012021.zip"),
    ("0ffd8b75", "tz_opendata_z01012021_po01012022-2.zip", "tz_opendata_z01012021_po01012022.zip"),
    ("3f5c6632", "vehicles-1-15.zip", "vehicles-1.zip"),
    ("3f5c6632", "vehicles-18-3.zip", "vehicles-18.zip"),
    ("3f5c6632", "vehicles-19-2.zip", "vehicles-19.zip"),
    ("3f5c6632", "vehicles-2-12.zip", "vehicles-2.zip"),
    ("3f5c6632", "vehicles-20-3.zip", "vehicles-20.zip"),
    ("3f5c6632", "vehicles-21-3.zip", "vehicles-21.zip"),
    ("3f5c6632", "vehicles-22-3.zip", "vehicles-22.zip"),
    ("3f5c6632", "vehicles-25-2.zip", "vehicles-25.zip"),
    ("3f5c6632", "vehicles-26-2.zip", "vehicles-26.zip"),
    ("3f5c6632", "vehicles-27-3.zip", "vehicles-27.zip"),
    ("3f5c6632", "vehicles-28-2.zip", "vehicles-28.zip"),
    ("3f5c6632", "vehicles-29-2.zip", "vehicles-29.zip"),
    ("3f5c6632", "vehicles-3-13.zip", "vehicles-3.zip"),
    ("3f5c6632", "vehicles-30-2.zip", "vehicles-30.zip"),
    ("3f5c6632", "vehicles-31-2.zip", "vehicles-31.zip"),
    ("3f5c6632", "vehicles-32-2.zip", "vehicles-32.zip"),
    ("3f5c6632", "vehicles-33-2.zip", "vehicles-33.zip"),
    ("3f5c6632", "vehicles-35.zip", "vehicles.zip"),
    ("3f5c6632", "vehicles-6-11.zip", "vehicles-6.zip"),
    ("3f5c6632", "vehicles-8-9.zip", "vehicles-8.zip"),
    ("3f5c6632", "vehicles-9-7.zip", "vehicles-9.zip"),
    ("ec82763e", "transportni-zasobi-2.csv", "transportni-zasobi.csv"),
    ("ec82763e", "transportni-zasobi-2.xlsx", "transportni-zasobi.xlsx"),
]


def twin_oos(id8, fname, base):
    rep = load(id8)
    top = fname[:-4] + "_extracted/" if fname.lower().endswith(".zip") else fname
    for fo in rep.get("files", []):
        rel = fo.get("rel", "").replace("\\", "/")
        if rel == top or rel.startswith(top):
            fo["in_scope"] = False
            fo["skip_reason"] = f"byte-identical twin of {base} (fetcher re-download); loaded once via the base copy"
            fo["field_map"] = {}
    save(id8, rep)


def main():
    for id8, fname, base in TWINS:
        twin_oos(id8, fname, base)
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

    # --- files that arrived on the 2026-08-25 refetch (data.gov.ua diff) ---
    # MVS registry, Jan-Jul 2026 export. Same VIN-keyed "reestrtz" variant as
    # the 02.07.2026 one (no N_REG_NEW column); REG_MAP already handles it.
    file_add("0ffd8b75", "reestrtz_2026_extracted/reestrtz_07.2026.csv", ".csv",
             quirks="no plate column (reestrtz variant); rows keep on VIN")
    for id8, rel, ext, sheet in NEW_FILES:
        file_add(id8, rel, ext, sheet)

    print("applied", len(FIXES) + len(RECLASSIFY) + 4 + len(NEW_FILES), "fixes")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
