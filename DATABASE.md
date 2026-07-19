# vehicles.db — consumer guide

A single SQLite file, `results/vehicles.db` (5.2 GB), built from Ukrainian
open-data vehicle registers. Purpose: **look up a license plate → know the car**
(make/model/year/colour/type), its **registration history**, whether it is
**wanted/stolen**, and any **operator** (municipal route / commercial carrier /
border sighting).

- Engine: SQLite 3. Open **read-only**: `file:results/vehicles.db?mode=ro` (uri=True).
- Safe to query while it is being rebuilt (WAL mode) — verified: 15/15 reads
  during an 18.7 s / 1.2M-row write succeeded, unblocked, each seeing the latest
  commit. Note this is a *concurrency* guarantee, not a durability one: the ETL
  writes with `synchronous=OFF`, which survives a killed process but not an OS
  crash or power loss mid-build. If a build is interrupted that way, rebuild
  rather than trusting the file.
- All text values are as published — mostly **Ukrainian, UPPERCASE**. Dates are ISO `YYYY-MM-DD`. Missing = `NULL`.
- How it is (re)built / refreshed: see `docs/PIPELINE.md` (idempotent, delta-syncable).

## ⚑ The one thing you must get right: `plate_norm`

Never query on the raw plate. Every table has an indexed **`plate_norm`** — a
canonical Latin key. Ukrainian plates are written with Cyrillic letters that look
identical to Latin (`АВЕІКМНОРСТУХ`), and your OCR/input may be either. Normalize
your query plate the SAME way before matching:

```python
import re
CYR2LAT = {"А":"A","В":"B","Е":"E","І":"I","К":"K","М":"M","Н":"H",
           "О":"O","Р":"P","С":"C","Т":"T","У":"Y","Х":"X"}
def norm_plate(s):
    if not s: return None
    s = "".join(CYR2LAT.get(c, c) for c in s.upper())
    return re.sub(r"[^A-Z0-9Ѐ-ӿ]", "", s) or None
# norm_plate("АВ1508ВН") == norm_plate("AB1508BH") == "AB1508BH"
# norm_plate("1927ХМП") == "1927XMП"   <-- П has no Latin lookalike: KEPT, not dropped
```

⚠ **Only the 12 homoglyph letters are folded to Latin. Every other Cyrillic
letter is kept as-is.** Older trailer/agricultural plates use the full Ukrainian
alphabet (`З Ж Ч Г Ф И Л П …`), and deleting those letters used to collide
distinct vehicles — `0159КИ` and `0159ЧКП` both became `0159K`. A `plate_norm`
may therefore contain Cyrillic characters; do not strip them client-side.

(Reference impl: `script/normalize.py::norm_plate`. VINs are stored uppercased in `vin`.)

## Tables

### `registration_event` — МВС registry, one row per registration OPERATION
The history backbone. A car (identified by `vin`) accrues many events; a plate
(`plate_norm`) may appear on **different** VINs over time (re-used plate).

| column | meaning |
|---|---|
| `plate_norm`, `plate` | normalized key / raw plate (`N_REG_NEW`). May be `NULL` (see gotchas) |
| `vin` | VIN / body number |
| `oper_code` | registration operation code (first reg, re-reg, transfer, deregister…) |
| `oper_name_id` → `dim_oper_name` | operation text — **join to read it** |
| `oper_date` | date of the operation (ISO) |
| `brand`, `model`, `make_year` | vehicle (plain text — filter/LIKE directly) |
| `color_id`, `kind_id`, `body_id`, `purpose_id`, `fuel_id` | → `dim_color`, `dim_kind`, `dim_body`, `dim_purpose`, `dim_fuel` |
| `capacity_cc` | engine cm³ |
| `power_kw` | engine power kW. **Only the 2026 export publishes it** (59% filled there); NULL on every earlier year |
| `own_weight`, `total_weight` | kg |
| `dep_id` → `dim_dep` | service centre |
| `region_koatuu`, `person_type` | region KOATUU code / owner type `P`(private) `J`(legal) — **no owner name** |

#### ⚠ `dim_*` lookup tables

Seven low-cardinality columns are stored as integer ids, not text — `oper_name`
alone is 279 distinct values repeated across 24.2M rows (2.75 GB). Each has a
table `dim_<column>(id INTEGER PRIMARY KEY, val TEXT UNIQUE)`; **`LEFT JOIN`** it
(ids may be `NULL`) to get the text back:

```sql
SELECT r.oper_date, n.val AS oper_name, r.brand, r.model, k.val AS kind
FROM registration_event r
LEFT JOIN dim_oper_name n ON n.id = r.oper_name_id
LEFT JOIN dim_kind      k ON k.id = r.kind_id
WHERE r.plate_norm = :P
ORDER BY r.oper_date DESC, r.id DESC;
```

To filter *by* one of these, resolve the id first —
`WHERE oper_name_id = (SELECT id FROM dim_oper_name WHERE val = ?)` — but know
what that does and does not buy you. ⚠ **It is not faster.** There is no index on
`oper_name_id`, so this form and the join-then-filter form compile to the same
`SCAN registration_event` and measure the same (3533 ms vs 3729 ms over 24.2M
rows — within noise). Resolving the id first only avoids re-reading the dim per
row; it does not avoid the scan. Any query filtering by a dim value is a full
scan unless you also bound it by an indexed column (`plate_norm`, `vin`). If you
need this access path often, add `CREATE INDEX ix_re_operid ON
registration_event(oper_name_id, oper_date)` — it does not exist today.
`brand` and `region_koatuu` are deliberately left as plain text so the common
`LIKE`/filter queries need no join. `stolen_vehicle` and `fleet_vehicle` keep all
their columns as text — they are small enough that normalizing them buys nothing.

### `stolen_vehicle` — wanted / stolen flag (Нацполіція + МВС)
| column | meaning |
|---|---|
| `plate_norm`, `plate`, `vin`, `chassis_no`, `engine_no` | identifiers |
| `brand`, `model`, `color`, `kind` | vehicle |
| `seizure_date` | when reported stolen/seized (ISO) |
| `organ_unit` | police unit that filed it |
| `source_kind` | `stolen` |

### `fleet_vehicle` — operator info (municipal + carrier + border)
| column | meaning |
|---|---|
| `plate_norm`, `plate`, `vin` | identifiers |
| `brand`, `model`, `make_year`, `kind`, `seats`, `own_weight` | vehicle |
| `body`, `color`, `fuel` | ⚠ **effectively always NULL** — see below |
| `operator` | municipal carrier / ФОП / licensed carrier name (**drifts** — see below) |
| `okpocode` | carrier's ЄДРПОУ/ІПН — the **stable** operator identity. Carrier feed only |
| `route` | municipal route id/name (carriers: `NULL`) |
| `region` | source org, **not geography** (see gotchas) |
| `source_kind` | `carrier` \| `municipal_fleet` \| `border_queue` |

⚠ **`body` is NULL on 100% of rows** (0 of 642,092) and `color`/`fuel` are NULL on
~99.9% (167 and 375 rows). No source feeding this table publishes a body column,
and only a handful of municipal templates carry colour/fuel. Do not build on
them; use `registration_event` (joined by `vin` or `plate_norm`) for those facts.

⚠ **Join carriers on `okpocode`, not `operator`.** The carrier register is 302
snapshots and the operator's *name* changes within one legal entity
(`ТОВ "ШАХІН"` → `ТЗОВ "ШАХІН"`, `ПАТ ГЕМОПЛАСТ` → `ПАТ ПІДПР. ПО ВИРОБ. З ПОЛІМ.
МАТ. ГЕМОПЛАСТ`). 44,026 vehicles carry more than one operator string. Roughly
a third of those are a rename; the other two thirds are a **genuine change of
operator** — the vehicle really moved between companies. Only `okpocode` tells
the two apart, and near-identical names can be different companies
(`ТОВ "КИЙ - АВТОТРАНС"` = 38250128 vs `ТОВ "КИЙАВТОТРАНС"` = 30050768).

Every table also has `id`, `source_id` (→ `source_file`), `row_hash` (dedup key).
Indexes exist on `plate_norm` and `vin` for all three tables.

## Data at a glance

| table | rows | distinct plates | notes |
|---|---|---|---|
| `registration_event` | 24,258,249 | 16,393,017 | operations 2013-01-01 … 2026-06-30; 23.2M have a plate, 11.5M have a VIN; 532,004 have `power_kw` |
| `stolen_vehicle` | 76,031 | 66,320 | 60,001 distinct VINs |
| `fleet_vehicle` | 627,300 | 526,137 | carrier 570,878 · border_queue 48,565 · municipal 7,857 |

`fleet_vehicle` is ~14.8k rows smaller than the previous build and that is a fix,
not a loss: **0 distinct VINs and +5 distinct plates**. The carrier feed shed
15,492 rows that were the same vehicle under a renamed operator (now deduped on
`okpocode`), 52 junk-plate rows with no VIN were dropped, and 752 real vehicles
were added — 483 from a wrongly-excluded source and 269 recovered where a model
column had been mistaken for the plate column.

Storage: 1,270,523 pages × 4,096 B. `registration_event` plus its two indexes and
its `row_hash` unique index is ~92% of the file; `row_hash` overall is ~20-25%.
`freelist_count` is 0, so **`VACUUM` would reclaim nothing** — don't bother.
`PRAGMA integrity_check` (full, not quick) returns `ok` in 392 s.

## Example queries

Resolve `plate_norm = P` from the user's plate first, then:

```sql
-- 1) Current identity + full registration history (newest first)
SELECT r.oper_date, n.val AS oper_name, r.brand, r.model, r.make_year,
       c.val AS color, k.val AS kind, r.vin, r.region_koatuu
FROM registration_event r
LEFT JOIN dim_oper_name n ON n.id = r.oper_name_id
LEFT JOIN dim_color     c ON c.id = r.color_id
LEFT JOIN dim_kind      k ON k.id = r.kind_id
WHERE r.plate_norm = :P
ORDER BY r.oper_date DESC, r.id DESC;
--   row[0] = latest known identity. >1 distinct vin  ⇒  plate re-used on
--   different cars (surface this as a warning).

-- 2) Is it wanted/stolen?  (by plate, and by any VIN the plate has)
SELECT brand, model, color, seizure_date, organ_unit
FROM stolen_vehicle WHERE plate_norm = :P;
-- stronger: also match VINs found in step 1
SELECT * FROM stolen_vehicle WHERE vin IN (:vin1, :vin2, ...);

-- 3) Operator / route / carrier / border sightings
SELECT operator, route, region, source_kind, brand, model, seats, vin
FROM fleet_vehicle WHERE plate_norm = :P;

-- 4) Lookup by VIN instead of plate (works across all three tables)
SELECT * FROM registration_event WHERE vin = :VIN ORDER BY oper_date DESC;

-- 5) Filter BY a dim value: resolve the id first, don't join-then-filter
SELECT plate_norm, oper_date, brand, model FROM registration_event
WHERE oper_name_id = (SELECT id FROM dim_oper_name WHERE val = :NAME)
  AND oper_date >= '2024-01-01';
```

Reference “do it all” implementation: `script/webapp.py::lookup()` runs exactly
these and returns one JSON object (identity, events, vins, stolen, fleet). You can
copy its logic or hit its HTTP API: `GET /api/lookup?plate=<raw plate>`.

## Gotchas

- **Query on `plate_norm`, never `plate`.** Normalize input identically.
- **`brand` is raw publisher text — always `LIKE`, never `=`.** It is deliberately
  not normalised into a dim table (so you can filter without a join), but the
  sources spell one manufacturer many ways: `MERCEDES-BENZ` (34,081),
  `MERCEDES BENZ` (10,871), `Mercedes-Benz` (97), `MERCEDES` (58),
  `Mercedes-benz` (42) — in `fleet_vehicle` alone, which has 815 distinct brand
  strings. `WHERE brand = 'MERCEDES-BENZ'` silently misses a quarter of them. Use
  `WHERE upper(brand) LIKE 'MERCEDES%'`. The registry's `brand` is worse: it often
  carries brand+model together (`'SSANG YONG  REXTON'`).
- **`plate_norm` can be `NULL`** on some `registration_event`/`fleet_vehicle` rows:
  the row was kept for its **VIN** because its plate was absent/implausible. Filter
  `plate_norm IS NOT NULL` for plate stats; use the `vin` index for those cars.
- **Plate re-use:** one `plate_norm` with multiple distinct `vin`s = the plate was
  on different vehicles over time. Disambiguate by `vin` + `oper_date`. 98.1% of
  plates map to exactly one VIN; the extremes are genuine vanity-plate re-issues
  (`AA2000MM` = 21 VINs, each a re-registration onto the next owner's car).
- **Dealer/trade plates are not vehicle identities.** A few plates (e.g. `05A0001`)
  carry dozens of unrelated cars — a dealer plate used for deregistration-for-sale.
  If one `plate_norm` returns many VINs with the *same* `oper_name`, treat it as a
  trade plate, not a vehicle.
- **The registry is an operations log starting 2013, not a census.** A car
  registered before 2013 with no later operation never appears. This is why only
  ~31% of stolen plates have registry history — absence is not evidence the
  vehicle is unregistered.
- **`fleet_vehicle.plate` can be stale** — a carrier snapshot may predate a
  re-plating, so the same VIN appears under a different plate in the registry.
  Fall back to `vin` when a fleet plate finds no registry match.
- **`fleet_vehicle.region` is the reporting organisation, not geography.**
  Measured: `carrier` (586,370 rows, 91.3%) is the single constant
  `'Державна служба України з безпеки на транспорті (Укртрансбезпека)'`;
  `border_queue` (48,565, 7.6%) is likewise one constant
  `'Міністерство розвитку громад та територій України'`. Only `municipal_fleet`
  (7,157 rows, 1.1%) carries real localities — 73 distinct ones. The column is
  misnamed; treat it as `source_org`. It is not renamed only because it is in
  `webapp.py` and any consumer's queries, and renaming buys nothing but churn.
- **`oper_code` does not uniquely determine `oper_name`.** 61 of 184 codes carry
  more than one name spelling, covering 12.0M rows (49.6% of the table) — mostly
  substantive rewording across years, not whitespace (code 400 genuinely bundles
  two different operations: conversion with and without gas equipment). Group by
  `oper_code` if you want operations; group by `oper_name_id` if you want the
  exact published wording. Do not assume they are interchangeable.
- **`dim_dep` overcounts real service centres ~3-4×** (721 values for an
  estimated ~170-250 real offices). The same office appears across naming eras
  (`(1204) Криворізьке ВРЕР` → `Центр 1242` → `ТСЦ 1242`). The registry's own
  `dep_code` does **not** fix this — the code was reissued at the same boundary
  the name changed (1242 → 12241), which is why it is deliberately not ingested.
- **Only `reestrtz02.07.2026.csv` has no plate column** (~900k rows, the newest
  data): its export folds the operation into one SQL-expression column and omits
  `N_REG_NEW`, `OPER_CODE` and `REG_ADDR_KOATUU` entirely. The other `reestrtz*`
  years (2022–2025) DO have plates. Those ~900k rows are VIN-searchable only.
- **Measurements are NULL when not reported, never 0.** `capacity_cc`,
  `own_weight`, `total_weight`, `seats` reject 0/negative/absurd values at load —
  the fleet feed publishes `own_weight: 0` for ~326k rows meaning "not reported",
  and a seats field occasionally holds a date (`12032013`). Do not read 0 as a
  measurement; it will not appear.
- **No owner identities** — registry has only `person_type` (P/J) + `region_koatuu`
  (raw KOATUU code, no name table yet). This is by design (privacy).
- **Rows are deduped** (`row_hash`), so counts reflect distinct records, not raw
  source lines (source publishes heavy duplicate snapshots).
- Open read-only and set a `busy_timeout`; the ETL may hold a write connection.
```python
con = sqlite3.connect("file:results/vehicles.db?mode=ro", uri=True, timeout=5)
```
