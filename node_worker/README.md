# Node algorithm worker

`worker.mjs` is a persistent Node.js JSON Lines worker for the read-only
vendored `nonebot_plugin_rework` source tree. It writes exactly one JSON response to
stdout for each request line. Diagnostics are written to stderr; request
errors do not terminate the worker.

## Requirements and source setup

- Node.js 20.19 or later (or 22.7 or later). These versions support ESM
  syntax detection for the source tree's `.js` modules.
- The repository includes the required read-only algorithm source at
  `vendor/nonebot_plugin_rework`.
- `MALODY_REWORK_ROOT` optionally selects another `nonebot_plugin_rework`
  checkout, not its `tosu_plugin/js` directory.
- The worker imports the source tree without copying or modifying it. In the
  current source layout, the required files are:
  - `tosu_plugin/js/fixedDensity/index.js`
  - `tosu_plugin/js/parser/patternOsuParser.js`
  - `tosu_plugin/js/patterns/findPatterns.js`

The parser currently lives under `parser/` (not `patterns/`). Imports use
`file:` URLs so Windows paths and spaces are handled correctly. The worker
also relies on the relative imports made by those source modules, which remain
resolved from their original files.

PowerShell example for an alternate source tree:

```powershell
$env:MALODY_REWORK_ROOT = '<path to nonebot_plugin_rework>'
node .\node_worker\worker.mjs
```

## Protocol

Send one UTF-8 JSON object per input line:

```json
{"id":"request-1","op":"classify","osuText":"...","options":{}}
{"id":"request-2","op":"difficulty","osuText":"...","options":{"rate":1}}
{"id":"request-3","op":"customModule","options":{"modulePath":"<trusted .mjs path>","moduleFingerprint":"<sha256>","payload":{}}}
```

`id` is echoed unchanged. `options` is optional and defaults to an empty
object. Requests require a non-empty `.osu` text string and a chart parsed as
4K osu!mania.

Successful responses have the shape:

```json
{"id":"request-1","ok":true,"result":[{"family":"Stream","subtype":"Jumpstream","start_ms":1000,"end_ms":2400}]}
{"id":"request-2","ok":true,"result":{"rcValue":8.1,"lnValue":null}}
```

`difficulty` returns `null` for an axis that is undefined for the supplied subchart (for example, no LN content). Both values may be `null` for a subchart the algorithm cannot score; callers must reject it with a reason and must not treat `null` as zero.

`classify` calls `parseOsuManiaFromText` followed by the raw `find` matcher;
it does not use card or cluster summaries. Each match maps the source
`Pattern`, `SpecificType`, `Start`, and `End` fields to `family`, `subtype`,
`start_ms`, and `end_ms`. Times remain in milliseconds. A missing source
`SpecificType` is returned as `null`. Core families map to the higher-level
groups as follows:

- RC: `Stream`, `Chordstream`, `Jacks`
- LN: `Coordination`, `Density`, `Wildcard`

`difficulty` calls `calculateFixedDensity(osuText, rate)` and returns its
continuous `rcValue` and `lnValue`. `options.rate` must be a finite positive
number and defaults to `1`.

`customModule` imports a `.mjs` module only when its resolved path remains
inside `MALODY_METRICS_MODULES_ROOT`. It requires `run(payload)` or a default
function export and serializes the result through JSON. The backend sends this
operation only after explicit manifest trust and source-fingerprint checks;
this gate is not a JavaScript sandbox.

Failed requests have the shape:

```json
{"id":"request-1","ok":false,"error":"Only 4K osu!mania charts are supported; parsed key count was 7."}
```

Malformed JSON uses `id: null`; errors include missing environment
configuration, unavailable source files, import failures, invalid requests,
and algorithm errors. The worker remains alive and continues with the next
line.
