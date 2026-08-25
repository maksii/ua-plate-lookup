#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Download every attached file from data.gov.ua datasets matching a search term.

data.gov.ua runs CKAN, so we use its JSON API instead of scraping HTML:
  package_search returns datasets *with their resources inline* (paginated).
Each resource url ends in /download/<filename>, so no HTML parsing is needed.

Output layout:
  <out>/<category>/<org>/<dataset-title> [id8]/
      <files...>
      <name>_extracted/        (for any .zip)
      _history/<date>_<name>   (superseded versions of files re-published in place)
      _info.md                 (what this folder holds + extraction notes)
      _resources.json          (CKAN resource metadata: id, size, created, last_modified)

Polite by design: single-threaded, a delay between every request, retries with
backoff, honours Retry-After, and resumes (skips files already downloaded).
"""
import argparse, os, re, sys, time, zipfile, json, html
from urllib.parse import urlparse, unquote
import requests

API = "https://data.gov.ua/api/3/action/package_search"
UA = "datagovua-fetch/1.0 (public open-data mirror; polite, rate-limited)"
PAGE = 100  # CKAN max rows per page


def sanitize(name, limit=80):
    """Filesystem-safe name; keeps Cyrillic, drops Windows-illegal chars."""
    name = html.unescape((name or "").strip())
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)   # illegal on Windows
    name = re.sub(r"\s+", " ", name).strip(" .")          # no trailing dot/space
    return (name[:limit].strip(" .") or "untitled")


def filename_for(res):
    """Best filename for a resource: prefer the /download/<name> in the url."""
    base = unquote(os.path.basename(urlparse(res.get("url", "")).path))
    if base and "." in base:
        return sanitize(base, 120)
    # fallback: resource name + extension from format
    ext = (res.get("format") or "").lower().strip().lstrip(".")
    stem = sanitize(res.get("name") or res.get("id") or "file", 100)
    return f"{stem}.{ext}" if ext and not stem.lower().endswith("." + ext) else stem


def unique(fname, taken):
    """Avoid name collisions between resources of ONE dataset in ONE run.
    Deliberately does NOT look at the disk: a file already on disk is the same
    resource from a previous run (download() resume-skips it by size), not a
    collision. Checking os.path.exists here made a rerun re-download the whole
    mirror under '-2' names — that is where the byte-identical 'twins' of the
    registry/carrier files came from."""
    if fname not in taken:
        taken.add(fname); return fname
    stem, ext = os.path.splitext(fname)
    i = 2
    while f"{stem}-{i}{ext}" in taken:
        i += 1
    taken.add(f"{stem}-{i}{ext}"); return f"{stem}-{i}{ext}"


class Client:
    """Thin polite HTTP wrapper: fixed inter-request delay + retry/backoff."""
    def __init__(self, delay, retries=3, timeout=60):
        self.delay, self.retries, self.timeout = delay, retries, timeout
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA
        self._last = 0.0

    def _wait(self):
        gap = self.delay - (time.time() - self._last)
        if gap > 0:
            time.sleep(gap)

    def get(self, url, stream=False):
        for attempt in range(self.retries + 1):
            self._wait()
            try:
                r = self.s.get(url, stream=stream, timeout=self.timeout)
                self._last = time.time()
                if r.status_code in (429, 500, 502, 503, 504):
                    raise requests.HTTPError(f"HTTP {r.status_code}")
                r.raise_for_status()
                return r
            except requests.RequestException as e:
                self._last = time.time()
                if attempt == self.retries:
                    raise
                back = 2 ** attempt * self.delay
                ra = getattr(getattr(e, "response", None), "headers", {}) or {}
                back = max(back, float(ra.get("Retry-After", 0) or 0))
                print(f"    ! {e} — retry in {back:.0f}s", file=sys.stderr)
                time.sleep(back)


def unchanged(res, dest):
    """True when the local copy provably predates the resource's last change:
    same size as CKAN declares AND CKAN's last_modified is older than our file.
    Anything ambiguous (no metadata, size differs) returns False so download()
    does the authoritative Content-Length check."""
    lm = res.get("last_modified")
    if not (lm and res.get("size") and os.path.exists(dest)):
        return False
    try:
        lm_ts = time.mktime(time.strptime(lm[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
    except ValueError:
        return False
    return os.path.getsize(dest) == res["size"] and lm_ts <= os.path.getmtime(dest)


def download(cli, url, dest):
    """Stream to a .part file then rename; resume-skip if size already matches."""
    r = cli.get(url, stream=True)
    total = int(r.headers.get("Content-Length") or 0)
    if os.path.exists(dest) and total and os.path.getsize(dest) == total:
        r.close(); return os.path.getsize(dest), True
    tmp = dest + ".part"
    got = 0
    with open(tmp, "wb") as f:
        for chunk in r.iter_content(65536):
            f.write(chunk); got += len(chunk)
    if os.path.exists(dest):
        # re-published in place: keep the superseded snapshot under _history/
        # (inventory.py ignores that folder; the DB already holds its rows)
        hist = os.path.join(os.path.dirname(dest), "_history")
        os.makedirs(hist, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(dest)))
        os.replace(dest, os.path.join(hist, f"{stamp}_{os.path.basename(dest)}"))
    os.replace(tmp, dest)
    return got, False


def extract_zip(path):
    """Extract a .zip into <name>_extracted/ (flat, sanitized). Returns member list."""
    out = os.path.splitext(path)[0] + "_extracted"
    os.makedirs(out, exist_ok=True)
    members = []
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            safe = "/".join(sanitize(p, 120) for p in info.filename.split("/") if p.strip())
            if not safe:
                continue
            target = os.path.join(out, safe)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with z.open(info) as src, open(target, "wb") as dst:
                dst.write(src.read())
            members.append(safe)
    return os.path.basename(out), members


def write_info(folder, ds, files, extractions):
    lines = [f"# {ds['title']}", "",
             f"- Organization: {ds['org']}",
             f"- Dataset page: https://data.gov.ua/dataset/{ds['name']}",
             f"- Dataset id: {ds['id']}",
             f"- Fetched: {ds['fetched']}",
             f"- Files: {len(files)}", ""]
    lines.append("## Files")
    for f in files:
        note = " (resumed/skipped)" if f["skipped"] else ""
        lines.append(f"- `{f['name']}` — {f['format']}, {f['bytes']} bytes{note}")
    if extractions:
        lines += ["", "## Extractions"]
        for zname, folder_name, members in extractions:
            lines.append(f"- `{zname}` -> `{folder_name}/` ({len(members)} files)")
            for m in members:
                lines.append(f"    - {m}")
    with open(os.path.join(folder, "_info.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def iter_datasets(cli, query, limit):
    # sort=name: CKAN's default relevance order is not stable across pages, so a
    # dataset near the page boundary came back on BOTH pages and was fetched
    # twice. A unique sort key plus an id set makes pagination deterministic.
    start, seen, ids = 0, 0, set()
    while True:
        r = cli.get(f"{API}?q={requests.utils.quote(query)}&rows={PAGE}&start={start}&sort=name+asc")
        res = r.json()["result"]
        for p in res["results"]:
            if p["id"] in ids:
                continue
            ids.add(p["id"])
            yield p
            seen += 1
            if limit and seen >= limit:
                return
        start += PAGE
        if start >= res["count"]:
            return


def main():
    ap = argparse.ArgumentParser(description="Mirror data.gov.ua datasets by search term.")
    ap.add_argument("query", nargs="?", default="транспортні засоби",
                    help='search term (default: "транспортні засоби")')
    ap.add_argument("--category", default="plates", help="subfolder under results (default: plates)")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(__file__), "..", "results"))
    ap.add_argument("--delay", type=float, default=1.5, help="seconds between requests (default 1.5)")
    ap.add_argument("--limit", type=int, default=0, help="max datasets (0 = all)")
    ap.add_argument("--diff", action="store_true",
                    help="dry run: list NEW/CHANGED/EXTRA files vs the local mirror; downloads nothing")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()

    root = os.path.abspath(os.path.join(a.out, sanitize(a.category, 60)))
    os.makedirs(root, exist_ok=True)
    cli = Client(a.delay)
    now = time.strftime("%Y-%m-%d %H:%M:%S")

    print(f'query="{a.query}"  ->  {root}\n')
    n_ds = n_files = n_bytes = n_fail = 0
    for p in iter_datasets(cli, a.query, a.limit):
        org = sanitize(p.get("organization", {}).get("title") or "no-org", 70)
        title = sanitize(p.get("title") or p["name"], 70)
        folder = os.path.join(root, org, f"{title} [{p['id'][:8]}]")
        os.makedirs(folder, exist_ok=True)
        n_ds += 1
        print(f"[{n_ds}] {org} / {title}  ({len(p.get('resources', []))} files)")

        ds = {"title": p.get("title") or p["name"], "org": p.get("organization", {}).get("title") or "",
              "name": p["name"], "id": p["id"], "fetched": now}
        files, extractions, taken, meta = [], [], set(), []
        for res in p.get("resources", []):
            url = res.get("url")
            if not url:
                continue
            fname = unique(filename_for(res), taken)
            dest = os.path.join(folder, fname)
            if a.diff:   # CKAN's declared size vs the local copy; never touches the file host
                local = os.path.getsize(dest) if os.path.exists(dest) else None
                state = ("NEW" if local is None else
                         "CHANGED" if res.get("size") and res["size"] != local else "same")
                if state != "same":
                    n_files += 1
                    print(f"    {state:7} {fname}  remote={res.get('size')} local={local} "
                          f"modified={(res.get('last_modified') or '?')[:10]}")
                continue
            if unchanged(res, dest):
                # CKAN says the resource was last modified before we downloaded it
                # and the size still matches: no request to the file host at all.
                size, skipped = os.path.getsize(dest), True
            else:
                try:
                    size, skipped = download(cli, url, dest)
                except Exception as e:
                    n_fail += 1
                    print(f"    FAIL {fname}: {e}", file=sys.stderr)
                    continue
            n_files += 1; n_bytes += size
            files.append({"name": fname, "format": res.get("format") or "", "bytes": size, "skipped": skipped})
            # CKAN's own dates for this resource. The ETL stores last_modified
            # as source_file.published_at: for snapshot feeds (carrier, stolen,
            # border) it is the only date that says WHEN a row was true.
            meta.append({"file": fname, "id": res.get("id"), "url": url, "size": res.get("size"),
                         "created": res.get("created"), "last_modified": res.get("last_modified")})
            print(f"    {'skip' if skipped else 'get '} {fname}  ({size} B)")
            # Extract only what was actually downloaded. Re-extracting a skipped
            # zip rewrites the mtime of every member, and the ETL's delta key is
            # (bytes, mtime) — so it would re-read the whole 45 GB registry +
            # carrier mirror for nothing. Fall back to extracting when the
            # extracted folder is missing (interrupted earlier run).
            extracted = os.path.splitext(dest)[0] + "_extracted"
            if fname.lower().endswith(".zip") and zipfile.is_zipfile(dest) \
                    and (not skipped or not os.path.isdir(extracted)):
                try:
                    zfolder, members = extract_zip(dest)
                    extractions.append((fname, zfolder, members))
                    print(f"    unzip {fname} -> {zfolder}/ ({len(members)} files)")
                except Exception as e:
                    print(f"    unzip FAIL {fname}: {e}", file=sys.stderr)
        if a.diff:
            ours = taken | {t[:-4] + "_extracted" for t in taken if t.lower().endswith(".zip")}
            for e in sorted(set(os.listdir(folder)) - ours - {"_info.md"}):
                print(f"    EXTRA   {e}  (on disk, not a current remote resource)")
            continue
        write_info(folder, ds, files, extractions)
        with open(os.path.join(folder, "_resources.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False, indent=1)

    if a.diff:
        print(f"\nDiff: {n_ds} datasets, {n_files} NEW/CHANGED files")
        return
    print(f"\nDone: {n_ds} datasets, {n_files} files, {n_bytes/1e6:.1f} MB, {n_fail} failures")


def selftest():
    assert sanitize('a/b:c*?.xlsx') == "a_b_c__.xlsx"
    assert sanitize("  . trailing . ") == "trailing"
    assert filename_for({"url": "https://x/dataset/1/resource/2/download/vehicles.csv"}) == "vehicles.csv"
    assert filename_for({"url": "https://x/resource/2", "name": "Data", "format": "XLSX"}) == "Data.xlsx"
    taken = set()
    assert unique("a.csv", taken) == "a.csv"
    assert unique("a.csv", taken) == "a-2.csv"
    assert unique("a.csv", taken) == "a-3.csv"
    print("selftest OK")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    main()
