# UK-plates → unified vehicle database — repeatable pipeline

Turns the mirrored data.gov.ua datasets under `results/plates/` into one SQLite
lookup DB (`results/vehicles.db`) and a plate-lookup web UI. Every step is a
script under `script/`; re-running them reproduces the same output.

## Data families (what we ingest)

| kind | source | grain | table |
|------|--------|-------|-------|
| `national_registry` | МВС "Відомості про ТЗ та їх власників" (CSV, 2013-2026) | one row per **registration operation** | `registration_event` |
| `stolen` | Нацполіція + МВС "у розшуку" (JSON) | one wanted vehicle | `stolen_vehicle` |
| `carrier` | Укртрансбезпека licensed carriers (JSON, 36 GB) | one commercial vehicle | `fleet_vehicle` |
| `municipal_fleet` | ~90 міські ради bus/route lists (xlsx/xls/csv/ods/json) | one municipal vehicle | `fleet_vehicle` |

Out of scope (dropped): owner names/addresses, procurement, tariffs, statistics,
org registries, route tables and spec-equipment lists **without a plate**.

## The pipeline (run in order)

```bash
# 1. Inventory every dataset folder + file  ->  docs/inventory.json
python script/inventory.py plates

# 2. (one-time) characterise each folder with parallel agents -> docs/folders/<id8>.json
#    Orchestrated by the workflow; see script/characterize.workflow.js.
#    Reports carry scope (in/out), dataset_kind, encoding/sheet hints per file.

# 3. Apply the reviewed manual fixes (idempotent, encodes every hand decision)
python script/fix_reports.py

# 4. GATE A — structural only: every file addressed, schema valid, workbooks
#    name a sheet. It does NOT check that a mapping works: `field_map` is
#    documentation, never read by extract.py/etl.py.
python script/check_reports.py          # must print RED 0

# 5. GATE B — the real gate: runs the ACTUAL extractor over the ACTUAL bytes
python script/validate_mappings.py       # must print FAIL 0  (WARN = plate-less, ok)

# 5b. Column coverage — which source columns reach the DB and which are dropped
python script/coverage.py                # -> docs/coverage.json ('lost' = the deliverable)

# 6. Build / delta-sync the database
python script/etl.py                      # full build into results/vehicles.db
#   subset smoke test:  python script/etl.py --only municipal_fleet stolen --reset

# 7. Serve the lookup UI
python script/webapp.py                    # http://localhost:8000
```

## How column mapping actually works (important)

Agent-written column *names* proved unreliable (trailing spaces, embedded
newlines, two-header-row layouts, EN vs UA keys). So **column resolution is
deterministic, not agent-driven**:

- Fixed government schemas (registry, stolen, carrier) → explicit maps in
  `extract.py` (`REG_MAP`, `STOLEN_MAP`, `CARRIER_MAP`).
- Municipal files → `resolve.py`: reads the file's **real** headers, auto-detects
  the header row, maps via a synonym table, and — crucially — **identifies the
  plate column by its value pattern** (Ukrainian plate shape), overriding header
  guesses. This is why messy templates still work.

`extract.extract_file()` is the single reader used by BOTH the validator and the
ETL, so gate B tests exactly what the ETL loads.

## Plate matching (the key)

`normalize.norm_plate()` canonicalises every plate to one Latin form
(Cyrillic homoglyphs `АВЕІКМНОРСТУХ → ABEIKMHOPCTYX`, strip non-alnum, upper).
The registry stores Cyrillic, an OCR pipeline may read Latin — both collapse to
the same `plate_norm`, which is the indexed lookup key. The web app normalises
the query identically.

## Delta sync

`etl.py` is idempotent and incremental:
- **file level**: a source file whose `(rel, bytes)` is unchanged is skipped;
  a changed/new file is re-read.
- **row level**: every row carries a `row_hash` (UNIQUE, `INSERT OR IGNORE`), so
  overlapping yearly files and duplicate download copies never double-count.
Re-run `python script/etl.py` any time to fold in new/updated files.

## Lookup semantics

Given a plate → `plate_norm`:
- `registration_event WHERE plate_norm=? ORDER BY oper_date DESC` → identity +
  full registration history. Multiple distinct VINs for one plate = the plate
  was **re-used on different cars** (surfaced in the UI).
- `stolen_vehicle WHERE plate_norm=? OR vin IN (...)` → wanted flag.
- `fleet_vehicle WHERE plate_norm=?` → municipal/carrier/border-sighting info.

## Extending / fixing a mapping

- A whole dataset mis-scoped or mis-classified → add a line to `script/fix_reports.py`
  (`dataset_oos`, `file_oos`, `reclassify`, `file_map`) and re-run steps 3-6.
- A municipal header the resolver misses → add a pattern to `SYN` in
  `script/resolve.py`, re-run step 5 to confirm, then step 6.
- Always re-run gate B (step 5) after any change; FAIL 0 is the contract.

## Known limitations

- Exactly **one** registry export lacks a plate column: `reestrtz02.07.2026.csv`
  (published twice as byte-identical twins). Measured across all 32 registry
  files — 2013-2025 all carry `N_REG_NEW`. Conversely `VIN` only appears from the
  2021 export onward, which is why ~11.5M of 24.2M rows have a VIN.
- `region_koatuu` is stored as the raw KOATUU code (no code→name table yet).
- WARN files in gate B are sources with **no road plate to find**: municipal
  electric transport keyed by depot number, and templates whose plate column
  holds `null`/`-`/`не застосовується`. Loaded rows are dropped by the keep-rule;
  nothing searchable is lost. A WARN means "we parsed it and there was nothing
  identifiable", never "we failed to parse it" — that is FAIL, and FAIL must be 0.
- Columns present in a source but mapped to nothing are enumerated by
  `python script/coverage.py` (writes `docs/coverage.json`). Anything it lists as
  `lost` is either a real gap or needs a recorded reason in the relevant map in
  `extract.py`. Deliberate drops are commented there, not left silent.
