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
# 0. Mirror data.gov.ua (resumable). --diff is a dry run that lists what is
#    NEW / CHANGED upstream and EXTRA locally, using CKAN's size/last_modified;
#    the real run then skips every unchanged resource without touching it and
#    only unzips what it downloaded (so the ETL's mtime delta key stays valid).
python script/datagovua_fetch.py --diff
python script/datagovua_fetch.py

# 1. Inventory every dataset folder + file  ->  docs/inventory.json
python script/inventory.py plates

# 2. (one-time) characterise each folder with parallel agents -> docs/folders/<id8>.json
#    Orchestrated by the workflow; see script/characterize.workflow.js.
#    Reports carry scope (in/out), dataset_kind, encoding/sheet hints per file.

# 2b. Files that appear in an already-characterised folder on a later fetch
#    (a new monthly registry export, a council's new roster) do NOT need the
#    workflow: peek them, then list them in fix_reports.py (file_add / NEW_FILES)
#    or, for a brand-new folder, write docs/folders/<id8>.json by hand — gate B
#    below is what proves the mapping either way.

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

# 6b. Region names: КОАТУУ classifier -> dim_koatuu (once; re-run after --reset)
python script/koatuu.py

# 6c. Canonical spellings. etl.py already canonicalises every row it loads
#     (canon.canon_row); run --apply only after changing a rule or an alias
#     table, to rewrite what is already in the DB. --report lists the clusters.
python script/canon.py --vocab --report --apply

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
- **file level**: a source file whose `(rel, bytes, mtime)` is unchanged is
  skipped; a changed/new file is re-read. A refreshed feed republished under the
  same name (`carswanted.json`) keeps its `source_file.id`, so rows loaded from
  its earlier versions keep their provenance.
- **row level**: every row carries a `row_hash` (UNIQUE, `INSERT OR IGNORE`), so
  overlapping yearly files and duplicate download copies never double-count.
Re-run `python script/etl.py` any time to fold in new/updated files.

## One spelling per thing

`script/canon.py` gives brand/model/colour/kind/body/fuel one canonical
spelling: deterministic rules (case, whitespace, dashes, mixed Cyrillic/Latin
look-alikes, the registry's `'BRAND  MODEL'` glue, the EU category suffix on
body styles), a vocabulary of the registry's own spellings with row counts
(`docs/aliases/vocab.json`, decides script when both readings exist), and
curated alias tables (`docs/aliases/<field>.json`: transliterations, synonyms,
other languages, junk → NULL). `row_hash` is computed over the raw values
before canonicalisation, so idempotency is untouched, and every changed
spelling is recorded in the `alias` table (built from the raw values by
`--apply` before it rewrites them, fed by the ETL afterwards) so a lookup by
the old value still finds its rows. Add an alias → re-run `canon.py --apply`;
the report (`docs/canon_report.md`) shows what merged. Rules that need the
model to pick the make live in `docs/aliases/brand_by_model.json`.

Rewriting an already-canonical DB is safe (idempotent — `--apply` twice
changes nothing, and `verify` checks that no (brand, model) pair would change
again), but a rule that CHANGES a decision (e.g. `LIAZ` no longer folded into
`ЛИАЗ`) can only be undone from the raw values: keep
`results/vehicles.pre-canon.db` (or rebuild from the mirror) and re-apply from
it, as was done on 2026-08-26. Model spellings that differ only by
spaces/dashes/dots within one make are snapped to the make's most frequent
spelling; that data-derived list is written to
`docs/aliases/model_generated.json` so the ETL applies the same choice to new
rows. Curated `docs/aliases/model.json` entries win over generated ones.

Source-mapping fixes that came out of the 2026-08-26 review (resolver /
loader, need a reload of the kind): `agencyId` / `carrierId` → `okpocode`,
`capacity_seated` (not total `capacity`) → `seats`, chassis / engine numbers
get the same placeholder rejection as VINs, `region_koatuu` is zero-padded to
10 digits, VIN lookups in the web app try both look-alike readings (the
registry stores ~8 k VINs with Cyrillic letters as published).

## Snapshot feeds are history, not state

Only the registry is an operations log. The wanted list, the carrier register,
the border queue and the municipal rosters are re-published whole, so the ETL
never deletes their rows: each row carries `first_seen`/`last_seen` (the
publisher snapshot dates it was present in, from `source_file.published_at`,
which the fetcher records from CKAN into `_resources.json`) and
`stolen_vehicle.is_current` marks presence in the newest wanted list. The
validity columns the feeds publish (`status`, `date_from`, `date_to`, `place`)
are part of the fleet row identity, so a renewed licence or a later crossing is
a new row. After changing a map or the hash, reload a kind from scratch with
`python script/etl.py --rebuild carrier municipal_fleet stolen` — the registry
is untouched.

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

- The 2026 registry exports (`reestrtz02.07.2026.csv`, superseded upstream by
  `reestrtz_07.2026.csv` on 2026-08-19) lack a plate column: rows keep on VIN
  only. 2013-2025 all carry `N_REG_NEW`. Conversely `VIN` only appears from the
  2021 export onward, which is why roughly half the registry rows have a VIN.
- `results/plates/` holds more registry/carrier files than data.gov.ua lists
  today. Two different reasons, told apart by sha1 on 2026-08-25:
  36 files are **byte-identical second downloads** (the first mirror run fetched
  three datasets twice — unstable CKAN page order plus a `unique()` that treated
  an existing file as a name collision, both fixed in `datagovua_fetch.py`);
  they are listed in `fix_reports.TWINS`, excluded from the ETL, and safe to
  delete. The other **130 carrier snapshots are distinct content that the
  publisher has since removed** from the dataset (151 resources remain upstream);
  they stay in scope — they are history nobody can re-download. `--diff` shows
  both groups as EXTRA.
- The stolen tables are append-only snapshots: a vehicle removed from the
  wanted list upstream is still in `stolen_vehicle` from the earlier load.
- `region_koatuu` is the raw KOATUU code; `dim_koatuu` (script/koatuu.py) names
  94.3% of rows exactly and the rest at raion level (see DATABASE.md).
- WARN files in gate B are sources with **no road plate to find**: municipal
  electric transport keyed by depot number, and templates whose plate column
  holds `null`/`-`/`не застосовується`. Loaded rows are dropped by the keep-rule;
  nothing searchable is lost. A WARN means "we parsed it and there was nothing
  identifiable", never "we failed to parse it" — that is FAIL, and FAIL must be 0.
- Columns present in a source but mapped to nothing are enumerated by
  `python script/coverage.py` (writes `docs/coverage.json`). Anything it lists as
  `lost` is either a real gap or needs a recorded reason in the relevant map in
  `extract.py`. Deliberate drops are commented there, not left silent.
