#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Shared normalization for the vehicle DB: license plates, dates, ints, text.

Plate matching is the whole point of the lookup, and it has a trap: Ukrainian
plates are written with the 12 Cyrillic letters that look identical to Latin
(АВЕІКМНОРСТУХ). The same plate appears as Cyrillic in the registry and may be
read as Latin by an OCR/video pipeline. We canonicalise BOTH to one Latin form
(`plate_norm`) so they match. Store plate_norm indexed; normalise the query the
same way. Keep the raw plate too for display.
"""
import re
import datetime

# Cyrillic -> Latin homoglyphs used on UA plates (and a few common stragglers).
CYR2LAT = {
    "А": "A", "В": "B", "Е": "E", "І": "I", "К": "K", "М": "M", "Н": "H",
    "О": "O", "Р": "P", "С": "C", "Т": "T", "У": "Y", "Х": "X",
    # occasionally-seen extras that map to the same visual Latin letter
    "Ї": "I", "Й": "I", "Ё": "E", "Ѕ": "S",
}
NULLish = {"", "null", "none", "nan", "нема", "н/д", "-", "—", "x", "xx",
           # placeholders the government exports publish as if they were values:
           # 'Марка?' alone occupies 52% of the carrier feed's brand column.
           "марка?", "модель?", "не визначено?", "не застосовується"}


def norm_plate(s):
    """Canonical plate key, or None. 'А Т1142АА' -> 'AT1142AA'.

    Homoglyph Cyrillic is folded to Latin; any OTHER Cyrillic letter is KEPT
    as-is, never dropped. Trailer/agri plates use the full Cyrillic alphabet,
    and deleting the non-homoglyph letters silently collided distinct vehicles
    ('0159КИ' and '0159ЧКП' both became '0159K').
    """
    if s is None:
        return None
    s = str(s).strip()
    if s.lower() in NULLish:
        return None
    s = "".join(CYR2LAT.get(ch, ch) for ch in s.upper())
    s = re.sub(r"[^A-Z0-9Ѐ-ӿ]", "", s)
    return s or None


def plausible_plate(p):
    """True if p (already norm_plate'd) looks like a real road plate: 4-10 chars,
    at least one letter and one digit, no letter run longer than 4. Excludes
    VINs (>10), pure-numeric depot numbers, and operator names.

    The letter-run rule rejects transliterated Ukrainian prose that some
    municipal templates put in the plate column ('3 поверхова' -> '3OBEPXOBA',
    'не менше 21' -> 'HEMEHШE21'). Measured: 0 of 300k real registry plates have
    a run > 4 (the longest real run seen is 4, e.g. 'BAAA7867').
    # ponytail: run-length heuristic, catches word-shaped junk but not short
    # junk like 'HA2OKC'. Upgrade to a format whitelist only if that shows up
    # at scale — a whitelist risks rejecting real old-format/special plates.
    """
    if not p or not (4 <= len(p) <= 10):
        return False
    if not (any(c.isalpha() for c in p) and any(c.isdigit() for c in p)):
        return False
    return max(len(r) for r in re.findall(r"[^0-9]+", p) or [""]) <= 4


def find_plate(s):
    """Plate key from a cell that may bundle it with other text, or None.

    Municipal templates often write the whole vehicle into one cell
    ('БАЗ А079.32 ВІ3953АА' = brand model plate). Whole-cell first, so
    space-separated plates ('СВ 1106 АА') still win; only then fall back to the
    LAST plate-shaped token, which is where these templates put it.
    """
    whole = norm_plate(s)
    if plausible_plate(whole):
        return whole
    if s is None:
        return None
    std = find_plates(s)
    if std:
        return std[-1]
    hits = [p for p in (norm_plate(t) for t in re.split(r"[\s,;|]+", str(s)))
            if plausible_plate(p)]
    return hits[-1] if hits else None


# Standard 2004+ format LL DDDD LL, tolerant of the spaces councils type inside
# it ('АС 5258 ВВ'). Anchored so 'FC9003HX' inside a VIN-like run can't match.
STD_PLATE = re.compile(r"(?<![A-Z0-9])([A-Z]{2}) ?(\d{4}) ?([A-Z]{2})(?![A-Z0-9])")


def find_plates(s):
    """EVERY standard-format plate in a cell, in order. Kovel-style rosters put
    a whole route's fleet in one cell ('БАЗ, А079.14, АС 5258 ВВ, 20/19 | БАЗ,
    А079.14, АС 5259 ВВ, 20/19'): token-splitting saw 'АС','5258','ВВ' as three
    non-plates and returned the model code 'A07914' instead. Empty list when
    the cell holds no standard plate (old-format/trailer plates still go
    through find_plate's token fallback)."""
    if s is None:
        return []
    folded = "".join(CYR2LAT.get(ch, ch) for ch in str(s).upper())
    return [a + d + b for a, d, b in STD_PLATE.findall(folded)]


def clean(s):
    """Trimmed text or None; maps 'null'/placeholders to None."""
    if s is None:
        return None
    s = str(s).strip()
    return None if s.lower() in NULLish else s


def to_int(s):
    """First integer found in the value, or None (handles '5193', '1 390', '2,0')."""
    s = clean(s)
    if s is None:
        return None
    m = re.search(r"-?\d+", s.replace(" ", "").replace(" ", ""))
    return int(m.group()) if m else None


OPER_PREFIX = re.compile(r"^\s*(\d{1,4})\s*-\s*(.+)$", re.S)


def split_oper(code, name):
    """(oper_code, oper_name) with the code unfolded from the name.

    One registry variant ships the operation as 'CODE - TEXT' in a single column
    and no OPER_CODE at all (~900k of the newest rows), while other years send
    them separately. Left alone, the same operation lands under several
    oper_name values and is unqueryable by code — and since oper_name feeds the
    dedup hash, the variants also fail to dedup against each other.
    """
    code, name = clean(code), clean(name)
    m = OPER_PREFIX.match(name) if name else None
    if m:
        return (code or m.group(1)), clean(m.group(2))
    return code, name


def clean_vin(s):
    """VIN/chassis number, or None. Rejects placeholders like '0' or '///' that
    would otherwise batch unrelated vehicles under one join key (VIN '0' carried
    10 events across 7 different brands). Short Soviet chassis numbers ('47593')
    are real and kept."""
    v = clean(s)
    if not v:
        return None
    v = v.upper()
    return None if len(v) < 3 or len(set(v)) == 1 else v


def pos_int(s, hi=None):
    """A positive measurement, or None. 0/negative/absurd are not measurements:
    the fleet feed publishes own_weight=0 for 326k rows meaning 'not reported',
    and storing that as a real weight is a lie. `hi` caps physically-impossible
    values (a seats field holding 12032013 is a date that landed in the wrong
    column upstream)."""
    n = to_int(s)
    if n is None or n <= 0 or (hi is not None and n > hi):
        return None
    return n


def to_year(s):
    """A 4-digit make-year in a sane range, or None."""
    n = to_int(s)
    if n is None:
        return None
    if n < 100:  # 2-digit year
        n = 2000 + n if n <= 30 else 1900 + n
    return n if 1900 <= n <= 2100 else None


def to_date(s):
    """ISO yyyy-mm-dd from common UA forms, or None.

    Handles '01.01.24', '01.01.2024', '2024-01-01', '2024/1/1', and ISO
    datetimes like '2022-08-05T15:00:00'. 2-digit years pivot at 30.
    """
    s = clean(s)
    if s is None:
        return None
    s = s.split("T")[0].split(" ")[0].strip()   # '2025-07-04 03:38' (border queue)
    m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$", s)      # yyyy-mm-dd
    if m:
        y, mo, d = map(int, m.groups())
    else:
        m = re.match(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})$", s)  # dd.mm.yy(yy)
        if not m:
            return None
        d, mo, y = map(int, m.groups())
        if y < 100:
            y = 2000 + y if y <= 30 else 1900 + y
    if not (1900 <= y <= 2100):
        return None
    try:                      # real calendar date, not just 1<=d<=31
        return datetime.date(y, mo, d).isoformat()
    except ValueError:        # 31.02, 31.04, ...
        return None


def demo():
    # bundled multi-vehicle cells: every plate, spaces inside the plate joined
    cell = "БАЗ, А079.14, АС 5258 ВВ, 20/19 | Volkswagen Crafter, FC 9003 НХ, 18/4"
    assert find_plates(cell) == ["AC5258BB", "FC9003HX"], find_plates(cell)
    assert find_plate(cell) == "FC9003HX"          # no longer the model code
    assert find_plate("БАЗ А079.32 ВІ3953АА") == "BI3953AA"
    assert find_plates("WBAKV210300R24692") == []  # a VIN is not two plates
    assert norm_plate("А Т1142АА") == "AT1142AA"      # Cyrillic + space
    assert norm_plate("AT1142AA") == "AT1142AA"        # already Latin -> same key
    assert norm_plate("ВН7469ОХ") == "BH7469OX"        # Cyrillic В,Н,О,Х
    assert norm_plate(" null ") is None and norm_plate("") is None
    # non-homoglyph Cyrillic is preserved, never dropped: these two real plates
    # (a ГКБ trailer and a КАМАЗ truck) both collapsed to '0159K' before.
    assert norm_plate("0159КИ") != norm_plate("0159ЧКП")
    assert norm_plate("1927ХМП") == "1927XMП"          # Х,М fold; П survives
    assert len(norm_plate("АД1234ВГ")) == 8            # nothing silently deleted
    assert clean("Марка?") is None and clean("nan") is None   # source placeholders
    # transliterated prose from a mis-resolved municipal plate column
    assert not plausible_plate(norm_plate("3 поверхова"))     # '3 storey'
    assert not plausible_plate(norm_plate("не менше 21"))     # 'not less than 21'
    assert not plausible_plate(norm_plate("1-кімнатна"))      # '1-room'
    assert plausible_plate("AA1234BB") and plausible_plate("BAAA7867")  # real, run=4
    assert plausible_plate("1927XMП") and plausible_plate("D199078")    # old/transit
    # Junk keys like 'БАЗ А079.04' (bus model) and 'Б/Н 24' (без номера + seq no)
    # DO still pass plausible_plate — 230 such rows exist in fleet/stolen. Measured:
    # 0 of 230 collide with a real registry plate and 0 orphan a real vehicle, so
    # they are inert, and a hardcoded brand blocklist would cover 9 of ~36k brands
    # while needing forever-maintenance. Deliberately not "fixed".
    # ponytail: junk keys tolerated; if they ever cause a real mis-join, the
    # general rule is "reject plate_norm that equals the row's own brand/model
    # text", not a brand list.
    assert plausible_plate(norm_plate("БАЗ А079.04"))   # documents current behaviour
    assert pos_int("0") is None and pos_int("-1130") is None  # 0 is 'not reported'
    assert pos_int("12032013", hi=300) is None         # a date in the seats column
    assert pos_int("42", hi=300) == 42
    # one variant folds the code into the name and sends no OPER_CODE column
    assert split_oper(None, "315 - ПЕРЕРЕЄСТРАЦІЯ ТЗ") == ("315", "ПЕРЕРЕЄСТРАЦІЯ ТЗ")
    assert split_oper("100", "100 - ПЕРВИННА") == ("100", "ПЕРВИННА")   # same key as
    assert split_oper("100", "ПЕРВИННА") == ("100", "ПЕРВИННА")         # the bare form
    assert clean_vin("0") is None and clean_vin("///") is None  # placeholder, not a VIN
    assert clean_vin("47593") == "47593"                        # short Soviet chassis no
    assert to_year("2007") == 2007 and to_year("24") == 2024 and to_year("99") == 1999
    assert to_year("null") is None
    assert to_int("5 193") == 5193 and to_int("1,390") == 1
    assert to_date("31.02.2020") is None and to_date("31.04.21") is None  # not real dates
    assert to_date("01.01.24") == "2024-01-01"
    assert to_date("2022-08-05T15:00:00") == "2022-08-05"
    assert to_date("31.12.2013") == "2013-12-31"
    assert to_date("нема") is None
    assert clean("НЕМА") is None and clean(" Богдан ") == "Богдан"
    print("normalize demo OK")


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    demo()
