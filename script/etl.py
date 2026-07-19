#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Build (or delta-sync) the unified vehicle SQLite DB from every in-scope source,
using the validated extractor. Three fact tables by grain:

  registration_event  MVS registry — one row per registration OPERATION. This is
                      the history backbone: query by plate_norm OR vin ordered by
                      oper_date to see re-registrations and plate-switching.
  stolen_vehicle      wanted/stolen flag (Нацполіція + МВС).
  fleet_vehicle       municipal buses + commercial carriers + border sightings —
                      "this plate is operated by X on route Y in region Z".

Idempotent: every row carries a row_hash (UNIQUE, INSERT OR IGNORE) so re-runs
and overlapping yearly files never double-count. Delta-sync: a source file whose
(rel, bytes) is unchanged is skipped; a changed/new file is (re)read and only its
new rows land. Keep rule: a row is kept only if it has a plausible plate OR a VIN
(drops route-junk, numeric trolleybus IDs, empty rows).

Usage:
  python etl.py                     # full build/sync into results/vehicles.db
  python etl.py --only municipal_fleet stolen   # subset (fast smoke test)
  python etl.py --db path.db --reset            # fresh DB
"""
import os, sys, json, glob, sqlite3, hashlib, time, argparse
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import extract
from catalog import real_path, _index
from normalize import (norm_plate, plausible_plate, clean, clean_vin, split_oper,
                       to_int, pos_int, to_year, to_date)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BATCH = 20000

# Low-cardinality text on registration_event lives in dim_* tables and the fact
# row stores an integer id. oper_name alone is 460 distinct values averaging 115
# bytes over 24.2M rows — 2.75 GB of repeated strings. brand/region_koatuu are
# deliberately NOT normalised: 36k/28k distinct values for ~0.37 GB, and they are
# the columns people filter and LIKE against.
DIM_COLS = ["oper_name", "dep", "fuel", "purpose", "body", "kind", "color"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_file(
  id INTEGER PRIMARY KEY, id8 TEXT, rel TEXT UNIQUE, bytes INTEGER, mtime INTEGER,
  kind TEXT, rows_in INTEGER, rows_kept INTEGER, loaded_at TEXT);
CREATE TABLE IF NOT EXISTS registration_event(
  id INTEGER PRIMARY KEY, plate_norm TEXT, plate TEXT, vin TEXT,
  oper_code TEXT, oper_name_id INTEGER, oper_date TEXT, dep_id INTEGER,
  region_koatuu TEXT, person_type TEXT, brand TEXT, model TEXT,
  make_year INTEGER, color_id INTEGER, kind_id INTEGER, body_id INTEGER,
  purpose_id INTEGER, fuel_id INTEGER, capacity_cc INTEGER, power_kw INTEGER,
  own_weight INTEGER, total_weight INTEGER, source_id INTEGER, row_hash BLOB UNIQUE);
CREATE TABLE IF NOT EXISTS stolen_vehicle(
  id INTEGER PRIMARY KEY, plate_norm TEXT, plate TEXT, vin TEXT, chassis_no TEXT,
  engine_no TEXT, brand TEXT, model TEXT, color TEXT, kind TEXT,
  seizure_date TEXT, organ_unit TEXT, source_kind TEXT, source_id INTEGER,
  row_hash BLOB UNIQUE);
CREATE TABLE IF NOT EXISTS fleet_vehicle(
  id INTEGER PRIMARY KEY, plate_norm TEXT, plate TEXT, vin TEXT, brand TEXT,
  model TEXT, make_year INTEGER, kind TEXT, body TEXT, color TEXT, fuel TEXT,
  seats INTEGER, own_weight INTEGER, operator TEXT, okpocode TEXT, route TEXT,
  region TEXT, source_kind TEXT, id8 TEXT, source_id INTEGER, row_hash BLOB UNIQUE);
""" + "".join(
    f"CREATE TABLE IF NOT EXISTS dim_{c}(id INTEGER PRIMARY KEY, val TEXT UNIQUE);\n"
    for c in DIM_COLS)


class Dims:
    """value -> small int id, per dim column. Cached in memory for the whole run;
    ids are stable within a DB because they are read back on re-open."""

    def __init__(self, con):
        self.con = con
        self.cache = {c: {v: i for i, v in con.execute(f"SELECT id,val FROM dim_{c}")}
                      for c in DIM_COLS}

    def id(self, col, val):
        if val is None:
            return None
        m = self.cache[col]
        if val not in m:
            m[val] = self.con.execute(
                f"INSERT INTO dim_{col}(val) VALUES(?)", (val,)).lastrowid
        return m[val]


INDEXES = [
    "CREATE INDEX IF NOT EXISTS ix_re_plate ON registration_event(plate_norm)",
    "CREATE INDEX IF NOT EXISTS ix_re_vin ON registration_event(vin)",
    "CREATE INDEX IF NOT EXISTS ix_sv_plate ON stolen_vehicle(plate_norm)",
    "CREATE INDEX IF NOT EXISTS ix_sv_vin ON stolen_vehicle(vin)",
    "CREATE INDEX IF NOT EXISTS ix_fv_plate ON fleet_vehicle(plate_norm)",
    "CREATE INDEX IF NOT EXISTS ix_fv_vin ON fleet_vehicle(vin)",
]

# table -> ordered column list (excluding id + source_id + row_hash appended last)
COLS = {
    "registration_event": ["plate_norm", "plate", "vin", "oper_code", "oper_name_id",
        "oper_date", "dep_id", "region_koatuu", "person_type", "brand", "model",
        "make_year", "color_id", "kind_id", "body_id", "purpose_id", "fuel_id",
        "capacity_cc", "power_kw", "own_weight", "total_weight"],
    "stolen_vehicle": ["plate_norm", "plate", "vin", "chassis_no", "engine_no",
        "brand", "model", "color", "kind", "seizure_date", "organ_unit", "source_kind"],
    "fleet_vehicle": ["plate_norm", "plate", "vin", "brand", "model", "make_year",
        "kind", "body", "color", "fuel", "seats", "own_weight", "operator",
        "okpocode", "route", "region", "source_kind", "id8"],
}
TABLE_FOR = {"national_registry": "registration_event", "stolen": "stolen_vehicle",
             "carrier": "fleet_vehicle", "municipal_fleet": "fleet_vehicle"}


def rhash(*vals):
    """Dedup key as a 20-byte BLOB, not 40-char hex: same 160 bits, half the
    bytes. row_hash + its UNIQUE index is ~20% of the file and no read query
    ever touches it, so the hex form was costing ~1.1 GB for nothing."""
    return hashlib.sha1("|".join("" if v is None else str(v) for v in vals).encode("utf-8")).digest()


def build_row(rec, table, ctx, dims=None):
    """Return the ordered value tuple for `table` (plus row_hash) or None to drop."""
    plate = clean(rec.get("plate"))
    pn = norm_plate(plate)
    vin = clean_vin(rec.get("vin"))
    keep_plate = plausible_plate(pn)
    if not keep_plate and not vin:
        return None
    if not keep_plate:
        pn = None  # don't index an implausible plate, but keep the row for its VIN
    common = dict(plate_norm=pn, plate=plate, vin=vin,
                  brand=clean(rec.get("brand")), model=clean(rec.get("model")),
                  color=clean(rec.get("color")), kind=clean(rec.get("kind")),
                  make_year=to_year(rec.get("make_year")))
    if table == "registration_event":
        o_code, o_name = split_oper(rec.get("oper_code"), rec.get("oper_name"))
        d = dict(common, oper_code=o_code,
                 oper_name=o_name, oper_date=to_date(rec.get("oper_date")),
                 dep=clean(rec.get("dep")), region_koatuu=clean(rec.get("region_koatuu")),
                 person_type=clean(rec.get("person_type")), body=clean(rec.get("body")),
                 purpose=clean(rec.get("purpose")), fuel=clean(rec.get("fuel")),
                 capacity_cc=pos_int(rec.get("capacity_cc"), 30000),
                 # kW, published only by the 2026 export (59% filled there), so
                 # NULL on every earlier year. Comma decimals ('15,5') truncate to
                 # whole kW via to_int — irrelevant at this granularity.
                 power_kw=pos_int(rec.get("power_kw"), 2000),
                 own_weight=pos_int(rec.get("own_weight"), 100000),
                 total_weight=pos_int(rec.get("total_weight"), 100000))
        # hash the TEXT, never the dim ids: ids depend on insertion order, so
        # hashing them would make row_hash differ between rebuilds and break
        # idempotency/delta-sync.
        h = rhash(pn, vin, d["oper_code"], d["oper_name"], d["oper_date"], d["brand"],
                  d["model"], d["make_year"], d["region_koatuu"])
        for c in DIM_COLS:
            d[c + "_id"] = dims.id(c, d.pop(c))
    elif table == "stolen_vehicle":
        d = dict(common, chassis_no=clean(rec.get("chassis_no")),
                 engine_no=clean(rec.get("engine_no")),
                 seizure_date=to_date(rec.get("seizure_date")),
                 organ_unit=clean(rec.get("organ_unit")), source_kind=ctx["source_kind"])
        bm = clean(rec.get("brand_model"))       # МВС: "MERCEDES BENZ - SPRINT"
        if bm and not d["model"]:
            b, sep, m = bm.partition(" - ")
            d["brand"] = d["brand"] or clean(b)
            d["model"] = clean(m) if sep else d["model"]
        # NO id8 here: Нацполіція and МВС publish the same wanted list, and
        # keying on the source kept both copies — 42.8% of this table was that
        # duplication. The identifiers below match exactly across the two feeds
        # (only brand/model field-splitting differs, and those aren't hashed).
        h = rhash(pn, vin, d["chassis_no"], d["engine_no"], d["seizure_date"])
    else:  # fleet_vehicle
        d = dict(common, body=clean(rec.get("body")), fuel=clean(rec.get("fuel")),
                 seats=pos_int(rec.get("seats"), 300),
                 own_weight=pos_int(rec.get("own_weight"), 100000),
                 operator=clean(rec.get("operator")),
                 okpocode=clean(rec.get("okpocode")),
                 route=clean(rec.get("route")),
                 region=ctx["region"], source_kind=ctx["source_kind"], id8=ctx["id8"])
        # Hash the operator's ЄДРПОУ/ІПН when the feed publishes one, else its
        # name. The carrier feed is 302 snapshots and the NAME drifts within one
        # legal entity ('ТОВ "ШАХІН"' -> 'ТЗОВ "ШАХІН"'), which split one vehicle
        # across rows: 44,026 such groups, 49,438 excess rows. Measured on the
        # source, 36.9% of those groups share an okpocode (a rename — merge) and
        # 63.1% do not (a genuine change of operator — keep both). Only the code
        # separates them; matching on operator TEXT is wrong in both directions.
        # municipal_fleet/border_queue publish no okpocode, so they hash as before.
        h = rhash(pn, vin, d["brand"], d["model"], d["okpocode"] or d["operator"],
                  d["route"], ctx["id8"])
    return tuple(d[c] for c in COLS[table]) + (h,)


def city_of(org):
    """Crude region label from the org folder name (for display/filtering)."""
    return clean(org)


def open_db(path, reset):
    if reset and os.path.exists(path):
        os.remove(path)
    con = sqlite3.connect(path)
    # temp_store default (disk) so building the plate index over ~100M rows spills
    # to disk instead of OOMing; big page cache keeps bulk inserts fast.
    con.executescript("PRAGMA journal_mode=WAL; PRAGMA synchronous=OFF; "
                       "PRAGMA cache_size=-400000;")
    con.executescript(SCHEMA)
    return con


def load_file(con, id8, fo, kind, ctx, dims):
    path = real_path(id8, fo["rel"])
    if not path or not os.path.exists(path):
        return None
    rel = os.path.relpath(path, ROOT).replace("\\", "/")
    # Delta key is (bytes, mtime), not bytes alone. Keying on size only meant an
    # edit that preserved byte length was invisible forever: proven by rewriting
    # one plate in place (BI6281HX -> BI6821HX, file size identical) — the ETL
    # returned "skip" and kept the stale row, with no error and no log line.
    # os.stat() replaces the getsize() call, so this costs no extra I/O; hashing
    # content instead would mean re-reading 58 GB every run.
    st = os.stat(path)
    bytes_, mtime = st.st_size, st.st_mtime_ns
    prev = con.execute("SELECT bytes, mtime FROM source_file WHERE rel=?", (rel,)).fetchone()
    if prev and prev[0] == bytes_ and prev[1] == mtime:
        return "skip"  # unchanged -> delta-sync skip
    con.execute("INSERT OR REPLACE INTO source_file(id8,rel,bytes,mtime,kind,rows_in,rows_kept,loaded_at) "
                "VALUES(?,?,?,?,?,0,0,?)", (id8, rel, bytes_, mtime, kind,
                                            time.strftime("%Y-%m-%d %H:%M:%S")))
    src_id = con.execute("SELECT id FROM source_file WHERE rel=?", (rel,)).fetchone()[0]
    table = TABLE_FOR[kind]
    cols = COLS[table] + ["row_hash", "source_id"]
    sql = f"INSERT OR IGNORE INTO {table}({','.join(cols)}) VALUES({','.join('?'*len(cols))})"
    batch, n_in, n_keep = [], 0, 0
    for rec in extract.extract_file(id8, fo, kind):
        n_in += 1
        row = build_row(rec, table, ctx, dims)
        if row is None:
            continue
        batch.append(row + (src_id,))
        n_keep += 1
        if len(batch) >= BATCH:
            con.executemany(sql, batch); batch = []
    if batch:
        con.executemany(sql, batch)
    con.execute("UPDATE source_file SET rows_in=?, rows_kept=? WHERE id=?", (n_in, n_keep, src_id))
    con.commit()
    return (n_in, n_keep)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "results", "vehicles.db"))
    ap.add_argument("--only", nargs="*", help="limit to dataset_kinds")
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--no-index", action="store_true", help="skip index build (for staged loads)")
    a = ap.parse_args()

    con = open_db(a.db, a.reset)
    dims = Dims(con)
    inv = _index()
    reports = sorted(glob.glob(os.path.join(ROOT, "docs", "folders", "*.json")))
    tot_in = tot_keep = n_files = 0
    for rp in reports:
        rep = json.load(open(rp, encoding="utf-8"))
        if not rep.get("in_scope"):
            continue
        kind = rep.get("dataset_kind")
        if kind not in TABLE_FOR or (a.only and kind not in a.only):
            continue
        org = os.path.basename(os.path.dirname(inv[rep["id8"]]["rel_path"]))
        ctx = {"id8": rep["id8"], "region": city_of(org),
               "source_kind": ("border_queue" if rep["id8"] == "7dbe77fe" else kind)}
        for fo in rep.get("files", []):
            if not fo.get("in_scope"):
                continue
            r = load_file(con, rep["id8"], fo, kind, ctx, dims)
            if r == "skip" or r is None:
                continue
            n_files += 1; tot_in += r[0]; tot_keep += r[1]
            print(f"  [{kind[:4]}] {rep['id8']} {fo['rel'][:55]}  in={r[0]} kept={r[1]}", flush=True)

    if not a.no_index:
        print("building indexes...", flush=True)
        for ix in INDEXES:
            con.execute(ix)
        con.execute("ANALYZE")   # sqlite_stat1 was missing; planner was guessing
        con.commit()
    for t in ("registration_event", "stolen_vehicle", "fleet_vehicle"):
        c = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        print(f"{t}: {c:,} rows")
    print(f"loaded {n_files} files, {tot_in:,} read, {tot_keep:,} kept")
    con.close()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
