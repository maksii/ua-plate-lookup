#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
peek.py <file> [--rows N] [--sheet NAME] [--full-rows]

Universal, memory-safe previewer/validator for every data format in results/:
csv/ssv/txt, xlsx, xls, ods, json, xml. Prints encoding, structure, and the
first N rows/records so a human or agent can see exactly how to parse it.

Design goals:
- Never load a multi-GB file into memory (stream CSV, read_only xlsx, cap json).
- Report the *facts needed to parse*: encoding, delimiter, sheet layout,
  column headers, and whether a sheet looks like flat-table vs section/blocky.
- Exit non-zero only on a real read failure, so it doubles as a validator.

Used both by the characterization agents (via Bash) and as the reference
reader the ETL mirrors.
"""
import sys, os, json, csv, argparse, io
from charset_normalizer import from_bytes

BIG = 60 * 1024 * 1024  # above this, don't fully parse json/xml — sample instead


def detect_encoding(raw):
    b = from_bytes(raw).best()
    return (b.encoding if b else "utf-8") or "utf-8"


def sniff_delimiter(sample_text):
    try:
        d = csv.Sniffer().sniff(sample_text, delimiters=";,\t|")
        return d.delimiter
    except Exception:
        # fall back: whichever common delim appears most in the header line
        head = sample_text.splitlines()[0] if sample_text else ""
        return max(";,\t|", key=lambda c: head.count(c)) if head else ","


def peek_csv(path, rows):
    with open(path, "rb") as f:
        raw = f.read(65536)
    enc = detect_encoding(raw)
    sample = raw.decode(enc, errors="replace")
    delim = sniff_delimiter(sample)
    print(f"KIND: delimited-text")
    print(f"ENCODING: {enc}")
    print(f"DELIMITER: {delim!r}")
    print(f"SIZE_BYTES: {os.path.getsize(path)}")
    # stream just the first `rows`+1 lines, parse with csv for correct quoting
    with open(path, "r", encoding=enc, errors="replace", newline="") as f:
        reader = csv.reader(f, delimiter=delim)
        header = next(reader, None)
        print(f"N_COLUMNS: {len(header) if header else 0}")
        print("COLUMNS:", header)
        for i, row in enumerate(reader):
            if i >= rows:
                break
            print(f"ROW {i}: {row}")


def _print_table(name, matrix, rows):
    print(f"--- SHEET: {name} ---")
    if not matrix:
        print("  (empty)")
        return
    ncol = max((len(r) for r in matrix), default=0)
    print(f"  DIMS: >= {len(matrix)} rows (previewed) x {ncol} cols")
    for i, r in enumerate(matrix[:rows + 1]):
        tag = "HEADER?" if i == 0 else f"ROW {i-1}"
        print(f"  {tag}: {list(r)}")


def peek_xlsx(path, rows, only_sheet=None):
    import openpyxl
    print("KIND: xlsx-workbook")
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    print("SHEETS:", wb.sheetnames)
    for ws in wb.worksheets:
        if only_sheet and ws.title != only_sheet:
            continue
        matrix = []
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i > rows + 1:
                break
            matrix.append(row)
        _print_table(ws.title, matrix, rows)
    wb.close()


def peek_excel_pandas(path, rows, engine, only_sheet=None):
    import pandas as pd
    print(f"KIND: {engine}-workbook")
    xl = pd.ExcelFile(path, engine=engine)
    print("SHEETS:", xl.sheet_names)
    for name in xl.sheet_names:
        if only_sheet and name != only_sheet:
            continue
        df = xl.parse(name, header=None, nrows=rows + 1, dtype=str)
        _print_table(name, df.values.tolist(), rows)


def peek_json(path, rows):
    size = os.path.getsize(path)
    print("KIND: json")
    print(f"SIZE_BYTES: {size}")
    with open(path, "rb") as f:
        raw = f.read(BIG if size > BIG else size)
    enc = detect_encoding(raw[:65536])
    print(f"ENCODING: {enc}")
    if size > BIG:
        print("NOTE: large file — showing raw head only")
        print(raw[:2000].decode(enc, errors="replace"))
        return
    data = json.loads(raw.decode(enc, errors="replace"))
    if isinstance(data, list):
        print(f"TOP: list of {len(data)} records")
        if data:
            first = data[0]
            if isinstance(first, dict):
                print("KEYS:", list(first.keys()))
            for i, rec in enumerate(data[:rows]):
                print(f"REC {i}: {json.dumps(rec, ensure_ascii=False)[:400]}")
    elif isinstance(data, dict):
        print("TOP: object")
        print("KEYS:", list(data.keys()))
        # common CKAN/datastore shape: {"fields":[...], "records":[...]}
        for k in ("fields", "records", "result", "data"):
            if k in data and isinstance(data[k], list):
                print(f"  {k}: list of {len(data[k])}; first = "
                      f"{json.dumps(data[k][0], ensure_ascii=False)[:400] if data[k] else '[]'}")
        print(json.dumps(data, ensure_ascii=False)[:800])
    else:
        print("TOP:", type(data).__name__, repr(data)[:400])


def peek_xml(path, rows):
    import xml.etree.ElementTree as ET
    print("KIND: xml")
    print(f"SIZE_BYTES: {os.path.getsize(path)}")
    ctx = ET.iterparse(path, events=("start", "end"))
    root_tag = None
    records = []
    depth = 0
    rec_tag = None
    for ev, el in ctx:
        if ev == "start":
            if root_tag is None:
                root_tag = el.tag
            elif depth == 1 and rec_tag is None:
                rec_tag = el.tag
            depth += 1
        else:
            depth -= 1
            if el.tag == rec_tag and len(records) < rows:
                records.append({c.tag: (c.text or "").strip() for c in el})
                el.clear()
            if len(records) >= rows:
                break
    print(f"ROOT: {root_tag}")
    print(f"RECORD_TAG: {rec_tag}")
    for i, r in enumerate(records):
        print(f"REC {i}: {r}")


DISPATCH = {
    ".csv": peek_csv, ".ssv": peek_csv, ".txt": peek_csv,
    ".json": peek_json, ".xml": peek_xml,
}


def peek(path, rows=8, sheet=None):
    ext = os.path.splitext(path)[1].lower()
    # mangled csv extension from fetcher sanitize
    if ext == ".ßsv":
        ext = ".csv"
    print(f"FILE: {path}")
    print(f"EXT: {ext}")
    if ext in DISPATCH:
        DISPATCH[ext](path, rows)
    elif ext == ".xlsx":
        peek_xlsx(path, rows, sheet)
    elif ext == ".xls":
        peek_excel_pandas(path, rows, "xlrd", sheet)
    elif ext == ".ods":
        peek_excel_pandas(path, rows, "odf", sheet)
    else:
        print(f"UNSUPPORTED_EXT: {ext} (treated as opaque; not a data file)")
        return 2
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("file")
    ap.add_argument("--rows", type=int, default=8)
    ap.add_argument("--sheet", default=None)
    a = ap.parse_args()
    try:
        rc = peek(a.file, a.rows, a.sheet)
    except Exception as e:
        print(f"READ_ERROR: {type(e).__name__}: {e}")
        return 1
    return rc


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
