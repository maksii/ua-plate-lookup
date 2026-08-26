# vehicles.db — consumer guide

A single SQLite file, `results/vehicles.db` (5.4 GB), built from Ukrainian
open-data vehicle registers. Purpose: **look up a license plate or VIN → the
vehicle's history**: identity (make/model/year/colour/type), every registration
operation since 2013, whether it is or **was** wanted/stolen, and every operator
relationship (municipal route / licensed carrier / border crossing) with its
validity dates. Start with the `vehicle_timeline` view below.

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

### `stolen_vehicle` — wanted / stolen, with history (Нацполіція + МВС)
| column | meaning |
|---|---|
| `plate_norm`, `plate`, `vin`, `chassis_no`, `engine_no` | identifiers |
| `brand`, `model`, `color`, `kind` | vehicle |
| `seizure_date` | when it was stolen/seized (ISO) |
| `insert_date` | when the record entered the wanted register (often months after `seizure_date`) — the earliest date a lookup could have flagged it |
| `organ_unit` | police unit that filed it |
| `first_seen`, `last_seen` | publisher snapshot dates this record was present in (see *Snapshot history* below) |
| `is_current` | `1` = in the **latest** wanted list; `0` = **was** wanted, no longer listed |
| `source_kind` | `stolen` |

⚑ **Rows are never deleted when a car leaves the wanted list.** Check
`is_current`: `1` means wanted now; `0` means it was wanted between `first_seen`
and `last_seen` and has since dropped off the list — the car was recovered, or
the plates were re-issued/re-used. Both states matter to an operator: a plate
that was on a stolen car and now sits on a different VIN is a signal, not noise.

### `fleet_vehicle` — operator relationships and sightings (municipal + carrier + border)
One row = one **(vehicle, operator, validity)** relationship or one border
sighting. The same bus under the same carrier across 300 register snapshots is
one row; a renewed licence, a change of operator, or another border crossing
is another row. That is the history.

| column | meaning |
|---|---|
| `plate_norm`, `plate`, `vin` | identifiers |
| `brand`, `model`, `make_year`, `kind`, `seats`, `own_weight` | vehicle. `seats` is the **seated** capacity in every source (the GTFS-style municipal template also publishes total and standing capacity; those are not loaded) |
| `body` | body style: from the carrier feed's type column (`СІДЛОВИЙ ТЯГАЧ`, `ФУРГОН`, `МІКРОАВТОБУС`…), NULL where the source has none |
| `color`, `fuel` | ⚠ NULL on ~99.9 % of rows — see below |
| `operator` | municipal carrier / ФОП / licensed carrier name (**drifts** — see below) |
| `okpocode` | operator's ЄДРПОУ/ІПН — the **stable** operator identity. All carrier rows; municipal rows whose template carries `agencyId` (49 of 59 files); border rows with `carrierId` |
| `route` | municipal route id/name (carriers: `NULL`) |
| `status` | `carrier`: licence status (`Видана ліцензіату`, `Анульована`…) · `municipal_fleet`: `використовується`… · `border_queue`: queue status |
| `date_from`, `date_to` | `carrier`: licence start/end · `municipal_fleet`: on this route from/until · `border_queue`: entry/exit **date** of the crossing (time of day dropped) |
| `place` | `border_queue` only: the crossing point (`Порубне – Сірет`) |
| `first_seen`, `last_seen` | publisher snapshot dates the row was present in (see *Snapshot history*) |
| `region` | source org, **not geography** (see gotchas) |
| `source_kind` | `carrier` \| `municipal_fleet` \| `border_queue` |

⚠ `color`/`fuel` are NULL on ~99.9 % of fleet rows — only a handful of
municipal templates carry them. `body` is filled on ~206 k rows from the
carrier feed's type column. For colour and fuel use `registration_event`
(joined by `vin` or `plate_norm`).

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

### `source_file` — provenance
One row per loaded source file: `id8` (dataset), `rel` (path under the repo),
`kind`, `rows_in`/`rows_kept`, `loaded_at`, and **`published_at`** — the
publisher's own `last_modified` date for that resource on data.gov.ua (falls
back to the download date). Join `source_id` to it to date any row.

### Snapshot history: `first_seen` / `last_seen` / `is_current`

`registration_event` is an **operations log**: each row is an event with its own
`oper_date`, loaded once, never revisited. Everything else is a **snapshot feed**
— the publisher re-issues the whole list (the wanted list daily, the carrier
register as 151 dumps, each council's roster now and then). Loading a snapshot
never deletes anything; instead:

- a row seen for the first time gets `first_seen = last_seen = published_at` of
  that snapshot;
- a row seen again only widens `last_seen` (or `first_seen`, if an older
  snapshot is loaded later);
- `stolen_vehicle.is_current` is recomputed after every load as
  `last_seen = MAX(last_seen)` over the table — i.e. "present in the newest
  wanted list we have".

So `last_seen < MAX(last_seen)` on a stolen row means "dropped off the list after
`last_seen`". For `fleet_vehicle` there is no `is_current` (the carrier register
stopped being updated in 2025-03; "current" is meaningless there) — read
`first_seen`/`last_seen` together with `date_from`/`date_to`.

## Data at a glance

| table | rows | distinct plates | notes |
|---|---|---|---|
| `registration_event` | 24,425,769 | 16,393,583 | operations 2013-01-01 … 2026-07-31; 23.2M have a plate, 11.7M have a VIN (6.4M distinct); 633,764 have `power_kw` |
| `stolen_vehicle` | 76,076 | — | 73,498 `is_current=1` · 2,578 dropped off the list (МВС snapshot 2026-04-30 → Нацполіція 2026-08-25) |
| `fleet_vehicle` | 721,581 | 526,148 | carrier 591,897 (47,321 VINs with >1 licence period) · border_queue 121,570 dated crossings · municipal 8,114 |

Built 2026-08-25 (`db_meta.built_at`). `fleet_vehicle` grew from 627k because a
row is now a *(vehicle, operator, validity)* relationship rather than a
*(vehicle, operator)* pair, and each border crossing is its own dated sighting;
distinct plates are unchanged (+11).

Storage: 1,323,528 pages × 4,096 B (5.4 GB). `registration_event` plus its two indexes and
its `row_hash` unique index is ~92% of the file; `row_hash` overall is ~20-25%.
`freelist_count` is 0, so **`VACUUM` would reclaim nothing** — don't bother.
`PRAGMA integrity_check` (full, not quick) returns `ok` in 392 s.

### `vehicle_timeline` — one query for "everything about this plate / VIN"
A `UNION ALL` view over the three fact tables with a common shape:
`what` (`registration` · `stolen` · `carrier` · `municipal_fleet` · `border_queue`),
`date`, `plate_norm`, `plate`, `vin`, `detail`, `brand`, `model`, `make_year`,
`status`, `date_to`, `first_seen`, `last_seen`, `is_current`, `src_table`, `src_id`.
SQLite pushes the `WHERE` into every branch, so it is three index hits, not a scan:

```sql
SELECT what, date, plate, vin, detail, status, date_to, is_current
FROM vehicle_timeline WHERE plate_norm = :P ORDER BY date;      -- or WHERE vin = :VIN
```
`date` is the best each source has: `oper_date`; `seizure_date` (else
`insert_date`); `date_from` (else the first snapshot the row appeared in).

### Canonical spellings: brand, model, colour, kind, body, fuel

Every descriptive value is stored in **one canonical spelling** (`script/canon.py`,
applied at load and to the whole file on 2026-08-25 — `db_meta.canon_applied`):

- **brand** — the registry's own most frequent spelling: foreign makes in Latin
  (`MERCEDES-BENZ`, `VOLKSWAGEN`, `SKODA`), post-Soviet makes in Cyrillic
  (`ВАЗ`, `ЗАЗ`, `ГАЗ`, `БОГДАН`). `Mercedes-Benz`, `MERCEDES BENZ`, `MERSEDES`,
  `DAIMLER-CHRYSLER`, `МЕРСЕДЕС` are all `MERCEDES-BENZ`; `VAZ`, `BAЗ` (Latin B),
  `BA3` (digit 3), `LADA`-badged rows stay `LADA`. The registry's `'BRAND  MODEL'`
  glue (two spaces, 37% of rows) is split: the brand column holds only the make.
- **model** — upper-case, dashes/spaces unified, brand prefix removed
  (`FORD FIESTA` → `FIESTA`), mixed-script look-alikes folded (`СAMRY` → `CAMRY`);
  model codes take the script of their make (`ГАЗ 53А`, `BMW 320XI`).
- **colour** — the registry's own vocabulary: its 11 hues (`БІЛИЙ БЕЖЕВИЙ
  ЖОВТИЙ ЗЕЛЕНИЙ КОРИЧНЕВИЙ ОРАНЖЕВИЙ СІРИЙ СИНІЙ ФІОЛЕТОВИЙ ЧЕРВОНИЙ ЧОРНИЙ`),
  its own placeholder `НЕВИЗНАЧЕНИЙ` ("undetermined" — every other feed's
  `Невизначений` / `НЕОПРЕДЕЛЕН` / `НЕИЗВЕСТНО` / `МЕТАЛЛИК` maps there, so
  "the source said unknown" stays distinct from `NULL` = "the source had no
  colour"), and one documented extension `КОМБІНОВАНИЙ` (two-tone). Shades
  the other feeds name (`СЕРЕБРИСТЫЙ`, `ГОЛУБОЙ`, `ВИШНЕВЫЙ`, Lada paint names)
  fold to the nearest hue and the exact word survives in `alias`; Latin-typed
  Cyrillic (`KPACHЫЙ`, `OXPA ЗОЛОТИСТАЯ`) is folded. `NULL` means only: no
  colour in the source, a numeric paint code (`067` — kept in `alias`), or a
  column title that leaked into the data.
- **kind** — the registry's classes, validated against the registry by VIN for
  every raw value (`Таксі` → `ЛЕГКОВИЙ` 100 %, fleet type `700` → `АВТОБУС`
  95/95). Body styles the carrier feed puts in its type column become
  `kind` + `body` in the registry's own words: `Тягач` → `ВАНТАЖНИЙ` +
  `СІДЛОВИЙ ТЯГАЧ`, `Мікроавтобус` → `АВТОБУС` + `МІКРОАВТОБУС`, cranes /
  sweepers / sewage tankers → `ВАНТАЖНИЙ` + `АВТОКРАН 10-20Т` / `ПІСКОРОЗКИДУВАЧ`
  / `ЦИСТЕРНА АСЕНІЗАЦІЙНА` (that is where the registry files them; its
  `СПЕЦІАЛІЗОВАНІ` class means medical/specialised passenger vehicles).
  Off-road machinery the registry never sees (`ТРАКТОР`, `ЕКСКАВАТОР`,
  `КОМБАЙН`, `ТРОЛЕЙБУС`, `ТРАМВАЙ`) keeps its own kind. ⚠ the carrier feed's
  `Причіп` is a semi-trailer 84 % of the time by the registry's account; it is
  stored as the feed says (`ПРИЧІП`).
- **body** — the EU category suffix the registry glues on (`СЕДАН-B`, `ХЕТЧБЕК-В`
  with Cyrillic В, `МОПЕД-А1`, `ПАСАЖИРСЬКИЙ-CID`, `СЕДАН В`) is dropped;
  `СІДЕЛЬНИЙ`/`СІДЛОВИЙ ТЯГАЧ`, `ФУРГОН-РЕФРИЖЕРАТОР`/`ФУРГОН РЕФРИЖЕРАТОР`,
  truncations (`МЕДДОПОМ`, `НЕБЕЗ. ВАН`) and typos are one value: 463 → 301.
- **fuel** — the registry's classes including its placeholder `НЕ ВИЗНАЧЕНО`;
  municipal `Газолін` and `G` are the CNG buses' `ГАЗ` (verified by VIN), `D`
  is diesel.

  **When is a value `NULL`?** Only when the source had nothing, when the
  "value" is a column title that leaked into the data (`Колір`, `Тип
  пального`, `Статус`), or when the word is not a value of that field at all
  (`Інше` / `Прицеп` as a *make* — the trailer moves into `kind`/`body`; the
  carrier feed's `Інші транспортні засоби` as a *kind*, which by VIN join is a
  mix of semi-trailers, buses and vans). Every explicit "undetermined" word
  maps to the registry's own placeholder, never to `NULL`, and every
  transformed spelling is in `alias`.
- **operation name / service centre / operator / police unit / crossing** —
  light normalisation only: Latin `I` typed inside Cyrillic words
  (`ПЕРЕРЕЄСТРАЦIЯ`), quote and dash variants, whitespace, stray quote runs from
  broken CSV quoting; wording and case are kept. `dim_oper_name` 279 → 271,
  `dim_dep` 721 → 709.

The rules and the curated alias tables live in `docs/aliases/*.json`
(`brand_by_model.json` holds the few spellings that mean two makers — `BA3` is
ВАЗ for `21099` but БАЗ for `А079.14`); `docs/canon_report.md` lists every
cluster of spellings that was merged, so a consumer can check any decision.
`brand` is therefore safe to `=` against — the earlier advice to always `LIKE`
no longer applies — but keep `LIKE` for the long tail of rare makes you have
not seen in `docs/aliases/vocab.json`. The tables were audited a second time
against the raw data (four independent reviews: alias-by-alias with row
context, an unmerged-variant sweep, a VIN-join validation of every kind /
colour / fuel value against the registry, and a review of every other field);
what a reviewer flagged as wrong was reverted or made model-dependent
(`docs/aliases/brand_by_model.json`: `BA3` is ВАЗ for `21099` but БАЗ for
`А079.14`; `ДНЕПР` is a KMZ motorcycle for `МТ11` but the crane plant for
`КС-5473Б`; `LIAZ 110.053` is the Czech truck maker, `ЛИАЗ 5256` the Russian
bus plant).

#### `alias` — search by the OLD spelling still works
Nothing was thrown away: every raw spelling that canonicalisation changed is in
`alias(field, raw, canon, brand, rows, raw_norm)` — `field` ∈ brand · model ·
color · kind · body · fuel · purpose, `raw` exactly as the publisher wrote it,
`raw_norm` upper-cased/whitespace-normalised for lookups, `brand` the canonical
make for model rows (empty otherwise), `rows` how many source rows carried it.
The ETL keeps feeding it on every load. Two ways to resolve a user's spelling:

```sql
-- what does 'Мерседес' / 'MERSEDES' / 'Mercedes Benz' mean?
SELECT canon FROM alias WHERE field = 'brand' AND raw_norm = upper(:q) ORDER BY rows DESC LIMIT 1;
-- every spelling that ever meant MERCEDES-BENZ (for suggestions / "did you mean")
SELECT raw, rows FROM alias WHERE field = 'brand' AND canon = 'MERCEDES-BENZ' ORDER BY rows DESC;
```
or, in Python, `canon.resolve(con, 'brand', 'Мерседес')` — rules first (so
spellings never seen before still resolve), alias table second. The web app
exposes it as `GET /api/canon?field=brand&q=<text>` (optional `&brand=` for
`field=model`). A value with `canon IS NULL` was a publisher placeholder
(`'Невизначений'`, paint code `'067'`, `'ІНШЕ'`).

### `dim_koatuu` — region codes → place names
The official Держстат КОАТУУ classifier (39,420 objects, frozen 2020-12):
`code` (10 digits, PK), `name`, `level` (1 oblast … 4 village), `category`,
`oblast`, `raion`, `full_name` (`'ГАЛИЦЬКИЙ, ЛЬВІВ, ЛЬВІВСЬКА ОБЛАСТЬ/М.ЛЬВІВ'`).
`registration_event.region_koatuu` resolves **exactly for 94.3% of rows**; the
rest are codes of councils the 2020 classifier no longer lists, which resolve
at raion level. Use the three-step fallback:

```sql
SELECT r.oper_date, coalesce(k1.full_name, k2.full_name, k3.name) AS region
FROM registration_event r
LEFT JOIN dim_koatuu k1 ON k1.code = r.region_koatuu
LEFT JOIN dim_koatuu k2 ON k2.code = substr(r.region_koatuu,1,5)||'00000'
LEFT JOIN dim_koatuu k3 ON k3.code = substr(r.region_koatuu,1,2)||'00000000'
WHERE r.plate_norm = :P;
```
Loaded by `python script/koatuu.py` (downloads `results/ref/koatuu.json` from
data.gov.ua dataset `d945de87` when missing); `db_meta.koatuu_classifier` holds
the classifier's publication date.

### `db_meta` — what build is this
`key/val` pairs: `built_at`, `schema_version`, `plate_norm_rule`,
`newest_source_<kind>` (the newest publisher date loaded per feed). Read it
first when you receive a copy of the file.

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

-- 2) Is it wanted/stolen — now, or ever?  (by plate, and by any VIN the plate has)
SELECT is_current, seizure_date, insert_date, first_seen, last_seen,
       brand, model, color, organ_unit, vin
FROM stolen_vehicle WHERE plate_norm = :P
ORDER BY is_current DESC, last_seen DESC;
-- is_current=1 -> wanted in the latest list. is_current=0 -> WAS wanted
-- (first_seen..last_seen), dropped off since: recovered car, or re-used plates.
-- stronger: also match VINs found in step 1
SELECT * FROM stolen_vehicle WHERE vin IN (:vin1, :vin2, ...);

-- 3) Operator history / route / carrier / border sightings, in time order
SELECT source_kind, operator, okpocode, route, place, status,
       date_from, date_to, first_seen, last_seen, brand, model, seats, vin
FROM fleet_vehicle WHERE plate_norm = :P
ORDER BY coalesce(date_from, first_seen);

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
- **`brand` and `model` are canonical text** (see *Canonical spellings*): one
  spelling per make across all three tables, brand never carries the model.
  `WHERE brand = 'MERCEDES-BENZ'` is exact. Rare makes outside
  `docs/aliases/vocab.json` are stored as the publisher spelled them (upper-cased).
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
- **The 2026 exports (`reestrtz02.07.2026.csv`, `reestrtz_07.2026.csv`) have no
  plate column** — 1.2M rows, the newest data: their export folds the operation
  into one SQL-expression column and omits `N_REG_NEW`, `OPER_CODE` and
  `REG_ADDR_KOATUU`. The other `reestrtz*` years (2022–2025) DO have plates.
  Those rows are VIN-searchable only; 589,854 of them link to an earlier plate
  through the VIN, which is why a plate lookup must widen to the VINs it finds.
- **Measurements are NULL when not reported, never 0.** `capacity_cc`,
  `own_weight`, `total_weight`, `seats` reject 0/negative/absurd values at load —
  the fleet feed publishes `own_weight: 0` for ~326k rows meaning "not reported",
  and a seats field occasionally holds a date (`12032013`). Do not read 0 as a
  measurement; it will not appear.
- **No owner identities** — registry has only `person_type` (P/J) + `region_koatuu`
  (KOATUU code; join `dim_koatuu` for the name). This is by design (privacy).
- **Rows are deduped** (`row_hash`), so counts reflect distinct records, not raw
  source lines (source publishes heavy duplicate snapshots).
- Open read-only and set a `busy_timeout`; the ETL may hold a write connection.
```python
con = sqlite3.connect("file:results/vehicles.db?mode=ro", uri=True, timeout=5)
```
