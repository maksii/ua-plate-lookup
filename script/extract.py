#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
The single source of truth for turning a source file into canonical vehicle
rows. Used by BOTH validate_mappings.py and etl.py so validation tests exactly
what the ETL loads.

Routing is by dataset_kind:
  national_registry -> explicit REG_MAP  (2 header variants unioned)
  stolen            -> explicit STOLEN_MAP (+ stolen=True)
  carrier           -> explicit CARRIER_MAP
  municipal_fleet   -> resolve.py against the file's REAL headers (all sheets,
                       header auto-detected) — robust to the messy templates.

Yields dicts of canonical field -> raw string value (normalisation happens in
the loader via normalize.py).
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import reader
from resolve import detect_header, resolve_header
from catalog import real_path
from normalize import norm_plate, plausible_plate, find_plate, find_plates

# --- fixed government schemas (verified by inspecting the real headers) -----
REG_MAP = {
    "n_reg_new": "plate", "vin": "vin", "oper_code": "oper_code",
    "oper_name": "oper_name", "d_reg": "oper_date", "dep": "dep",
    "reg_addr_koatuu": "region_koatuu", "person": "person_type",
    "brand": "brand", "model": "model", "make_year": "make_year",
    "color": "color", "kind": "kind", "body": "body", "purpose": "purpose",
    "fuel": "fuel", "capacity": "capacity_cc", "own_weight": "own_weight",
    "total_weight": "total_weight",
    # engine power in kW — a real spec, not derivable from capacity_cc. Only the
    # 2026 export publishes it (59% filled there), so it is NULL on older years.
    "power_kwt": "power_kw",
    # DELIBERATELY NOT MAPPED (recorded here so it is a decision, not a silent loss):
    #   dep_code  — present and 100% filled in 30 of 32 registry files. Looks like
    #     the stable key for `dep`, but is NOT: the government reissued the code at
    #     the same boundary it renamed the office ('Центр 1242'=1242 became
    #     'ТСЦ 1242'=12241), so it buys no cross-era stability, and the 2026 export
    #     drops the column entirely. It is bijective only WITHIN one export, which
    #     dim_dep already gives us. Not worth ~145 MB across 24.2M rows.
    # reestrtz variant: operation folded into one SQL-expression column, no plate
    "cd.oper_code||'-'||cd.operas": "oper_name",
}
STOLEN_MAP = {
    "vehiclenumber": "plate", "bodynumber": "vin", "chassisnumber": "chassis_no",
    # 'brandmodel' is МВС's single combined "MAKE - MODEL" field; Нацполіція
    # sends brand/model separately. Mapping BOTH to `brand` made the winner
    # depend on source key order, and swallowed the model on 94% of МВС rows.
    "enginenumber": "engine_no", "brand": "brand", "brandmodel": "brand_model",
    "model": "model", "color": "color", "cartype": "kind",
    "illegalseizuredate": "seizure_date", "organunit": "organ_unit",
    # when the record entered the wanted register (distinct from the seizure
    # date, often months later) — the earliest date a lookup could have flagged it
    "insertdate": "insert_date",
}
CARRIER_MAP = {
    "vhclnum": "plate", "vchlvin": "vin", "vhclvendorid": "brand",
    "vhclmodel": "model", "vchlmanufyear": "make_year", "vhcltype": "kind",
    "vchlnumseats": "seats", "vhclwt": "own_weight", "carriername": "operator",
    # ЄДРПОУ/ІПН of the carrier — the STABLE legal-entity id, 100% filled. The
    # feed is 302 snapshots and `carriername` drifts within one entity
    # ('ТОВ "ШАХІН"' / 'ТЗОВ "ШАХІН"'), which splits one vehicle across rows.
    # Measured: of the drift groups resolvable against the source, 36.9% share an
    # okpocode (a rename -> should merge) and 63.1% do NOT (a genuine change of
    # operator -> must NOT merge). Only this code can tell those apart; matching
    # on operator TEXT gets both directions wrong.
    "okpocode": "okpocode",
    # licence validity = the period this vehicle was operated by this carrier.
    # Without it a 302-snapshot feed collapses to "was with X at some point".
    "licstatus": "status", "licstartdate": "date_from", "licenddate": "date_to",
    # DELIBERATELY NOT MAPPED: licissuedate (issue vs start differ by days),
    # vhclstatus ('Звичайний' on ~all rows), loadcap (0 on ~all rows), and the
    # certificate/tax document numbers (certtypeid, vhclserie, docnum, cert*,
    # tax*) — document identifiers, not vehicle history.
}


def _norm_ext(ext):
    return ".csv" if ext in (".ßsv", ".ssv") else ext.lower()


def _apply(rec, colmap):
    """rec is {nkey: value}; colmap is {nkey_src: canonical}."""
    out = {}
    for k, v in rec.items():
        c = colmap.get(k)
        if c and c not in out:
            out[c] = v
    return out


def _registry(path, ext, limit):
    for rec in reader.iter_file(path, ext, {"delimiter": ";", "header_row": 0}, limit):
        yield _apply(rec, REG_MAP)


def _json_explicit(path, colmap, limit, const=None):
    for rec in reader.iter_file(path, ".json", {}, limit):
        row = _apply(rec, colmap)
        if const:
            row.update(const)
        yield row


def _plate_col_by_value(sample, data_start, cmap=None):
    """Index of the column whose values look most like real plates, or None.
    Plate identity is far more reliable from the value pattern than the header
    (files put plates under 'vehicle_id', 'Номер та марка', or no header).
    Uses find_plate so a column of 'БАЗ А079.32 ВІ3953АА' still counts.

    Scored by DISTINCT plate-shaped values, not raw hits. Every vehicle has its
    own plate, so a real plate column is near-unique; the columns that used to
    beat it are repetitive by nature — a trolleybus MODEL column ('14 ТР' on 44
    rows, 'T203' on dozens) racks up hits but almost no distinct values. Counting
    hits let those win; counting distinct values ranks them below the real
    column. Ties go to the header-declared plate column rather than to the lowest
    column index, which fixed the files where a 'uid' of sequential fleet ids
    (NR001…NR024) tied the real plate column and won on position alone.

    Excluding columns the header claimed for another field was tried and is
    WRONG: the bundled-cell case this function exists for puts the plate under a
    brand-ish header ('Марка модель ДНЗ' -> 'БАЗ А079.32 ВІ3953АА'), so excluding
    brand/model columns took two files to zero rows.
    # ponytail: distinctness is still a heuristic. It does not rescue files whose
    # only plate-shaped column is a model code (057a03fb: trolleybuses have no
    # road plates at all) — those need a per-file decision in fix_reports.py, not
    # a cleverer global rule.
    """
    seen = {}
    n = 0
    for row in sample[data_start:]:
        n += 1
        for ci, v in enumerate(row):
            p = find_plate(v)
            if p:
                seen.setdefault(ci, set()).add(p)
    if not seen or n == 0:
        return None
    header_plate = next((c for c, v in (cmap or {}).items() if v == "plate"), None)
    # rank by distinct plate values; on a tie prefer the header's own plate column
    ci = max(seen, key=lambda c: (len(seen[c]), c == header_plate))
    return ci if len(seen[ci]) >= max(3, 0.3 * n) else None


def _municipal(path, ext, fo, limit):
    if ext == ".json":
        # keys ARE the header — resolve each record's keys
        for rec in reader.iter_file(path, ".json", {}, limit):
            out = {}
            for k, v in rec.items():
                c = resolve_header(k)
                if c and c not in out:
                    out[c] = v
            seated = next((v for k, v in rec.items() if "seated" in str(k).lower() or "сидін" in str(k).lower()), None)
            if seated is not None:
                out["seats"] = seated                              # capacity_seated, not total capacity
            if out:
                yield out
        return
    # tabular: auto-detect header row + value-detect the plate.
    # Honour the report's declared sheet when the workbook really has it: these
    # books mix a vehicle sheet (КТЗ) with property/housing sheets, and scanning
    # every sheet ingested buildings as vehicles ('3 поверхова' -> '3OBEPXOBA').
    # Sheet NAMES survive transcription (unlike header text and row indexes), but
    # fall back to all sheets if the name doesn't match, so a typo can't zero out
    # a file.
    sheets = [None]
    if ext in (".xlsx", ".xls", ".ods"):
        sheets = reader.sheet_names(path, ext)
        want = fo.get("sheet")
        if want and want in sheets:
            sheets = [want]
    delim = None  # always sniff for municipal CSVs; agent-reported delimiters proved unreliable
    yielded = 0
    for sh in sheets:
        sample = list(reader.raw_rows(path, ext, fo.get("encoding"), delim, sh, limit=60))
        if not sample:
            continue
        hidx, cmap = detect_header(sample)
        data_start = (hidx + 1) if hidx is not None else 0
        pcol = _plate_col_by_value(sample, data_start, cmap)
        if pcol is not None:                       # value-detected plate wins
            cmap = {ci: c for ci, c in cmap.items() if c != "plate"}
            cmap[pcol] = "plate"
        if "plate" not in cmap.values():           # no plate at all -> skip sheet
            continue
        for i, row in enumerate(reader.raw_rows(path, ext, fo.get("encoding"), delim, sh)):
            if i < data_start:
                continue
            out = {canon: (row[ci] if ci < len(row) else None) for ci, canon in cmap.items()}
            # unbundle '<brand> <model> <plate>' cells; a cell listing a whole
            # route's fleet ('... АС 5258 ВВ ... | ... АС 5259 ВВ ...') becomes
            # one row per plate, all sharing the row's other columns.
            plates = [None]
            if out.get("plate") is not None:
                plates = find_plates(out["plate"]) or [find_plate(out["plate"])]
            for p in plates:
                rec = dict(out, plate=p) if "plate" in out else out
                if any(v not in (None, "") for v in rec.values()):
                    yield rec
                    yielded += 1
                    if limit is not None and yielded >= limit:
                        return


def extract_file(id8, fo, kind, limit=None):
    """Yield canonical rows for one in-scope report file."""
    path = real_path(id8, fo["rel"])
    if not path or not os.path.exists(path):
        return
    ext = _norm_ext(fo["ext"])
    if kind == "national_registry":
        yield from _registry(path, ext, limit)
    elif kind == "stolen":
        yield from _json_explicit(path, STOLEN_MAP, limit, const={"stolen": True}) \
            if ext == ".json" else _registry(path, ext, limit)
    elif kind == "carrier":
        yield from _json_explicit(path, CARRIER_MAP, limit)
    elif kind == "municipal_fleet":
        yield from _municipal(path, ext, fo, limit)


def demo():
    """Self-check for the value-based plate detector and the source column maps."""
    # a clear plate column beats a non-plate-shaped neighbour
    rows = [["1", "маршрут", "ВО 8990 СА"], ["1", "маршрут", "ВО 9834 СА"],
            ["1", "маршрут", "ВО 9826 СА"], ["1", "маршрут", "ВО 2613 ВТ"]]
    assert _plate_col_by_value(rows, 0) == 2
    # too few hits to trust -> no column, rather than a wrong one
    assert _plate_col_by_value([["x", "y"], ["a", "b"]], 0) is None
    # cf42f152: a repetitive MODEL column out-HITS the real plate column (4 vs 4
    # here, 44 vs 28 in the real file) but has 1 distinct value against 4.
    decoy = [["1", "14 ТР", "ВО 8990 СА"], ["1", "14 ТР", "ВО 9834 СА"],
             ["1", "14 ТР", "ВО 9826 СА"], ["1", "14 ТР", "ВО 2613 ВТ"]]
    assert _plate_col_by_value(decoy, 0) == 2
    # 36e771f8: a 'uid' of sequential fleet ids is equally distinct, so the tie
    # must go to the column the header called the plate, not to column order.
    uid = [["NR00%d" % i, p] for i, p in
           enumerate(["АТ5685ВХ", "АТ7510ЕТ", "ВХ2921ВК", "АТ4753НХ"], 1)]
    assert _plate_col_by_value(uid, 0, {1: "plate"}) == 1
    # 7c4635c9/c2e96184: the plate is BUNDLED in a brand-titled column. Excluding
    # header-claimed columns broke these, so the winner must still be found here.
    bundled = [["№118", "БАЗ А079.32 ВІ3953АА"], ["№117", "ГАЛАЗ 3207.05 ВІ0441НІ"],
               ["№117", "РУТА 20 ВІ2386АА"], ["№116", "БАЗ А079.14 ВІ2411АА"]]
    assert _plate_col_by_value(bundled, 0, {1: "brand"}) == 1
    # 68893cef (Kovel): a route's whole fleet in one cell -> one row per plate
    assert find_plates("БАЗ, А079.14, АС 5258 ВВ, 20/19 | БАЗ, А079.14, АС 5259 ВВ, 20/19")         == ["AC5258BB", "AC5259BB"]
    # columns proven present in the real sources but previously dropped
    assert REG_MAP["power_kwt"] == "power_kw"     # 2026 export only
    assert CARRIER_MAP["okpocode"] == "okpocode"  # stable legal-entity id
    assert "dep_code" not in REG_MAP              # dropped on purpose, see REG_MAP
    print("extract demo OK")


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    demo()
