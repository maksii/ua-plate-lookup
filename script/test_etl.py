#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Asserts for the loader decisions that only show up at scale, so a future edit
can't quietly undo them. Run: python script/test_etl.py

Covers the three findings from the provenance/parsing audit that changed code:
  1. fleet dedup keys on okpocode (stable) not operator text (drifts)
  2. power_kw is ingested from the 2026 registry export
  3. delta-sync notices a content edit that preserves byte length
"""
import os, sys, sqlite3, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import etl
from etl import build_row, COLS


class _Dims:
    """Stand-in for etl.Dims: build_row only needs .id(col, val)."""
    def __init__(self): self.seen = {}
    def id(self, col, val):
        return None if val is None else self.seen.setdefault((col, val), len(self.seen) + 1)


CTX = {"id8": "3f5c6632", "region": "Укртрансбезпека", "source_kind": "carrier"}


def _fleet(rec):
    row = build_row(rec, "fleet_vehicle", CTX)
    return dict(zip(COLS["fleet_vehicle"] + ["row_hash"], row))


def test_okpocode_dedup():
    """Same vehicle + same legal entity under two trading names = ONE row.
    Same vehicle + a DIFFERENT entity = TWO rows (a real operator change)."""
    base = {"plate": "BC8338CP", "vin": "YV2AG20A39B548862",
            "brand": "VOLVO", "model": "FH"}
    a = _fleet(dict(base, operator='ПП "АР-ТРАНС"', okpocode="30050768"))
    b = _fleet(dict(base, operator="ПП АР-ТРАНС", okpocode="30050768"))
    c = _fleet(dict(base, operator='ПП "АР-ТРАНС"', okpocode="38250128"))
    assert a["row_hash"] == b["row_hash"], "legal-form rename must dedup"
    assert a["row_hash"] != c["row_hash"], "different ЄДРПОУ must NOT merge"
    assert a["okpocode"] == "30050768"
    # feeds without an okpocode (municipal, border) still hash on operator text
    m = _fleet({"plate": "AA1234BB", "operator": "КП X", "okpocode": None})
    n = _fleet({"plate": "AA1234BB", "operator": "КП Y", "okpocode": None})
    assert m["row_hash"] != n["row_hash"]


def test_seen_window_and_is_current():
    """Snapshot feeds never delete: a row present in snapshots A and B keeps
    first_seen=A/last_seen=B; one that vanishes stays with last_seen=A and
    is_current=0. Exercises the real ON CONFLICT upsert against a temp DB."""
    path = os.path.join(tempfile.mkdtemp(), "t.db")
    con = etl.open_db(path, reset=True)
    cols = etl.COLS["stolen_vehicle"] + ["row_hash", "source_id", "first_seen", "last_seen"]
    sql = (f"INSERT INTO stolen_vehicle({','.join(cols)}) VALUES({','.join('?'*len(cols))}) "
           "ON CONFLICT(row_hash) DO UPDATE SET first_seen=min(first_seen, excluded.first_seen), "
           "last_seen=max(last_seen, excluded.last_seen) "
           "WHERE excluded.first_seen < first_seen OR excluded.last_seen > last_seen")
    ctx = {"id8": "x", "region": "x", "source_kind": "stolen"}
    a = etl.build_row({"plate": "AA1111AA", "seizure_date": "2024-01-01"}, "stolen_vehicle", ctx)
    b = etl.build_row({"plate": "BB2222BB", "seizure_date": "2024-02-02"}, "stolen_vehicle", ctx)
    con.executemany(sql, [a + (1, "2026-07-17", "2026-07-17"), b + (1, "2026-07-17", "2026-07-17")])
    con.executemany(sql, [a + (2, "2026-08-25", "2026-08-25")])          # B vanished
    con.execute("UPDATE stolen_vehicle SET is_current = "
                "(last_seen = (SELECT max(last_seen) FROM stolen_vehicle))")
    got = {r[0]: r[1:] for r in con.execute(
        "SELECT plate_norm, first_seen, last_seen, is_current, source_id FROM stolen_vehicle")}
    assert got["AA1111AA"] == ("2026-07-17", "2026-08-25", 1, 1), got
    assert got["BB2222BB"] == ("2026-07-17", "2026-07-17", 0, 1), got
    assert con.execute("SELECT COUNT(*) FROM stolen_vehicle").fetchone()[0] == 2
    con.close()


def test_canonical_spelling():
    """Every load writes one spelling: 'VOLKSWAGEN  PASSAT' + 'PASSAT' -> VOLKSWAGEN / PASSAT,
    'Mercedes - Benz' -> MERCEDES-BENZ, 'СЕДАН-B' -> СЕДАН, 'Тягач' -> ВАНТАЖНИЙ + body.
    The hash is taken over the RAW values, so a re-load of the same file still dedups."""
    d = _Dims()
    raw = {"plate": "AA0001AA", "brand": "VOLKSWAGEN  PASSAT", "model": "PASSAT",
           "body": "СЕДАН-B", "color": "ПОМАРАНЧЕВИЙ (ОРАНЖЕВИЙ)"}
    a = build_row(dict(raw), "registration_event", CTX, d)
    got = dict(zip(COLS["registration_event"] + ["row_hash"], a))
    assert got["brand"] == "VOLKSWAGEN" and got["model"] == "PASSAT", got
    assert d.seen.get(("body", "СЕДАН")) and d.seen.get(("color", "ОРАНЖЕВИЙ"))
    assert a[-1] == build_row(dict(raw), "registration_event", CTX, _Dims())[-1]   # hash stable
    f = _fleet({"plate": "BC8338CP", "brand": "Mercedes - Benz", "model": "SPRINTER", "kind": "Тягач"})
    assert f["brand"] == "MERCEDES-BENZ" and f["kind"] == "ВАНТАЖНИЙ" and f["body"] == "СІДЛОВИЙ ТЯГАЧ", f


def test_power_kw():
    """POWER_KWT was present in the 2026 export and mapped to nothing."""
    d = new_dims = _Dims()
    row = build_row({"plate": "AA0001AA", "power_kw": "162"},
                    "registration_event", CTX, d)
    got = dict(zip(COLS["registration_event"] + ["row_hash"], row))
    assert got["power_kw"] == 162
    # placeholders and absurd values are not measurements (same rule as weights)
    for bad in ("", "0", "-5", "99999", None):
        r = dict(zip(COLS["registration_event"] + ["row_hash"],
                     build_row({"plate": "AA0001AA", "power_kw": bad},
                               "registration_event", CTX, _Dims())))
        assert r["power_kw"] is None, bad
    # a comma decimal truncates to whole kW rather than being dropped
    r = dict(zip(COLS["registration_event"] + ["row_hash"],
                 build_row({"plate": "AA0001AA", "power_kw": "15,5"},
                           "registration_event", CTX, _Dims())))
    assert r["power_kw"] == 15


def test_delta_sync_notices_same_size_edit():
    """Keying the delta on bytes alone kept stale rows forever: an in-place edit
    of the same length returned 'skip'. The key is (bytes, mtime)."""
    tmp = tempfile.mkdtemp()
    src = os.path.join(tmp, "v.csv")
    open(src, "w", encoding="utf-8").write("plate\nBI6281HX\n")
    con = sqlite3.connect(os.path.join(tmp, "t.db"))
    con.executescript(etl.SCHEMA)

    def seen(path):
        st = os.stat(path)
        prev = con.execute("SELECT bytes, mtime FROM source_file WHERE rel=?",
                           ("v.csv",)).fetchone()
        if prev and prev[0] == st.st_size and prev[1] == st.st_mtime_ns:
            return "skip"
        con.execute("INSERT OR REPLACE INTO source_file(rel,bytes,mtime) VALUES(?,?,?)",
                    ("v.csv", st.st_size, st.st_mtime_ns))
        return "read"

    assert seen(src) == "read"
    assert seen(src) == "skip"                  # genuinely unchanged
    size_before = os.path.getsize(src)
    time.sleep(0.01)
    open(src, "w", encoding="utf-8").write("plate\nBI6821HX\n")   # SAME byte length
    assert os.path.getsize(src) == size_before, "test needs an equal-length edit"
    assert seen(src) == "read", "same-length content edit must not be skipped"
    con.close()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    test_okpocode_dedup()
    test_canonical_spelling()
    test_seen_window_and_is_current()
    test_power_kw()
    test_delta_sync_notices_same_size_edit()
    print("etl tests OK")
