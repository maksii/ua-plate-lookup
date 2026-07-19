#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Shared row reader used by BOTH the mapping validator and the ETL, so what we
verify is exactly what we load. Given a file + the parse facts from its report
(encoding, delimiter, sheet, header_row), yields dict rows keyed by a NORMALISED
header (BOM/nbsp/space stripped, casefolded). `map_row` then projects a raw row
onto canonical fields via the report's field_map.

Header matching is normalised on both sides because real headers carry BOMs,
stray spaces and mixed case ('\\ufeff uid ', 'N_REG_NEW', ' vehicleNumber ').
A field_map value that matches no header is a *bad mapping* — the validator
turns that into a hard failure instead of silently yielding nulls.
"""
import os, csv, json, io
from charset_normalizer import from_bytes

csv.field_size_limit(1 << 24)


def nkey(s):
    """Normalise a header/key for matching."""
    if s is None:
        return ""
    return str(s).replace("﻿", "").replace("\xa0", " ").strip().casefold()


def detect_encoding(path, nbytes=65536):
    raw = open(path, "rb").read(nbytes)
    b = from_bytes(raw).best()
    return (b.encoding if b else "utf-8") or "utf-8"


def sniff_delim(path, encoding, default=";"):
    """Guess the delimiter from the first non-empty line (handles ,;\\t|)."""
    with open(path, "r", encoding=encoding, errors="replace", newline="") as f:
        for line in f:
            if line.strip():
                try:
                    return csv.Sniffer().sniff(line, delimiters=",;\t|").delimiter
                except Exception:
                    return max(",;\t|", key=line.count)
    return default


# ---- delimited (csv / ssv / txt) ------------------------------------------

def iter_delimited(path, encoding=None, delimiter=";", header_row=0, limit=None):
    encoding = encoding or detect_encoding(path)
    with open(path, "r", encoding=encoding, errors="replace", newline="") as f:
        reader = csv.reader(f, delimiter=delimiter or ";")
        for _ in range(header_row or 0):
            next(reader, None)
        header = next(reader, None)
        if header is None:
            return
        keys = [nkey(h) for h in header]
        for i, row in enumerate(reader):
            if limit is not None and i >= limit:
                break
            yield {keys[j]: row[j] for j in range(min(len(keys), len(row)))}


# ---- workbooks (xlsx / xls / ods) -----------------------------------------

def _rows_xlsx(path, sheet):
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb[sheet] if sheet and sheet in wb.sheetnames else wb.worksheets[0]
    for row in ws.iter_rows(values_only=True):
        yield list(row)
    wb.close()


def _rows_pandas(path, sheet, engine):
    import pandas as pd
    xl = pd.ExcelFile(path, engine=engine)
    name = sheet if sheet in xl.sheet_names else xl.sheet_names[0]
    df = xl.parse(name, header=None, dtype=object)
    for row in df.itertuples(index=False, name=None):
        yield list(row)


def iter_workbook(path, ext, sheet=None, header_row=0, limit=None):
    if ext == ".xlsx":
        gen = _rows_xlsx(path, sheet)
    elif ext == ".xls":
        gen = _rows_pandas(path, sheet, "xlrd")
    elif ext == ".ods":
        gen = _rows_pandas(path, sheet, "odf")
    else:
        raise ValueError(f"not a workbook ext: {ext}")
    header = None
    kept = 0
    for idx, row in enumerate(gen):
        if idx < (header_row or 0):
            continue
        if header is None:
            header = [nkey(c) for c in row]
            continue
        if limit is not None and kept >= limit:
            break
        kept += 1
        d = {}
        for j in range(min(len(header), len(row))):
            if header[j]:
                v = row[j]
                d[header[j]] = "" if v is None else str(v)
        yield d


# ---- json -----------------------------------------------------------------

def _records_from_obj(data):
    """Normalise the 2 json shapes we see into a flat record iterator."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("records", "data", "result"):
            if isinstance(data.get(k), list):
                return data[k]
        # municipal shape: {"<sheet name>": [ {...}, ... ]}
        vals = [v for v in data.values() if isinstance(v, list)]
        if len(vals) == 1:
            return vals[0]
        if vals:
            return [r for v in vals for r in v]
    return []


def iter_json(path, limit=None):
    data = json.load(open(path, encoding="utf-8-sig", errors="replace"))  # utf-8-sig strips BOM
    for i, rec in enumerate(_records_from_obj(data)):
        if limit is not None and i >= limit:
            break
        if isinstance(rec, dict):
            yield {nkey(k): rec[k] for k in rec}


def json_head(path, n=20, maxbytes=2_000_000):
    """Stream the first n top-level objects of a big JSON array without a full
    parse — enough to validate keys on multi-GB files. Brace-depth scanner."""
    out = []
    buf = ""
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        buf = f.read(maxbytes)
    # find start of array
    depth = 0
    start = None
    instr = False
    esc = False
    for i, ch in enumerate(buf):
        if instr:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                instr = False
            continue
        if ch == '"':
            instr = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start is not None:
                try:
                    rec = json.loads(buf[start:i + 1])
                    if isinstance(rec, dict):
                        out.append({nkey(k): rec[k] for k in rec})
                except Exception:
                    pass
                start = None
                if len(out) >= n:
                    break
    return out


# ---- raw rows (lists) for header auto-detection ---------------------------

def raw_rows(path, ext, encoding=None, delimiter=";", sheet=None, limit=None):
    """Yield raw rows as lists (no header interpretation). For workbooks, `sheet`
    picks the sheet; None = first sheet."""
    ext = ".csv" if ext in (".ßsv", ".ssv") else ext
    if ext in (".csv", ".txt"):
        encoding = encoding or detect_encoding(path)
        if not delimiter:
            delimiter = sniff_delim(path, encoding)
        with open(path, "r", encoding=encoding, errors="replace", newline="") as f:
            for i, row in enumerate(csv.reader(f, delimiter=delimiter)):
                if limit is not None and i >= limit:
                    break
                yield row
    elif ext == ".xlsx":
        gen = _rows_xlsx(path, sheet)
    elif ext == ".xls":
        gen = _rows_pandas(path, sheet, "xlrd")
    elif ext == ".ods":
        gen = _rows_pandas(path, sheet, "odf")
    else:
        raise ValueError(f"raw_rows: unsupported ext {ext}")
    if ext in (".xlsx", ".xls", ".ods"):
        for i, row in enumerate(gen):
            if limit is not None and i >= limit:
                break
            yield ["" if v is None else v for v in row]


def sheet_names(path, ext):
    ext = ext.lower()
    if ext == ".xlsx":
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True)
        names = list(wb.sheetnames); wb.close(); return names
    if ext in (".xls", ".ods"):
        import pandas as pd
        return pd.ExcelFile(path, engine="xlrd" if ext == ".xls" else "odf").sheet_names
    return [None]


# ---- unified row iterator over a report file entry ------------------------

def iter_file(path, ext, fo, limit=None):
    """Yield normalised rows for a report 'file' object fo (its parse facts)."""
    ext = ".csv" if ext in (".ßsv", ".ssv") else ext
    if ext in (".csv", ".txt"):
        yield from iter_delimited(path, fo.get("encoding"), fo.get("delimiter") or ";",
                                  fo.get("header_row") or 0, limit)
    elif ext in (".xlsx", ".xls", ".ods"):
        yield from iter_workbook(path, ext, fo.get("sheet"), fo.get("header_row") or 0, limit)
    elif ext == ".json":
        if limit is not None and os.path.getsize(path) > 20_000_000:
            yield from json_head(path, limit)
        else:
            yield from iter_json(path, limit)
    else:
        raise ValueError(f"unsupported ext {ext}")


def map_row(row, field_map):
    """Project a normalised raw row onto canonical fields.
    field_map: {canonical: source_col}. Non-string values (e.g. True) are
    treated as constants. Returns {canonical: value_or_None} and the set of
    source columns that were NOT found in the row (for validation)."""
    out, missing = {}, set()
    for canon, src in field_map.items():
        if not isinstance(src, str):
            out[canon] = src            # literal constant (e.g. stolen=True)
            continue
        key = nkey(src)
        if key in row:
            out[canon] = row[key]
        else:
            out[canon] = None
            missing.add(src)
    return out, missing
