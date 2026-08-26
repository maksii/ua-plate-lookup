#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Load the official КОАТУУ classifier (Держстат, data.gov.ua dataset d945de87)
into results/vehicles.db as `dim_koatuu`, so registration_event.region_koatuu
resolves to a place name.

  python script/koatuu.py            # download if missing -> build dim_koatuu -> coverage report

The classifier is a flat list of 39,420 objects with the four hierarchy levels
as separate columns; an object's own code is its deepest non-empty level. It
was frozen in 2020 (КАТОТТГ replaced it), which is fine: the registry still
publishes КОАТУУ codes, and codes never change meaning.

dim_koatuu(code PK, name, level 1-4, category, oblast, raion, full_name)
  oblast    = name of the level-1 object the code sits under
  raion     = name of the level-2 object (district / city of oblast significance)
  full_name = 'settlement, raion, oblast' for display

Codes the registry uses that are not in the classifier (dissolved/renamed
objects, or a code cut at raion level) fall back to their parent: try the exact
code, then substr(code,1,5)||'00000' (raion), then substr(code,1,2)||'00000000'
(oblast). The coverage report below measures each step.
"""
import os, sys, json, sqlite3
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REF = os.path.join(ROOT, "results", "ref")
SRC = os.path.join(REF, "koatuu.json")
URL = ("https://data.gov.ua/dataset/d945de87-539c-45b4-932a-7dda57daf8d9/resource/"
       "296adb7a-476a-40c8-9de6-211327cb3aa1/download/koatuu.json")
LEVELS = ["Перший рівень", "Другий рівень", "Третій рівень", "Четвертий рівень"]
NAME = "Назва об'єкта українською мовою"


def fetch():
    os.makedirs(REF, exist_ok=True)
    if not os.path.exists(SRC):
        r = requests.get(URL, timeout=120, headers={"User-Agent": "datagovua-fetch/1.0"})
        r.raise_for_status()
        open(SRC, "wb").write(r.content)
    return json.loads(open(SRC, "rb").read().decode("utf-8-sig"))


def rows(data):
    """(code, name, level, category, parent codes) per object; own code = deepest level."""
    out = []
    for o in data:
        # the JSON mixes strings and ints; an int has lost its leading zero
        codes = [str(o.get(l) or "").strip() for l in LEVELS]
        codes = [c.zfill(10) if c else "" for c in codes]
        filled = [c for c in codes if c]
        if not filled:
            continue
        out.append((filled[-1], o[NAME].strip(), len(filled), o.get("Категорія", "").strip(), codes))
    return out


def build(con, data):
    objs = rows(data)
    name_of = {code: name for code, name, *_ in objs}
    con.execute("DROP TABLE IF EXISTS dim_koatuu")
    con.execute("CREATE TABLE dim_koatuu(code TEXT PRIMARY KEY, name TEXT, level INTEGER, "
                "category TEXT, oblast TEXT, raion TEXT, full_name TEXT)")
    batch = []
    for code, name, level, cat, codes in objs:
        oblast = name_of.get(codes[0])
        raion = name_of.get(codes[1]) if codes[1] and codes[1] != code else None
        parts = [name] + [p for p in (raion, oblast) if p and p != name]
        batch.append((code, name, level, cat or None, oblast, raion, ", ".join(parts)))
    con.executemany("INSERT OR REPLACE INTO dim_koatuu VALUES(?,?,?,?,?,?,?)", batch)
    con.commit()
    return len(batch)


def coverage(con):
    """How many registry rows resolve exactly / via raion / via oblast / not at all."""
    q = """
    WITH u AS (SELECT region_koatuu AS code, COUNT(*) n FROM registration_event
               WHERE region_koatuu IS NOT NULL GROUP BY 1)
    SELECT CASE WHEN EXISTS(SELECT 1 FROM dim_koatuu k WHERE k.code=u.code) THEN 'exact'
                WHEN EXISTS(SELECT 1 FROM dim_koatuu k WHERE k.code=substr(u.code,1,5)||'00000') THEN 'raion'
                WHEN EXISTS(SELECT 1 FROM dim_koatuu k WHERE k.code=substr(u.code,1,2)||'00000000') THEN 'oblast'
                ELSE 'none' END AS how, COUNT(*) codes, SUM(n) rows_
    FROM u GROUP BY 1 ORDER BY 3 DESC"""
    return con.execute(q).fetchall()


def main():
    data = fetch()
    con = sqlite3.connect(os.path.join(ROOT, "results", "vehicles.db"), timeout=60)
    n = build(con, data)
    print(f"dim_koatuu: {n} objects")
    for how, codes, rows_ in coverage(con):
        print(f"  {how:7} {codes:6} codes  {rows_:>10,} registry rows")
    meta = os.path.join(REF, "koatuu.meta.json")
    if os.path.exists(meta):
        lm = json.load(open(meta)).get("last_modified", "")[:10]
        con.execute("INSERT OR REPLACE INTO db_meta(key,val) VALUES('koatuu_classifier',?)", (lm,))
        con.commit()
    con.close()


def demo():
    data = [{"Перший рівень": "8000000000", "Другий рівень": "", "Третій рівень": "", "Четвертий рівень": "",
             "Категорія": "", NAME: "М.КИЇВ"},
            {"Перший рівень": "4600000000", "Другий рівень": "", "Третій рівень": "", "Четвертий рівень": "",
             "Категорія": "", NAME: "ЛЬВІВСЬКА ОБЛАСТЬ/М.ЛЬВІВ"},
            {"Перший рівень": "4600000000", "Другий рівень": "4610100000", "Третій рівень": "", "Четвертий рівень": "",
             "Категорія": "М", NAME: "ЛЬВІВ"},
            {"Перший рівень": "4600000000", "Другий рівень": "4610100000", "Третій рівень": "4610136300",
             "Четвертий рівень": "", "Категорія": "Р", NAME: "ГАЛИЦЬКИЙ"}]
    con = sqlite3.connect(":memory:")
    build(con, data)
    got = dict((c, (lvl, ob, ra, fn)) for c, lvl, ob, ra, fn in
               con.execute("SELECT code, level, oblast, raion, full_name FROM dim_koatuu"))
    assert got["8000000000"] == (1, "М.КИЇВ", None, "М.КИЇВ"), got
    assert got["4610100000"] == (2, "ЛЬВІВСЬКА ОБЛАСТЬ/М.ЛЬВІВ", None, "ЛЬВІВ, ЛЬВІВСЬКА ОБЛАСТЬ/М.ЛЬВІВ"), got
    assert got["4610136300"] == (3, "ЛЬВІВСЬКА ОБЛАСТЬ/М.ЛЬВІВ", "ЛЬВІВ", "ГАЛИЦЬКИЙ, ЛЬВІВ, ЛЬВІВСЬКА ОБЛАСТЬ/М.ЛЬВІВ"), got
    print("koatuu demo OK")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    demo() if "--selftest" in sys.argv else main()
