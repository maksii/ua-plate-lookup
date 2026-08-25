# Per-folder characterization report — schema

Each dataset folder gets one report at `docs/folders/<id8>.json`. Agents write
it; the checklist (`script/check_reports.py`) validates it; the ETL
(`script/etl.py`) uses it for **scope and routing only** — `in_scope`,
`dataset_kind`, per-file `in_scope`/`sheet`. `field_map` is documentation:
column resolution is deterministic (`extract.py` maps for the government
feeds, `resolve.py` header synonyms + value-detected plate column for municipal
files) and gate B (`validate_mappings.py`) proves it against the real bytes.
See `docs/PIPELINE.md`.

## Target unified vocabulary

Every source column that describes a **specific car or an operation on a car**
maps to one of these canonical attributes. Anything not about a specific car
maps to `null` (dropped).

| canonical      | meaning                                             | typical source names |
|----------------|-----------------------------------------------------|----------------------|
| `plate`        | license plate / state number                        | N_REG_NEW, vehicleNumber, Державний номер, vehiclenumber |
| `vin`          | VIN / body number                                   | VIN, vehicleVin, bodynumber, Номер кузова |
| `chassis_no`   | chassis number                                      | chassisnumber |
| `engine_no`    | engine number                                       | enginenumber |
| `brand`        | make                                                | BRAND, brand, vehicle_brand, Марка |
| `model`        | model                                               | MODEL, model, Модель |
| `make_year`    | year of manufacture                                 | MAKE_YEAR, year, year_of_vehicle, Рік |
| `color`        | colour                                              | COLOR, color, Колір |
| `kind`         | class (легковий/вантажний/автобус/…)                | KIND, cartype, bodyType, Тип |
| `body`         | body style (седан/універсал/…)                      | BODY, Кузов |
| `purpose`      | purpose (загальний/спеціалізований/…)               | PURPOSE |
| `fuel`         | fuel type                                           | FUEL, Пальне |
| `capacity_cc`  | engine displacement, cm³                            | CAPACITY (registry) |
| `seats`        | passenger capacity (municipal)                      | capacity, passenger_capacity, Пасажиромісткість |
| `own_weight`   | kerb weight, kg                                     | OWN_WEIGHT |
| `total_weight` | max weight, kg                                      | TOTAL_WEIGHT |
| `oper_code`    | registration operation code                         | OPER_CODE |
| `oper_name`    | registration operation name                         | OPER_NAME |
| `oper_date`    | date of the operation                               | D_REG |
| `dep`          | service centre (ТСЦ/ДЕП)                            | DEP, DEP_CODE |
| `region_koatuu`| region code (KOATUU)                                | REG_ADDR_KOATUU |
| `person_type`  | owner type P(private)/J(legal) — NOT a name         | PERSON |
| `operator`     | municipal carrier / ФОП running the vehicle         | agencyName, agency_name, Перевізник |
| `route`        | municipal route id/name                             | routeId, route_id, Маршрут |
| `seizure_date` | date reported stolen/wanted                         | illegalseizuredate |
| `organ_unit`   | police unit that filed the wanted record            | organunit |
| `stolen`       | boolean: this record means the vehicle is wanted    | (implied by dataset) |
| `insert_date`  | when the record entered the wanted register         | insertdate |
| `status`       | status of the operator relationship / licence       | status, licstatus, Статус |
| `date_from`    | start of that relationship (licence start, on route from, border entry) | licstartdate, dateFrom, entryDateTime |
| `date_to`      | its end (licence end, on route until, border exit)  | licenddate, dateUntil, exitDateTime |
| `place`        | where (border crossing point)                       | crossingName |

Owner personal **names**, addresses, procurement sums, tariffs, aggregate
statistics, org registries, tech-inspection-centre lists → **out of scope**
(`in_scope=false`, or column `maps_to=null`).

## Report JSON structure

```json
{
  "id8": "d6a2fb77",
  "title": "…",
  "rel_path": "results/plates/…/[d6a2fb77]",
  "in_scope": true,
  "dataset_kind": "municipal_fleet",
  "scope_reason": "one line: what car data this holds, or why not car data",
  "region_hint": "Івано-Франківськ",
  "files": [
    {
      "rel": "vehicles-2.csv",
      "ext": ".csv",
      "in_scope": true,
      "skip_reason": null,
      "format": "delimited-text",
      "encoding": "utf-8",
      "delimiter": ";",
      "sheet": null,
      "header_row": 0,
      "data_starts_row": 1,
      "layout": "flat",
      "record_grain": "one row per vehicle",
      "field_map": {
        "plate": "vehicleNumber",
        "vin": "vehicleVin",
        "brand": "brand",
        "model": "model",
        "make_year": "year",
        "operator": "agencyName",
        "route": "routeId",
        "seats": "capacity"
      },
      "quirks": "plate may contain stray spaces; string 'null' means missing"
    }
  ],
  "notes": "e.g. all 302 json files share this schema; sampled 2"
}
```

Rules:
- `dataset_kind` ∈ `national_registry | stolen | carrier | municipal_fleet | other`.
- Every data file in the folder MUST appear in `files` (either mapped, or
  `in_scope=false` with a `skip_reason`).
- `field_map` keys are canonical names above; values are the **exact** source
  column header (or sheet-cell label) as printed by `peek.py`. Omit canonical
  keys the file doesn't provide. `field_map` may be `{}` when `in_scope=false`.
- For xlsx/xls/ods set `sheet`; for delimited set `delimiter`. `header_row` is
  0-based — set it >0 when a title/merged row sits above the header (section
  layout). `layout="section"` when the sheet has titles/merged blocks/sub-tables.
- If many files share one schema, fully map ONE, set the rest to the same
  `field_map`, and say so in `notes` (you need not peek every one).
