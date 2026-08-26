#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Plate-lookup web UI + data catalog over vehicles.db — the demo for the security
use case: type a plate (as OCR'd, Cyrillic or Latin) or a VIN and see the car's
identity, its registration history (incl. plate-switching), whether it's
wanted/stolen, and any municipal/carrier operator info. Plus an Overview tab
(what is actually in the database) and a Catalog tab (every category value and
every source file that fed it).

Stdlib only (http.server + sqlite3). The DB is opened READ-ONLY so it can be
queried while the ETL is still writing (WAL). Run:  python webapp.py  then open
http://localhost:8000

COST RULE baked into this file: registration_event is ~24M rows and NOTHING here
may scan it. Every registry number on the Overview/Catalog tabs comes from
sqlite_stat1, from a dim_* table, or from source_file — all O(rows in a tiny
table). Only fleet_vehicle (642k) and stolen_vehicle (76k) are aggregated, once,
into a module-level cache. Lookups are always index hits on plate_norm/vin.
"""
import os, sys, re, json, sqlite3, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from normalize import norm_plate, plausible_plate
import canon as canon_mod

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "results", "vehicles.db")
DIMS = ["oper_name", "dep", "fuel", "purpose", "body", "kind", "color"]


def con():
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)
    c.row_factory = sqlite3.Row
    return c


def rows(c, sql, args=()):
    return [dict(r) for r in c.execute(sql, args).fetchall()]


# ---------------------------------------------------------------- lookup -----

SV = ("SELECT plate,vin,brand,model,color,kind,seizure_date,organ_unit,source_kind,"
      "insert_date,first_seen,last_seen,is_current FROM stolen_vehicle WHERE ")
EV = ("SELECT r.oper_date, n.val AS oper_name, r.oper_code, r.plate, r.vin, r.brand, "
      "r.model, r.make_year, c.val AS color, k.val AS kind, b.val AS body, "
      "f.val AS fuel, p.val AS purpose, d.val AS dep, r.capacity_cc, "
      "r.own_weight, r.total_weight, r.region_koatuu, r.person_type, "
      # КОАТУУ -> place name: exact code, else its raion (substr 1-5), else oblast
      "coalesce(k1.full_name, k2.full_name, k3.name) AS region_name "
      "FROM registration_event r "
      "LEFT JOIN dim_koatuu k1 ON k1.code = r.region_koatuu "
      "LEFT JOIN dim_koatuu k2 ON k2.code = substr(r.region_koatuu,1,5)||'00000' "
      "LEFT JOIN dim_koatuu k3 ON k3.code = substr(r.region_koatuu,1,2)||'00000000' "
      "LEFT JOIN dim_oper_name n ON n.id = r.oper_name_id "
      "LEFT JOIN dim_color c ON c.id = r.color_id "
      "LEFT JOIN dim_kind  k ON k.id = r.kind_id "
      "LEFT JOIN dim_body  b ON b.id = r.body_id "
      "LEFT JOIN dim_fuel  f ON f.id = r.fuel_id "
      "LEFT JOIN dim_purpose p ON p.id = r.purpose_id "
      "LEFT JOIN dim_dep   d ON d.id = r.dep_id WHERE ")
FV = ("SELECT plate,vin,brand,model,make_year,kind,body,seats,operator,route,region,"
      "source_kind,status,date_from,date_to,place,first_seen,last_seen "
      "FROM fleet_vehicle WHERE ")


def _looks_like_vin(s):
    """A VIN/body number is long; a road plate is 4-10 chars after normalising."""
    return len(re.sub(r"[^A-Z0-9]", "", (s or "").upper())) >= 11


def lookup(q, mode="auto"):
    """Resolve a plate OR a VIN. Both paths are index hits; neither ever scans.

    'auto' tries the plate index first (the common case and the cheaper key),
    then falls back to the VIN index, so a user pasting either into one box
    gets the right answer without choosing a mode.
    """
    q = (q or "").strip()
    if not q:
        return {"query": q, "error": "empty query"}
    pn, vin = norm_plate(q), re.sub(r"[^A-Z0-9А-ЯІЇЄҐ]", "", q.upper()) or None
    # VINs are stored as published; ~8k registry rows carry Cyrillic look-alikes
    # ('ВАЗ21010066329'), so query both readings of the string
    vins_q = tuple({vin, norm_plate(vin) or vin, "".join(canon_mod.LAT2CYR.get(c, c) for c in vin)}) if vin else ()
    want_vin = mode == "vin" or (mode == "auto" and _looks_like_vin(q))
    t0 = time.time()
    c = con()
    try:
        events = fleet = stolen = []
        matched = None
        if not want_vin and plausible_plate(pn):
            events = rows(c, EV + "r.plate_norm=? ORDER BY r.oper_date DESC, r.id DESC LIMIT 300", (pn,))
            fleet = rows(c, FV + "plate_norm=? LIMIT 100", (pn,))
            stolen = rows(c, SV + "plate_norm=? LIMIT 100", (pn,))
            matched = "plate" if (events or fleet or stolen) else None
        if matched is None and vin:                       # VIN path / fallback
            ph = ",".join("?" * len(vins_q))
            e2 = rows(c, EV + f"r.vin IN ({ph}) ORDER BY r.oper_date DESC, r.id DESC LIMIT 300", vins_q)
            f2 = rows(c, FV + f"vin IN ({ph}) LIMIT 100", vins_q)
            s2 = rows(c, SV + f"vin IN ({ph}) LIMIT 100", vins_q)
            if e2 or f2 or s2:
                events, fleet, stolen, matched = e2, f2, s2, "vin"
        # widen the stolen check to every VIN this plate has ever carried
        vins = sorted({e["vin"] for e in events if e["vin"]})
        seen = {(s["plate"], s["seizure_date"]) for s in stolen}
        if vins and matched == "plate":
            ph = ",".join("?" * len(vins))
            for s in rows(c, SV + f"vin IN ({ph}) LIMIT 200", vins):
                if (s["plate"], s["seizure_date"]) not in seen:
                    stolen.append(s); seen.add((s["plate"], s["seizure_date"]))
    finally:
        c.close()
    ident = None
    for src in (events, fleet, stolen):
        if src:
            r = src[0]
            ident = {k: r.get(k) for k in ("brand", "model", "make_year", "color",
                                           "kind", "body", "fuel", "vin")}
            break
    return {"query": q, "plate_norm": pn, "matched_by": matched,
            "ms": round((time.time() - t0) * 1000, 1),
            "identity": ident, "stolen": stolen, "events": events,
            "n_events": len(events), "vins": vins, "fleet": fleet}


# ------------------------------------------------------- overview/catalog ---

_CACHE = {}


def overview():
    """Everything on this page is cheap BY CONSTRUCTION — see the module docstring.
    Registry row counts come from sqlite_stat1 (written by ANALYZE at build time),
    never from COUNT(*), which SQLite answers with a full table scan."""
    if "overview" in _CACHE:
        return _CACHE["overview"]
    c = con()
    try:
        stat = {}
        for r in c.execute("SELECT tbl, stat FROM sqlite_stat1"):
            stat[r["tbl"]] = max(stat.get(r["tbl"], 0), int(r["stat"].split()[0]))
        src = rows(c, "SELECT kind, COUNT(*) files, SUM(rows_in) rows_in, "
                      "SUM(rows_kept) rows_kept FROM source_file GROUP BY kind ORDER BY 3 DESC")
        out = {
            "tables": [
                {"name": "registration_event", "rows": stat.get("registration_event", 0),
                 "what": "МВС registry — one row per registration operation, 2013→2026"},
                {"name": "fleet_vehicle", "rows": stat.get("fleet_vehicle", 0),
                 "what": "licensed carriers + municipal fleets + border sightings"},
                {"name": "stolen_vehicle", "rows": stat.get("stolen_vehicle", 0),
                 "what": "wanted / stolen (Нацполіція + МВС)"},
            ],
            "sources": src,
            "fleet_kind": rows(c, "SELECT source_kind lbl, COUNT(*) n FROM fleet_vehicle "
                                  "GROUP BY 1 ORDER BY n DESC"),
            "fleet_brand": rows(c, "SELECT brand lbl, COUNT(*) n FROM fleet_vehicle "
                                   "WHERE brand IS NOT NULL GROUP BY 1 ORDER BY n DESC LIMIT 12"),
            "fleet_operator": rows(c, "SELECT operator lbl, COUNT(*) n FROM fleet_vehicle "
                                      "WHERE operator IS NOT NULL GROUP BY 1 ORDER BY n DESC LIMIT 12"),
            "fleet_region": rows(c, "SELECT region lbl, COUNT(*) n FROM fleet_vehicle "
                                    "WHERE source_kind='municipal_fleet' AND region IS NOT NULL "
                                    "GROUP BY 1 ORDER BY n DESC LIMIT 10"),
            # newest 14 years, then flipped back to chronological order: this is a
            # time series, so it has to read oldest -> newest, not by rank.
            "stolen_year": rows(c, "SELECT * FROM (SELECT substr(seizure_date,1,4) lbl, "
                                   "COUNT(*) n FROM stolen_vehicle WHERE lbl IS NOT NULL "
                                   "AND lbl!='' GROUP BY 1 ORDER BY 1 DESC LIMIT 14) "
                                   "ORDER BY lbl ASC"),
            "stolen_brand": rows(c, "SELECT brand lbl, COUNT(*) n FROM stolen_vehicle "
                                    "WHERE brand IS NOT NULL GROUP BY 1 ORDER BY n DESC LIMIT 12"),
            "stolen_kind": rows(c, "SELECT kind lbl, COUNT(*) n FROM stolen_vehicle "
                                   "WHERE kind IS NOT NULL GROUP BY 1 ORDER BY n DESC LIMIT 10"),
            "coverage": rows(c, "SELECT COUNT(*) n, COUNT(plate_norm) with_plate, "
                                "COUNT(vin) with_vin FROM fleet_vehicle")[0],
            "stolen_cov": rows(c, "SELECT COUNT(*) n, COUNT(plate_norm) with_plate, "
                                  "COUNT(vin) with_vin FROM stolen_vehicle")[0],
        }
    finally:
        c.close()
    _CACHE["overview"] = out
    return out


def catalog():
    """The registry's own category vocabulary. dim_* tables are the complete,
    registry-wide list of every colour/kind/body/fuel/purpose value ever
    published — and they are tiny, so this is exact and instant, where the same
    breakdown over registration_event would be a 24M-row scan."""
    if "catalog" in _CACHE:
        return _CACHE["catalog"]
    c = con()
    try:
        out = {"dims": [], "files": rows(
            c, "SELECT id8, kind, rel, rows_in, rows_kept FROM source_file "
               "ORDER BY rows_kept DESC LIMIT 400")}
        for d in DIMS:
            vals = rows(c, f"SELECT id, val FROM dim_{d} ORDER BY id")
            out["dims"].append({"name": d, "n": len(vals),
                                "vals": [v["val"] for v in vals][:400]})
    finally:
        c.close()
    _CACHE["catalog"] = out
    return out


def examples():
    """Demo links that are verified live, so the tour never shows a dead query.
    Candidates come from the small tables; each is confirmed with an index hit."""
    if "examples" in _CACHE:
        return _CACHE["examples"]
    c = con()
    out = []

    def add(q, title, note):
        if len(out) < 12 and q and not any(o["q"] == q for o in out):
            out.append({"q": q, "title": title, "note": note})
    try:
        # a plate genuinely re-used across different cars. Both numbers are index
        # hits on the handful of rows for one plate, so verifying the claim is
        # free — never label a demo "re-used" without checking the VIN count.
        for p in ("AA2000MM", "AA0420AA", "AA0001AA"):
            r = c.execute("SELECT COUNT(*) n, COUNT(DISTINCT vin) v FROM "
                          "registration_event WHERE plate_norm=?", (p,)).fetchone()
            if r["n"] and r["v"] > 1:
                add(p, "One plate, several different cars",
                    f"{r['n']} operations across {r['v']} distinct VINs — a re-issued plate")
        # a stolen vehicle that ALSO has registry history (the strongest demo)
        for r in c.execute("SELECT plate_norm, brand, model FROM stolen_vehicle "
                           "WHERE plate_norm IS NOT NULL LIMIT 40"):
            if c.execute("SELECT 1 FROM registration_event WHERE plate_norm=? LIMIT 1",
                         (r["plate_norm"],)).fetchone():
                add(r["plate_norm"], "Wanted / stolen + full history",
                    f"{r['brand'] or ''} {r['model'] or ''}".strip() or "flagged by police")
                break
        # a commercial carrier vehicle
        for r in c.execute("SELECT plate_norm, operator FROM fleet_vehicle "
                           "WHERE source_kind='carrier' AND plate_norm IS NOT NULL "
                           "AND operator IS NOT NULL LIMIT 5"):
            add(r["plate_norm"], "Licensed carrier vehicle", (r["operator"] or "")[:60])
            break
        # a municipal bus with a route
        for r in c.execute("SELECT plate_norm, operator, route FROM fleet_vehicle "
                           "WHERE source_kind='municipal_fleet' AND route IS NOT NULL "
                           "AND plate_norm IS NOT NULL LIMIT 5"):
            add(r["plate_norm"], "Municipal bus on a route",
                f"route {r['route']} · {(r['operator'] or '')[:40]}")
            break
        # a plate_norm that legitimately CONTAINS Cyrillic (the round-trip case)
        for t in ("stolen_vehicle", "fleet_vehicle"):
            r = c.execute(f"SELECT plate_norm, plate, brand FROM {t} WHERE plate_norm "
                          "GLOB '*[Ѐ-ӿ]*' LIMIT 1").fetchone()
            if r:
                add(r["plate_norm"], "Cyrillic in the key (old-format plate)",
                    f"raw '{r['plate']}' — non-homoglyph letters are kept, not stripped")
                break
        # a VIN, to show the other search mode
        # A real VIN opens with a letter (the WMI manufacturer code). The registry
        # also carries placeholder "VINs" that are 15 zeros with a couple of
        # characters on the end ('000000000000000BN') — those pass a naive
        # "contains a letter" test and make a terrible demo, so anchor on the WMI
        # and require the row to name a brand.
        r = c.execute("SELECT vin, brand FROM registration_event WHERE vin IS NOT NULL "
                      "AND length(vin)=17 AND vin GLOB '[A-Z][A-Z0-9][A-Z0-9]*' "
                      "AND vin GLOB '*[0-9]*' AND brand IS NOT NULL LIMIT 1").fetchone()
        if r:
            add(r["vin"], "Search by VIN instead of plate",
                f"{r['brand']} — works even for the ~900k newest rows with no plate column")
    finally:
        c.close()
    _CACHE["examples"] = out
    return out


# ------------------------------------------------------------------ page ----

PAGE = r"""<!doctype html><html lang=uk><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Пошук ТЗ / Vehicle lookup</title><style>
:root{--bg:#0f1419;--card:#1a2230;--mut:#8b98a9;--fg:#e8edf3;--acc:#4c9aff;
 --line:#2a3546;--grid:#2c3244;--s1:#3987e5;--s2:#008300;--s3:#d55181;--s4:#c98500;
 --crit:#d03b3b;--warn:#fab219}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
 font:15px/1.5 system-ui,Segoe UI,Roboto,sans-serif}
.wrap{max-width:1040px;margin:0 auto;padding:24px}
h1{font-size:21px;margin:0 0 4px}.sub{color:var(--mut);margin:0 0 18px;font-size:13px}
form{display:flex;gap:8px;margin-bottom:8px}
input{flex:1;padding:13px 15px;font-size:17px;border:1px solid var(--line);border-radius:10px;
 background:var(--card);color:var(--fg);letter-spacing:1px}
button{padding:0 22px;font-size:16px;border:0;border-radius:10px;background:var(--acc);
 color:#fff;cursor:pointer}
.tabs{display:flex;gap:4px;margin:0 0 18px;border-bottom:1px solid var(--line)}
.tabs a{padding:9px 15px;color:var(--mut);cursor:pointer;font-size:14px;
 border-bottom:2px solid transparent;text-decoration:none}
.tabs a.on{color:var(--fg);border-bottom-color:var(--acc)}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;
 padding:16px 18px;margin:12px 0}
.card h2{font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:var(--mut);
 margin:0 0 12px;font-weight:600}
.alert{background:#3a1418;border-color:#7f1d1d}.alert h2{color:#ff6b6b}
.big{font-size:24px;font-weight:600}.mut{color:var(--mut)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}
.kv .k{color:var(--mut);font-size:12px}.kv .v{font-size:15px}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--mut);font-weight:500;font-size:11px;text-transform:uppercase}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
.tag{display:inline-block;font-size:11px;padding:2px 8px;border-radius:20px;
 background:#22406b;color:#cfe0ff}
.empty{color:var(--mut);padding:20px 0}.scroll{overflow-x:auto}
code{color:#9fb;font-size:13px}
/* stat tiles: the headline numbers are figures, not charts */
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 18px}
.tile .v{font-size:30px;font-weight:600;line-height:1.15}
.tile .l{color:var(--mut);font-size:12px;text-transform:uppercase;letter-spacing:.07em;
 margin-bottom:6px}
.tile .d{color:var(--mut);font-size:12px;margin-top:6px}
/* horizontal bar chart: one series, direct-labelled, no legend needed */
.bars{display:flex;flex-direction:column;gap:7px}
.bar{display:grid;grid-template-columns:minmax(90px,34%) 1fr auto;gap:10px;align-items:center}
.bar .lb{font-size:12px;color:var(--mut);overflow:hidden;text-overflow:ellipsis;
 white-space:nowrap}
.bar .tr{background:#141c28;border-radius:4px;overflow:hidden;height:16px}
.bar .fl{height:100%;border-radius:4px;background:var(--s1);min-width:2px}
.bar .vl{font-size:12px;font-variant-numeric:tabular-nums;color:var(--fg);min-width:62px;
 text-align:right}
.ex{display:block;padding:10px 12px;margin:6px 0;background:#141c28;border:1px solid var(--line);
 border-radius:9px;cursor:pointer;text-decoration:none;color:inherit}
.ex:hover{border-color:var(--acc)}.ex b{color:var(--acc)}.ex .n{color:var(--mut);font-size:12px}
.chips{display:flex;flex-wrap:wrap;gap:6px}
.chip{font-size:12px;padding:3px 9px;border-radius:6px;background:#141c28;
 border:1px solid var(--line);color:var(--mut)}
.two{display:grid;grid-template-columns:1fr 1fr;gap:12px;align-items:start}
@media(max-width:720px){.two{grid-template-columns:1fr}}
</style></head><body><div class=wrap>
<h1>Пошук транспортного засобу</h1>
<p class=sub>Номерний знак (кирилицею або латиницею) або VIN — реєстрація, історія, розшук.</p>
<form onsubmit="go(event)"><input id=p autofocus placeholder="напр. АА0420АА або WBAKV210300R24692"><button>Пошук</button></form>
<div class=tabs>
 <a id=t-search class=on onclick="tab('search')">Пошук</a>
 <a id=t-over onclick="tab('over')">Огляд даних</a>
 <a id=t-cat onclick="tab('cat')">Каталог</a>
</div>
<div id=out></div></div><script>
const E=s=>String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const NF=n=>Number(n||0).toLocaleString('uk-UA');
let TAB='search', CACHE={};

function tab(t){TAB=t;for(const [k,v] of Object.entries({search:'t-search',over:'t-over',cat:'t-cat'}))
  document.getElementById(v).className = (k===t?'on':'');
 if(t==='search'){const v=document.getElementById('p').value.trim(); v?load(v):home()}
 if(t==='over')  panel('/api/overview', renderOver);
 if(t==='cat')   panel('/api/catalog',  renderCat)}

async function panel(url,fn){const o=document.getElementById('out');
 if(CACHE[url]){o.innerHTML=fn(CACHE[url]);return}
 o.innerHTML='<div class=card><p class=empty>Рахуємо…</p></div>';
 const d=await(await fetch(url)).json();CACHE[url]=d;o.innerHTML=fn(d)}

function go(e){e&&e.preventDefault();const v=document.getElementById('p').value.trim();
 if(v){history.replaceState(0,'','?q='+encodeURIComponent(v));TAB='search';tab('search')}}
function pick(v){document.getElementById('p').value=v;go()}

async function load(v){const o=document.getElementById('out');o.innerHTML='<div class=card><p class=empty>…</p></div>';
 const d=await(await fetch('/api/lookup?q='+encodeURIComponent(v))).json();o.innerHTML=render(d)}

async function home(){const o=document.getElementById('out');
 const d=CACHE['/api/examples']||await(await fetch('/api/examples')).json();
 CACHE['/api/examples']=d;
 let h='<div class=card><h2>Спробуйте — приклади з реальних даних</h2>';
 for(const x of d)h+=`<a class=ex onclick="pick('${E(x.q)}')"><b>${E(x.q)}</b> — ${E(x.title)}
   <div class=n>${E(x.note)}</div></a>`;
 o.innerHTML=h+'</div>'}

/* one series per chart -> no legend; every bar carries a direct value label */
function bars(title,data,note){
 if(!data||!data.length)return '';
 const max=Math.max(...data.map(d=>d.n))||1;
 let h=`<div class=card><h2>${E(title)}</h2>`;
 if(note)h+=`<p class=mut style="margin:-6px 0 12px;font-size:12px">${E(note)}</p>`;
 h+='<div class=bars>';
 for(const d of data)h+=`<div class=bar><div class=lb title="${E(d.lbl)}">${E(d.lbl||'—')}</div>
   <div class=tr><div class=fl style="width:${Math.max(1,100*d.n/max).toFixed(1)}%"></div></div>
   <div class=vl>${NF(d.n)}</div></div>`;
 return h+'</div></div>'}

function renderOver(d){
 let h='<div class=tiles>';
 for(const t of d.tables)h+=`<div class=tile><div class=l>${E(t.name)}</div>
   <div class=v>${NF(t.rows)}</div><div class=d>${E(t.what)}</div></div>`;
 h+='</div>';
 const c=d.coverage,s=d.stolen_cov;
 h+=`<div class=card><h2>Придатність до пошуку</h2><div class=grid>
  <div class=kv><div class=k>fleet: з номером</div><div class=v>${NF(c.with_plate)} / ${NF(c.n)}</div></div>
  <div class=kv><div class=k>fleet: з VIN</div><div class=v>${NF(c.with_vin)} / ${NF(c.n)}</div></div>
  <div class=kv><div class=k>розшук: з номером</div><div class=v>${NF(s.with_plate)} / ${NF(s.n)}</div></div>
  <div class=kv><div class=k>розшук: з VIN</div><div class=v>${NF(s.with_vin)} / ${NF(s.n)}</div></div>
  </div></div>`;
 h+='<div class=two>'+bars('Парк за типом джерела',d.fleet_kind)+
    bars('Розшук за роком вилучення',d.stolen_year)+'</div>';
 h+='<div class=two>'+bars('Марки — парк перевізників',d.fleet_brand)+
    bars('Марки — у розшуку',d.stolen_brand)+'</div>';
 h+='<div class=two>'+
    bars('Найбільші перевізники',d.fleet_operator,'ТОВ ТЕСТ — тестові записи у джерелі')+
    bars('Громади з муніципальним парком',d.fleet_region)+'</div>';
 h+=bars('Види ТЗ у розшуку',d.stolen_kind);
 h+='<div class=card><h2>Джерела</h2><div class=scroll><table><tr><th>Набір</th>'+
   '<th class=n>Файлів</th><th class=n>Рядків прочитано</th><th class=n>Залишено</th></tr>';
 for(const s2 of d.sources)h+=`<tr><td>${E(s2.kind)}</td><td class=n>${NF(s2.files)}</td>
   <td class=n>${NF(s2.rows_in)}</td><td class=n>${NF(s2.rows_kept)}</td></tr>`;
 return h+'</table></div><p class=mut style="font-size:12px;margin:10px 0 0">Прочитано ≫ залишено: '+
  'джерела публікують дублікати щорічних зрізів, які згортає row_hash.</p></div>'}

function renderCat(d){
 let h='<div class=card><h2>Довідники категорій (dim_*)</h2>'+
  '<p class=mut style="margin:-6px 0 12px;font-size:12px">Повний перелік значень по всьому реєстру — '+
  'ці таблиці малі, тож перелік точний і миттєвий.</p>';
 for(const dm of d.dims){h+=`<div style="margin-bottom:14px"><b>dim_${E(dm.name)}</b>
   <span class=mut>— ${NF(dm.n)} значень</span><div class=chips style="margin-top:6px">`;
  for(const v of dm.vals.slice(0,60))h+=`<span class=chip>${E(v)}</span>`;
  if(dm.n>60)h+=`<span class=chip>… ще ${NF(dm.n-60)}</span>`;
  h+='</div></div>'}
 h+='</div><div class=card><h2>Файли-джерела</h2><div class=scroll><table>'+
  '<tr><th>id8</th><th>Набір</th><th>Файл</th><th class=n>Прочитано</th><th class=n>Залишено</th></tr>';
 for(const f of d.files.slice(0,200))h+=`<tr><td><code>${E(f.id8)}</code></td><td>${E(f.kind)}</td>
   <td title="${E(f.rel)}">${E((f.rel||'').split('/').pop())}</td>
   <td class=n>${NF(f.rows_in)}</td><td class=n>${NF(f.rows_kept)}</td></tr>`;
 return h+'</table></div></div>'}

function kv(k,val){return val?`<div class=kv><div class=k>${E(k)}</div><div class=v>${E(val)}</div></div>`:''}

function render(d){
 if(d.error)return `<div class=card><p class=empty>${E(d.error)}</p></div>`;
 if(!d.matched_by)return `<div class=card><p class=empty>Нічого не знайдено за
   <code>${E(d.plate_norm||d.query)}</code>.</p><p class=mut style="font-size:13px">Реєстр — це журнал
   операцій з 2013 року, а не перепис: авто, зареєстроване раніше і без пізніших операцій,
   у ньому не з'явиться.</p></div>`;
 let h=`<p class=mut>Знайдено за ${d.matched_by==='vin'?'VIN':'номером'}:
   <code>${E(d.matched_by==='vin'?d.query:d.plate_norm)}</code> · ${d.ms} мс</p>`;
 if(d.stolen&&d.stolen.length){const cur=d.stolen.filter(s=>s.is_current),past=d.stolen.filter(s=>!s.is_current);
   const card=(list,cls,title)=>{if(!list.length)return '';let x=`<div class="card ${cls}"><h2>${title} (${list.length})</h2>`;
     for(const s of list)x+=`<div style=margin-bottom:8px>${E(s.brand||'')} ${E(s.model||'')} ${E(s.color||'')}
       — <b>вилучено ${E(s.seizure_date||'?')}</b>${s.insert_date?' · внесено '+E(s.insert_date):''}<br><span class=mut>${E(s.organ_unit||'')} · VIN ${E(s.vin||'—')}
       · у переліку ${E(s.first_seen||'?')} → ${E(s.last_seen||'?')}</span></div>`;return x+'</div>'};
   h+=card(cur,'alert','⚠ У РОЗШУКУ / WANTED');
   h+=card(past,'','ℹ БУВ У РОЗШУКУ — зник з останнього переліку (повернуто власнику або номери на іншому авто)')}
 const id=d.identity;
 if(id){h+=`<div class=card><h2>Транспортний засіб</h2>
   <div class=big>${E(id.brand||'')} ${E(id.model||'')}</div>
   <div class=grid style=margin-top:12px>
   ${kv('Рік',id.make_year)}${kv('Колір',id.color)}${kv('Тип',id.kind)}
   ${kv('Кузов',id.body)}${kv('Пальне',id.fuel)}${kv('VIN',id.vin)}</div></div>`}
 if(d.fleet&&d.fleet.length){h+=`<div class=card><h2>Перевізник / муніципальний ТЗ</h2>`;
   for(const f of d.fleet){const t=f.source_kind==='carrier'?'ліцензований перевізник':
     f.source_kind==='border_queue'?'перетин кордону':'міський маршрут';
     const per=(f.date_from||f.date_to)?` · ${E(f.date_from||'…')} → ${E(f.date_to||'…')}`:'';
     h+=`<div style=margin-bottom:10px><span class=tag>${E(t)}</span> ${E(f.operator||'')}
     ${f.route?'· маршрут '+E(f.route):''} ${f.place?'· '+E(f.place):''} ${f.region?'· '+E(f.region):''}
     ${f.status?'· '+E(f.status):''}${per}
     <br><span class=mut>${E(f.brand||'')} ${E(f.model||'')} ${f.kind?'· '+E(f.kind):''}${f.body?' / '+E(f.body):''} ${f.seats?'· '+E(f.seats)+' місць':''}
     ${f.vin?'· VIN '+E(f.vin):''} · у джерелі ${E(f.first_seen||'?')} → ${E(f.last_seen||'?')}</span></div>`}
   h+='</div>'}
 h+=`<div class=card><h2>Історія реєстрації (${d.n_events})</h2>`;
 if(d.n_events){if(d.vins.length>1)h+=`<p class=mut>⚑ Цей номер був на ${d.vins.length} різних ТЗ (VIN).</p>`;
   h+=`<div class=scroll><table><tr><th>Дата</th><th>Операція</th><th>ТЗ</th><th>Рік</th>
     <th>Колір</th><th>VIN</th><th>Регіон</th><th>Сервісний центр</th></tr>`;
   for(const e of d.events)h+=`<tr><td>${E(e.oper_date||'')}</td>
     <td>${E(e.oper_code||'')} ${E(e.oper_name||'')}</td>
     <td>${E(e.brand||'')} ${E(e.model||'')}</td><td>${E(e.make_year||'')}</td>
     <td>${E(e.color||'')}</td><td><code>${E(e.vin||'')}</code></td>
     <td title="${E(e.region_koatuu||'')}">${E(e.region_name||e.region_koatuu||'')}</td><td>${E(e.dep||'')}</td></tr>`;
   h+='</table></div>'}else h+="<p class=empty>Немає записів у реєстрі МВС за цим номером.</p>";
 return h+'</div>'}

const init=new URLSearchParams(location.search).get('q');
if(init){document.getElementById('p').value=init;load(init)}else{home()}
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj):
        self._send(200, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        try:
            if u.path == "/":
                self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif u.path == "/api/lookup":
                q = (qs.get("q") or qs.get("plate") or qs.get("vin") or [""])[0]
                mode = "vin" if "vin" in qs else (qs.get("mode") or ["auto"])[0]
                self._json(lookup(q, mode))
            elif u.path == "/api/overview":
                self._json(overview())
            elif u.path == "/api/catalog":
                self._json(catalog())
            elif u.path == "/api/examples":
                self._json(examples())
            elif u.path == "/api/canon":
                # what canonical value a user-typed spelling means, plus every raw
                # spelling that maps there: /api/canon?field=brand&q=Мерседес
                field = (qs.get("field") or ["brand"])[0]
                q = (qs.get("q") or [""])[0]
                c = con()
                try:
                    canon_v = canon_mod.resolve(c, field, q, (qs.get("brand") or [None])[0])
                    raws = rows(c, "SELECT raw, brand, rows FROM alias WHERE field=? AND canon IS ? "
                                   "ORDER BY rows DESC LIMIT 50", (field, canon_v))
                finally:
                    c.close()
                self._json({"field": field, "query": q, "canonical": canon_v, "aliases": raws})
            else:
                self._send(404, b"not found", "text/plain")
        except Exception as e:
            self._send(500, json.dumps({"error": str(e)}).encode(), "application/json")


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    if not os.path.exists(DB):
        print(f"DB not found: {DB} — run etl.py first", file=sys.stderr); return
    print(f"vehicle lookup on http://localhost:{port}  (DB: {DB})")
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
