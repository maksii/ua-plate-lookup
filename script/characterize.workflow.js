export const meta = {
  name: 'characterize-plates',
  description: 'One agent per dataset folder: peek every file, write docs/folders/<id8>.json parsing report',
  phases: [
    { title: 'Bootstrap', detail: 'load folder list from docs/agent_input.json' },
    { title: 'Characterize', detail: 'Haiku agent per folder -> report json' },
    { title: 'Redo', detail: 'Sonnet retry for any folder that failed' },
  ],
}

const STATUS = {
  type: 'object',
  additionalProperties: false,
  required: ['id8', 'ok', 'n_data_files', 'n_addressed'],
  properties: {
    id8: { type: 'string' },
    ok: { type: 'boolean', description: 'true only if report written, valid JSON, every data file addressed' },
    in_scope: { type: 'boolean' },
    dataset_kind: { type: 'string' },
    n_data_files: { type: 'integer' },
    n_addressed: { type: 'integer', description: 'files listed in report (mapped or skipped)' },
    n_in_scope_files: { type: 'integer' },
    summary: { type: 'string' },
  },
}

function prompt(f, retry) {
  return `You characterize ONE data folder so a vehicle-lookup database can ingest it.
GOAL DB: read a license plate from video -> return that car's registration, type, colour, history. We keep ANY field describing a SPECIFIC car or an operation on a car (plate, VIN, brand, model, year, colour, kind/body, fuel, engine cc, weights, registration operation+date, region KOATUU, owner TYPE P/J (not name), municipal operator+route, stolen/wanted status). We DROP anything not about a specific car (owner names/addresses, procurement sums, tariffs, aggregate statistics, org registries, tech-inspection-centre lists).

Folder:  ${f.rel_path}
id8:     ${f.id8}
Title:   ${f.title}

STEPS (working dir is the repo root; use the Bash tool):
1. Read docs/REPORT_SCHEMA.md — it defines the canonical vocabulary and the exact report JSON structure. Follow it precisely.
2. Read the folder's _info.md for context.
3. List data files:  find "${f.rel_path}" -type f | grep -Ei '[.](csv|xlsx|xls|json|xml|ods)$'
   (also treat a mangled '.ßsv' as csv). ZIPs are already extracted — ignore .zip and .pdf/.doc/.docx/.rtf/.gif unless deciding scope.
4. Quick scope gate: if the title/_info clearly show this is NOT about specific cars (e.g. water tariffs, procurement plans, statistics, an org/registry listing, land plots), set the whole dataset in_scope=false with a clear scope_reason, set "files": [], and STOP — do NOT peek or enumerate files. (This is how you handle folders with hundreds of irrelevant files quickly.)
5. For in-scope files run:  python script/peek.py "<file>" --rows 12
   Build field_map (canonical -> exact source column). Note encoding, delimiter/sheet, header_row (>0 if a title/merged row sits above the header), layout flat|section, record_grain, quirks.
6. If several files share one schema (same naming/format), fully map ONE, copy its field_map to the rest, and say so in notes — you need not peek every file.
7. Write the report to  docs/folders/${f.id8}.json  using the Write tool, which creates parent directories for you. Do NOT run "mkdir -p" for it: on Windows an agent that passes an absolute path to a POSIX shell has its backslashes eaten as escapes, and "mkdir -p D:\\Repos\\...\\docs\\folders" silently creates ONE literal directory named "DReposuk_plates_publicdocsfolders" in the repo root. It MUST be valid JSON with EVERY data file present in "files".
8. Self-verify:  python -c "import json;json.load(open('docs/folders/${f.id8}.json',encoding='utf-8'))"

Return the status object. Set ok=true if the file was written and is valid JSON AND either (dataset in_scope=false with a scope_reason) or (every data file appears in "files"). For an out-of-scope dataset set files=[], n_addressed=0.${
    retry ? '\n\nNOTE: a previous attempt failed. Be careful: write STRICT valid JSON, address EVERY data file, verify with the python check before returning.' : ''
  }`
}

let a = args
if (typeof a === 'string') { try { a = JSON.parse(a) } catch (e) { throw new Error('args is a string that is not JSON: ' + e.message) } }
const folders = Array.isArray(a) ? a : (a && a.folders) || []
if (!folders.length) throw new Error('no folders in args (got ' + typeof args + ')')
log(`characterizing ${folders.length} folders`)

phase('Characterize')
const first = await parallel(folders.map((f) => () =>
  agent(prompt(f, false), {
    schema: STATUS, model: 'haiku', effort: 'medium',
    agentType: 'general-purpose', label: `char:${f.id8}`, phase: 'Characterize',
  }).then((s) => ({ f, s })).catch(() => ({ f, s: null }))))

const isBad = (s) => !s || !s.ok || (s.in_scope && s.n_addressed < s.n_data_files)
const failed = first.filter((r) => isBad(r.s))
log(`first pass: ${first.length - failed.length}/${first.length} ok; ${failed.length} to redo on Sonnet`)

phase('Redo')
const redone = await parallel(failed.map((r) => () =>
  agent(prompt(r.f, true), {
    schema: STATUS, model: 'sonnet', effort: 'medium',
    agentType: 'general-purpose', label: `redo:${r.f.id8}`, phase: 'Redo',
  }).then((s) => ({ f: r.f, s })).catch(() => ({ f: r.f, s: null }))))

const byId = {}
for (const r of first) byId[r.f.id8] = r.s
for (const r of redone) byId[r.f.id8] = r.s

const stillBad = Object.entries(byId).filter(([, s]) => isBad(s)).map(([id]) => id)

return {
  folders: folders.length,
  ok: folders.length - stillBad.length,
  still_failing: stillBad,
  in_scope: Object.values(byId).filter((s) => s && s.in_scope).length,
}
