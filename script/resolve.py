#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Deterministic column resolution for the *heterogeneous municipal* fleet files.

The agent reports proved unreliable for exact column NAMES (trailing spaces,
embedded newlines, two-header-row layouts, wrong header row, EN vs UA keys), so
instead of trusting transcribed headers we resolve the file's REAL headers
against a synonym table, and auto-detect which of the first rows is the header
by which row resolves to the most canonical fields (and has a plate).

Fixed government schemas (registry, stolen, carrier) do NOT use this — they get
explicit maps in etl.py. This is only for the ~88 municipal templates.
"""
import re

# (canonical, [patterns]) — a header matches a canonical if any pattern is a
# substring of the normalised header. ORDER MATTERS: 'route' before 'plate' so
# "номер маршруту" resolves to route, not plate. Patterns are already casefolded.
SYN = [
    ("route",      ["маршрут", "route"]),
    # the operator's ЄДРПОУ — the stable identity the carrier feed already has
    # (okpocode); municipal templates call it agencyId, the border queue carrierId
    ("okpocode",   ["okpocode", "agencyid", "agency_id", "carrierid", "єдрпоу", "edrpou"]),
    ("operator",   ["перевізник", "agency_name", "agencyname", "agency name",
                    "carriername", "власник", "підприємств", "балансоутримувач"]),
    # validity of the operator relationship / the sighting. Standard template:
    # status + dateFrom/dateUntil of the vehicle on the route; border e-queue:
    # entry/exit time and crossing point. These used to be in IGNORE.
    ("status",     ["status", "статус"]),
    ("date_from",  ["datefrom", "entrydatetime", "дата початку"]),
    ("date_to",    ["dateuntil", "exitdatetime", "дата закінчення"]),
    ("place",      ["crossingname", "пункт пропуску"]),
    ("plate",      ["номерний знак", "державний номер", "держ. номер", "держномер",
                    "реєстраційний номер", "реєстрацій", "номер транспортн",
                    "номер машини", "номер тз", "vehicle_number", "vehiclenumber",
                    "vhclnum", "n_reg_new", "держ номер", "номерний"]),
    ("vin",        ["vin", "номер кузова", "bodynumber", "vehiclevin", "vchlvin",
                    "кузов"]),
    ("brand",      ["марка", "brand", "vendor"]),
    ("model",      ["модель", "model"]),
    ("make_year",  ["рік", "year", "manufyear", "рік випуску", "рік виробництва"]),
    ("color",      ["колір", "color"]),
    ("fuel",       ["пальн", "палив", "fuel"]),
    ("seats",      ["пасажиром", "місткіст", "місць", "seats", "numseats",
                    "passenger", "capacity"]),
    ("kind",       ["тип транспорт", "тип тз", "вид тз", "cartype", "bodytype",
                    "vhcltype", "vehicletype", "тип, марка", "тип техн",
                    "тип, марка і модель", "характеристика"]),
]
# columns we deliberately ignore even if present (not car-identity)
IGNORE = ["№ п/п", "з/п", "кількість", "графік", "wheelchair", "lowfloor", "bikes",
          "uid", "ідентифікатор", "тариф", "вартість",
          "знос", "інвентарн", "createddatetime", "aproveddatetime", "permitdatetime",
          "cancellationdatetime", "capacity_standing", "стоячих"]


def nkey(s):
    if s is None:
        return ""
    return str(s).replace("﻿", "").replace("\xa0", " ").replace("\n", " ")\
        .strip().casefold()


def resolve_header(cell):
    """Canonical field for one header cell, or None."""
    k = nkey(cell)
    if not k:
        return None
    for pat in IGNORE:
        if pat in k:
            return None
    for canon, pats in SYN:
        if any(p in k for p in pats):
            return canon
    return None


def resolve_row(row):
    """{col_index: canonical} for a candidate header row, keeping first hit per canonical."""
    out = {}
    taken = set()
    for i, cell in enumerate(row):
        c = resolve_header(cell)
        if c and c not in taken:
            out[i] = c
            taken.add(c)
    # 'capacity' (total, 101) sits before 'capacity_seated' (29) in the GTFS-style
    # template; seats must be the seated figure, as in the carrier feed
    seated = next((i for i, cell in enumerate(row) if "seated" in nkey(cell) or "сидін" in nkey(cell)
                   or "сидяч" in nkey(cell)), None)
    if seated is not None:
        out = {i: c for i, c in out.items() if c != "seats"}
        out[seated] = "seats"
    return out


def detect_header(rows, scan=12):
    """Pick the header row among the first `scan` rows: the one resolving to the
    most canonical fields (a plate-bearing row is preferred but not required, so
    two-header-row and oddly-named layouts still work). Returns (header_idx,
    {col:canon}), or (None, {}) if no row resolves to anything."""
    best = (None, {}, 0)
    for idx, row in enumerate(rows[:scan]):
        m = resolve_row(row)
        if not m:
            continue
        score = len(m) + (2 if "plate" in m.values() else 0)
        if score > best[2]:
            best = (idx, m, score)
    return best[0], best[1]


def demo():
    en = ["vehicle_number", "agency_id", "agency_name", "route_id"]
    ua = ["Номерний знак", "Ідентифікатор перевізника", "Назва перевізника", "Номер маршруту"]
    title = ["Відомості про транспортні засоби ...", None, None, None]
    hdr = ["№ п/п", "№ маршруту", "Назва маршруту", "Марка та модель",
           "Державний номер транспортного засобу", "Загальна пасажиромісткість"]
    m = resolve_row(en)
    assert m[0] == "plate" and m[2] == "operator" and m[3] == "route", m
    m2 = resolve_row(ua)
    assert m2[0] == "plate" and m2[3] == "route", m2
    hi, hm = detect_header([title, hdr, [None]*6])
    assert hi == 1 and "plate" in hm.values() and "brand" in hm.values(), (hi, hm)
    # route must win over plate for "номер маршруту"
    assert resolve_header("Номер маршруту") == "route"
    assert resolve_header("Номерний знак") == "plate"
    assert resolve_header("№ п/п") is None
    print("resolve demo OK")


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    demo()
