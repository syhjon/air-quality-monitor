# Architecture

Air Quality Monitor is a modular monolith with a `src/` package layout. The workspace launcher (`python3 app.py`), installed command (`air-quality-monitor`), and development mode use the same composition root. See the [quick start and database settings](../README.md).

## Layer Responsibilities

Paths in this table are relative to `src/air_quality_monitor/`.

| Location | Responsibility |
| --- | --- |
| `app.py`, `legacy_exports.py` | Launch the application and keep legacy import paths compatible. Internal callers import from the modules that own the definitions. |
| `composition.py`, `bootstrap/`, `runtime.py` | Wire HTTP, CLI, and background work to concrete implementations and manage the server lifecycle. Wiring is grouped by observations, models, regional research, and scheduling. |
| `adapters/http.py`, `adapters/cli.py` | Parse input, check its source, translate errors, and format output. Receive application callables through `HttpOperations` and `CliOperations`. |
| `application/` | Coordinate observation archiving and queries, forecasting, backtests, model deployment, regional fusion, and audits. Call external resources through operation-specific callables or protocols. |
| `domain/`, `aq_forecast.py`, `aq_schedule.py` | Own input validation, time slots, spatial queries, fixed-region sampling, transport and fusion calculations, acceptance thresholds, and lease rules. |
| `adapters/sqlite/`, `aq_schedule_sqlite.py` | Own the SQLite schema, queries, write transactions, and read-only snapshots. Registry and ledger operations use the relevant model transaction. Lease acquisition uses `BEGIN IMMEDIATE`. |
| `adapters/sources/`, `adapters/files/` | Handle network requests and format conversion for Taichung, WoT, CWA, and regional sources, plus offline file imports. Regional ingestion records receipt evidence before decoding and batch writes. |
| `web/index.html`, `adapters/web_assets.py` | Serve the map, history cache worker, and development reload behavior. |

## Representative Call Paths

| Behavior | Before the Refactor | Current Call Path |
| --- | --- | --- |
| Interactive forecast | The HTTP handler called `local_forecast` in the same file, which read input versions, loaded PM2.5 and wind observations, and ran the model. | HTTP → `application/forecast.py` → injected `ForecastInputs`. The application workflow owns caching, forecast input assembly, and version checks. SQLite queries for the observation versions live in `adapters/sqlite/history.py`. |
| Regional scheduling | A thread in `app.py` coordinated leases, downloads, and status. | `application/automation.py` uses injected lease and acquisition operations. Lease and retry rules live in `aq_schedule.py`. SQL lives in `adapters/sqlite/scheduling.py` and `aq_schedule_sqlite.py`. The workflow publishes job status after the transaction commits. |
| Model deployment and prospective scoring | Routes, eligibility checks, and registry and ledger access lived in `app.py`. | HTTP or scheduler → `application/registry.py` or `application/deployment.py` → injected registry snapshots or transactions. Eligibility rules and SQL each have a clear owner. |
| Fixed-region sampling | Standard backtests and validation snapshots each decoded and filtered observations. | Both paths obtain raw hourly blocks at their boundaries and share `fixed_region_snapshot` in `domain/observations.py`. |

Add a source by handling request URLs, retry error details, and format conversion in a source adapter. Supply the relevant acquisition or archive operation at the composition root so existing scheduling and preservation rules can be reused. For a forecast model, first define the input contract, then connect it to existing validation and version checks.

## Verification and Recovery

Run `python3 -B -m unittest discover -s tests -v` to check dependency direction, application workflows with test doubles, SQLite transaction rollback, and CLI compatibility. Development mode watches the package's Python sources and the map asset.

`aq_rc11_compat.sha256` identifies the verified combination of per-file SHA-256 digests, starting with package `app.py` and followed by the other Python files in relative-path order. The verified combination retains the legacy RC11 model identifier. Other combinations go through the existing version checks.

[RC13](../releases/rc13/README.md) preserves the standalone candidate and its recovery procedure. Recovery for the active package must cover the root launcher, the full `src/air_quality_monitor/` package including the map asset, the packaging configuration, and the compatibility file. Multi-file recovery, real prospective accuracy, and sustained operation still require acceptance evidence.
