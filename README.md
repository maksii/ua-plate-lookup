# ua-plate-lookup

Ukrainian license plate → what car is it, where has it been registered, is it
stolen, who operates it. Built entirely from **public [data.gov.ua](https://data.gov.ua)
open data**: ~118 datasets are mirrored, parsed and folded into one SQLite
lookup DB (`results/vehicles.db`, ~5.4 GB, 24.4M registration events + wanted
history + 722k operator relationships), with a small stdlib-only web UI on top.
History, not state: a wanted vehicle that was later recovered stays in the DB
with `is_current=0`; one query on the `vehicle_timeline` view returns everything
known about a plate or VIN in date order (see `DATABASE.md`).

The hard part is not the size — it's that plates are written in Cyrillic
letters that look identical to Latin ones. Everything is matched on a
normalized `plate_norm` key, so an OCR reading of `AB1508BH` finds the
registry's `АВ1508ВН`.

## Sources

| what | source |
|------|--------|
| vehicle registrations 2013–2026 (~24M rows) | МВС «Відомості про ТЗ та їх власників» |
| stolen / wanted vehicles | Нацполіція + МВС «у розшуку» |
| licensed commercial carriers | Укртрансбезпека |
| municipal / route fleets | ~90 міські ради open-data portals |

Out of scope and never loaded: owner names and addresses.

## Generate the database

```bash
pip install -r requirements.txt

python script/datagovua_fetch.py --diff   # dry run: what is NEW/CHANGED upstream vs the local mirror
python script/datagovua_fetch.py          # mirror data.gov.ua -> results/plates/ (~29 GB); reruns fetch only the diff
python script/inventory.py plates         # -> docs/inventory.json
python script/fix_reports.py              # apply reviewed manual dataset fixes
python script/check_reports.py            # gate A (structure)   -> must print RED 0
python script/validate_mappings.py        # gate B (real extract) -> must print FAIL 0
python script/etl.py                      # build results/vehicles.db
python script/koatuu.py                   # region codes -> names (dim_koatuu)
python script/canon.py --report --apply   # one spelling per brand/model/colour/kind (docs/aliases/)
```

`etl.py` is idempotent and incremental — re-run it any time to fold in new or
updated source files. Full details, including how column mapping is resolved
deterministically, are in [`docs/PIPELINE.md`](docs/PIPELINE.md).

## Run the demo web page

```bash
python script/webapp.py     # http://localhost:8000
```

Plate/VIN lookup, plus Overview and Catalog tabs showing what is actually in the
database and which source file fed each value.

## Docs

- [`DATABASE.md`](DATABASE.md) — schema and how to query `vehicles.db` correctly
- [`docs/PIPELINE.md`](docs/PIPELINE.md) — the pipeline, mapping rules, limitations

Data is republished government open data; accuracy is whatever the publisher
shipped. Use responsibly and within applicable law.
