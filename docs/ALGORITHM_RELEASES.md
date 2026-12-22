# Algorithm Release Archive

`tools/algorithm_versions.py` provides an explicit opt-in archive and rollback runner for the algorithm implementation. It does not change the active backend, `goal.md`, the default protocol, or the live service.

## Commands

Run these commands from the repository root with the Python environment used by MalodyVMetrics:

```powershell
python -B tools/algorithm_versions.py freeze MVM-ABILITY-1.0.0
python -B tools/algorithm_versions.py list
python -B tools/algorithm_versions.py run MVM-ABILITY-1.0.0 --port 8123
```

`freeze` requires a new release name. The equivalent option form is `freeze --release <release>`. An existing release directory is never overwritten. `--parent <release>` records and validates the previous archived release; the first release may omit it.

The archive root defaults to:

```text
%LOCALAPPDATA%\MalodyVMetrics\algorithm-versions
```

Use `--archive-root` for an explicitly different archive location. `list --json` emits the bounded manifest summaries instead of the tabular view.

## Archive contents

Each release contains an immutable copy of:

- the executable backend source under `backend/`, excluding tests, bytecode caches, and Git metadata;
- the Node worker under `node_worker/`;
- the actual local JavaScript dependency closure used by the worker: Fixed Density, the osu! parser, the pattern parser, the pattern classifier, and their local imports;
- the Baka toolkit source needed by the current loader under `external/baka_toolkit/`: `algorithm/`, `parser/`, `data/`, `rulesets/`, and package metadata.

`manifest.json` records the protocol, release parent, creation time, Python and Node runtime information, original source locations, archive layout, component sizes, JavaScript entrypoints, and the original application data directory. The archive contains no replay/chart input, SQLite database, WAL/SHM file, or input-file hash. Freezing scans only the bounded source trees needed to copy the release and resolve its JavaScript imports.

After a successful freeze, files and directories are made read-only. The tool has no overwrite operation. An interrupted freeze without a manifest is reported as incomplete by `list` and must be handled manually rather than silently reused.

## Running a rollback

`run` selects an archived release without changing the current source tree or stopping the live service. It starts the archived backend with:

- `MALODY_REWORK_ROOT` pointing at the archived JavaScript dependency root;
- `MALODY_BAKA_TOOLKIT_ROOT` pointing at the archived Baka source/rulesets;
- `MALODY_METRICS_MODULES_ROOT` pointing at the archived backend modules;
- `MALODY_METRICS_DATA` pointing at the original application data directory recorded at freeze time.

`--port` is mandatory and is passed to Uvicorn with host `127.0.0.1`. Choose an unused loopback port different from the live service, for example `8123`. The command does not copy or migrate the database and does not run a scan before starting. It also does not issue a stop request to any existing service. The archive runner uses the current Python/installed runtime; the archived runtime versions are recorded for traceability and are not bundled.

This is a process-level rollback runner: the normal service remains unchanged, and the selected historical algorithm is active only in the separately launched process. Return to the current algorithm by stopping the rollback process and using the normal project launcher.
