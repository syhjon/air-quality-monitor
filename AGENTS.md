# Air Quality Monitor Agent Handoff

## Project Purpose and Final Target

Air Quality Monitor collects Taiwan PM2.5 and wind observations into local SQLite and displays them on a browser map with 24-hour, 72-hour, 7-day, and 30-day history views. The experimental forecast interface supports 5- to 60-minute lead times in five-minute increments. Evidence for predictions at arbitrary coordinates is still pending.

The final target is a recoverable, continuously operating PM2.5 monitoring and nowcasting system with reproducible accuracy evidence from real observations. Start in one fixed Taichung study area and qualify 15-, 30-, and 60-minute forecasts separately. Publish forecasts only for supported regions and lead times that pass validation. Clearly identify missing, stale, or unsupported inputs and keep the existing forecast behavior for unqualified research candidates. Expand coverage only after repeating validation for the new scope.

A release is ready for user approval when qualifying models pass the existing held-out and prospective evidence requirements, their exact inputs and outputs can be replayed, the system passes sustained operation checks, and a verified backup can be restored on another storage device. See [Definition of Done](#definition-of-done).

## Start Here

The handoff baseline is December 11, 2026, Taiwan time. Verify the actual working tree, database, and evidence before relying on historical results. The active package is RC11. RC13 is a separate, single-file recovery candidate based on the RC12 handoff. Use the original handoff package, reports, and logs as evidence for their corresponding versions.

Run these commands from the repository root.

```bash
git status --short --branch
python3 -B app.py --help
python3 -B -m unittest discover -s tests -v
git diff --check
```

Start with `python3 app.py` and open [http://127.0.0.1:8765/](http://127.0.0.1:8765/). Use `python3 app.py --dev` for local development. Python 3.12.11 was used for local verification. The server and SQLite access use the Python standard library, the map uses Leaflet, and GRIB2 decoding can use optional ecCodes. See the [quick start](README.md) and [architecture guide](docs/ARCHITECTURE.md).

## Repository Layout and Design Rules

| Path | Responsibility |
| --- | --- |
| [app.py](app.py) | Workspace compatibility launcher. [composition.py](src/air_quality_monitor/composition.py) and `bootstrap/` wire HTTP, CLI, and background work. |
| [src/air_quality_monitor/](src/air_quality_monitor/) | `domain/` owns rules and calculations, `application/` coordinates workflows, and `adapters/` owns HTTP, CLI, SQLite, files, and external sources. |
| [aq_forecast.py](src/air_quality_monitor/aq_forecast.py) | Shared wind vectors, spatial interpolation, and PM2.5 transport for forecasts, backtests, and scheduled jobs. |
| [aq_schedule.py](src/air_quality_monitor/aq_schedule.py), [aq_schedule_sqlite.py](src/air_quality_monitor/aq_schedule_sqlite.py) | Regional acquisition scheduling, lease and retry rules, and SQLite persistence. Lease claims use one `BEGIN IMMEDIATE` transaction. In-memory status changes after a successful commit. |
| [aq_rc11_compat.sha256](src/air_quality_monitor/aq_rc11_compat.sha256) | Preserves the historical model identifier only for the verified multi-file build. Other builds have their own identifier. |
| [tests/](tests/) | Standard-library `unittest` regression suite. |
| [releases/rc13/](releases/rc13/README.md) | Standalone RC13 candidate and operator guide for verifying backup, model input snapshots, and isolated restores. |
| `var/rc13/backups/`, `var/rc13/restores/`, `var/rc13/evidence/` | Git-ignored local backups, isolated restores, reports, and raw logs. Obtain the required local artifacts after a fresh clone. |

- Follow widely used Python repository conventions. Use the existing `src/`, `tests/`, `docs/`, `pyproject.toml`, `releases/`, and local `var/` roles. Avoid personal, machine-specific, or agent-specific directory structures. Explain the purpose, convention, and compatibility impact of any new directory or move.
- Design for high cohesion and low coupling. Keep rules that change together in one module and share them across HTTP, CLI, and background entry points. Boundaries parse inputs and format outputs. Application workflows coordinate operations and transactions. Adapters handle SQLite and external I/O. Domain rules depend on data and the capabilities they require, with concrete implementations supplied by the composition root.
- Reuse existing functions and classes. Keep dependency direction explicit and resolve import cycles at their source. For each new boundary, identify the change it isolates and verify shared behavior, error handling, and transaction ownership.
- Preserve existing identifiers, public import paths and signatures, HTTP and CLI contracts, SQLite identifiers and schema, query results, and error behavior. Verify small changes through existing entry points. Confirm scope and migration needs before changes to public contracts, schema, data locations, or major repository moves.

## Completed Work in Chronological Order

| Order | Work | Verified Result |
| --- | --- | --- |
| 1 | V1 through RC11 established the local application | Observation map, SQLite archive, history timeline, experimental physics-based transport, backtests, model registry and prospective ledger, and optional regional acquisition and scheduling. |
| 2 | December 10, 2026. Established and preserved the P0 baseline | The then-current workspace was RC11 and the handoff package was RC12. An isolated backup and restore passed. A 30-day archive audit found 98.51% PM2.5 and 98.31% wind-marker time-slot coverage. Validation, deployment-event, and prospective ledger tables had zero rows in that snapshot. |
| 3 | December 10, 2026. Built the RC13 candidate | Added consistent SQLite backup, manifest and SHA-256 verification, integrity checks, content-addressed model-input snapshots, and isolated restore. All 13 tables in an approximately 101 MiB real database matched, and the restored copy started. Two synthetic model cases and their scores were replayed. |
| 4 | December 10, 2026. Reused source evidence and ran a historical diagnostic | Archived GFS and IFS samples, a 72-hour single-cell GEOS-CF response, and WoT PM data decoded successfully. The WoT wind-grid proxy returned HTTP 200 with an empty body twice. The 60-minute Taichung persistence diagnostic on retrospectively archived observations had 40,324 pairs and MAE of 1.6770 µg/m³. |
| 5 | December 11, 2026. Established version control | The initial Git commit was `ec4fbb0`. The first push was blocked by authentication. Remote `main` was later verified at the package layout commit `cb9f66a`. |
| 6 | December 11, 2026. Extracted RC11 forecast and schedule rules | Six contract tests, 9,216 schedule comparisons, native RC11 startup, and a synthetic Chrome map regression passed. Model identity compatibility was preserved. |
| 7 | December 11, 2026. Organized releases, local artifacts, and quick start | Moved RC13 to `releases/rc13/` and local artifacts to `var/rc13/`. Preserved original evidence and historical paths. All 225 relocation checks passed against the historical tree. |
| 8 | December 11, 2026. Adopted the `src/` layout and extracted the map | Added packaging, GitHub Actions regression tests, architecture documentation, and the workspace compatibility launcher at `cb9f66a`. |
| 9 | December 11, 2026. Split RC11 into domain, application, and adapter layers | At `21c5577`, the composition root injects sources, SQLite operations, and model workflows. Twelve package tests and eight standalone RC13 preservation tests passed locally. Evidence includes 33 HTTP response comparisons and 183 signature comparisons. Reports, raw logs, and SHA-256 inventory are in `var/refactor/layered-rc11/`. |

## Next Work in Priority Order

The first P0 checkpoint regenerated the Taichung persistence baseline and froze retrospective cohorts for 15, 30, and 60 minutes. The second P0 checkpoint ran the 1,000 m grid and 15-minute motion screen. The [earlier-episode replication](docs/p0-motion-replication.md) extended that screen to 648 disjoint windows. None of the 720 total windows passed. Review the [cohort and receipt contract](docs/p0-persistence-replay.md) and [motion method](docs/p0-pm25-motion.md). Finer grids and advection remain gated on stronger evidence. Issue-time availability remains **BLOCKED**.

The [P1 multi-file recovery checkpoint](docs/p1-package-recovery.md) verified and restored the committed RC11 application together with the real P0 SQLite copy. The restored launcher, web assets, historical API and model identity passed on an isolated local copy. Recovery from a separate storage device remains **NOT RUN**.

The [P1 installed recovery checkpoint](docs/p1-installed-recovery.md) rebuilt the recovered package offline and verified the wheel-installed command from a fresh environment outside the source tree. All 78 packaged files and the legacy model identity matched.

The [P1 WAL recovery checkpoint](docs/p1-wal-recovery.md) used a disposable copy of the verified SQLite archive. Two commits and one rollback completed after the backup reader pinned its snapshot. The restored package retained the earlier committed values in both probe rows. Production write-load acceptance and separate-device recovery remain **NOT RUN**.

The [P1 short WAL load checkpoint](docs/p1-wal-load.md) compared two isolated 80-transaction phases and verified three backups under the scheduled write workload. The restored committed prefixes were 10, 30, and 50 transactions. This establishes local recovery behavior for the fixture and records a short latency baseline.

1. **P0. Verify preservation and establish a fair research baseline.** Verify the isolated P0 SQLite restore and use it read-only for replay. Reuse the existing archive reader and 72-hour persistence diagnostic in the 10 km Taichung study area. Define a common set of target sensors, issue times, valid times, and lead times before scoring candidates. Define the receipt fields needed for future replay, including observation or model valid time, acquisition completion time, source version, catalog version, and payload hash. The old archive and its current catalog support retrospective analysis. Some observations were fetched weeks after their labeled valid times, so reconstruct issue-time availability only where the evidence supports it.
2. **P0. Test whether apparent PM2.5 motion is repeatable.** In an isolated Python environment, build regular, projected concentration grids with explicit support and missing-data masks. Start with 1,000 m spacing. Test 500 m and 250 m only if held-out sensors and spatial support justify them. Compare global phase correlation with local optical flow using existing NumPy, SciPy, scikit-image, or OpenCV routines. Test stationary hotspots, concentration changes in place, and sensor dropout alongside known synthetic shifts. Check whether motion persists across real episodes, sensor subsets, and reasonable gridding choices. Report abstentions and failed cases. Cell spacing alone does not establish observational resolution.
3. **P1. Compare short-horizon candidates and close recovery gaps.** If real observations support repeatable motion, benchmark PySTEPS-based advection at 15, 30, and 60 minutes against persistence and the existing IDW/physical model. Use tobac to inspect hotspot tracks, splits, or merges as a separate diagnostic. Treat apparent concentration motion as distinct from measured wind and compare the two only with aligned times, units, heights, and direction conventions. Check the installed research package APIs and record exact dependencies. Keep research execution outside browser timeline requests and use injected model inputs where integration is needed. In parallel, verify that the root launcher, full package and web assets, packaging settings, database, and compatibility file can be restored into an isolated directory and started. A separate-device recovery drill is still pending. Before proposing an RC13 promotion, document RC11/RC12 behavior differences and a rollback procedure.
4. **P1. Accumulate issue-time evidence and validate prospectively.** Reuse available raw GFS, IFS, GEOS-CF, CAMS, and WoT evidence before making new requests. Resolve the WoT wind-grid empty response, wind units and direction conventions, `fetched` semantics, and catalog version gaps. Verify CAMS usage terms and exact request parameters and obtain appropriate CWA access before live checks. For external fusion, require matching geography and valid times at the intended lead with acquisition completed by the issue cutoff. Complete RC7 bias and weighting, RC9 hybrid validation, and RC10 replay and scoring in that order when the required real inputs exist. Use chronologically separate calibration, screening, and final holdout periods with cross-boundary leakage excluded. Freeze selection before opening the holdout. Then issue shadow forecasts before target observations arrive, record their exact inputs, and score them later. The end-to-end real-data release gate remains **BLOCKED** pending the required common samples and prospective records.
5. **P2. Decide whether residual modeling helps and complete operational acceptance.** Consider scikit-learn or XGBoost residual models after simpler methods establish repeatable error patterns. Compare any addition with the same baselines and frozen evaluation protocol. Run consecutive 24-hour, 7-day, and 30-day operational checks and record source coverage, freshness, SQLite WAL growth, disk and memory use, API latency, and map responsiveness. Real sustained operation is **NOT RUN** in the handoff evidence. Obtain user approval before enabling new automatic acquisition, prospective scheduling, candidate deployment, or a stable release.

Use the [PySTEPS paper](https://gmd.copernicus.org/articles/12/4185/2019/) as a reference for motion estimation and advection. Use the [tobac paper](https://gmd.copernicus.org/articles/17/5309/2024/) for feature detection, segmentation, and tracking. Their published results cover precipitation and meteorological objects respectively. Validate applicability separately on Taiwan PM2.5 observations.

## Definition of Done

- **Forecast skill.** Evaluate each candidate lead time on identical station, issue-time, and target-time pairs. Report candidate coverage over eligible targets, scored-origin coverage, MAE, RMSE, and bias. Use the existing [acceptance implementation](src/air_quality_monitor/domain/evaluation.py) and preserve all applicable release and source gates. The existing unified validation gate checks at least 100 pairs and 10 scored origins, at least 80% pair and origin coverage, at least 5% MAE improvement over persistence, RMSE at or below persistence, and MAE and RMSE at or below `IDW K=50`. The MAE skill formula is `1 - candidate_MAE / persistence_MAE`. Treat insufficient evidence as **BLOCKED** and an adequately tested result below the gates as **FAIL**. Use the existing [prospective reliability checks](src/air_quality_monitor/application/reliability.py) for forward-issued forecast evidence.
- **Replay and recovery.** Record exact input data and availability, source and catalog versions, model code and configuration, forecasts, and later scoring observations. Recompute issued values and scores from the preserved versions. Verify the complete backup with SHA-256, restore it to a new location on a separate device, and prove the restored application and database work together.
- **Operation and release.** Complete the sustained checks, retain the existing fallback behavior for unqualified candidates, document the qualified region and lead times, and record the user's release decision.

## Data and Evidence Rules

- Preserve production SQLite, WAL, historical observations, model records, and original evidence. Use isolated copies for tests and fault injection. Use a validated SQLite backup method and restore into a new destination.
- Retain Taiwan data sources, the 72-hour default history view, zoom level 14, the map layout, and current cache behavior. The browser preloads only the active tab's data. Keep additional acquisition, weather archiving, prospective jobs, and deployment under explicit controls.
- Keep synthetic regression, source decoding, retrospective diagnostics, and genuinely forward-issued forecasts separate in reports. Use actual acquisition timestamps for as-of checks. Preserve version, time, coverage, and quality thresholds.
- Record code and input versions, commands, changes, acceptance decisions, raw logs, and SHA-256 for each batch. Classify results as **PASS**, **FAIL**, **BLOCKED**, or **NOT RUN**. Four historical handoff tests include RC12-only assumptions and have known failures on RC11. Consult their logs before assigning a new regression.
- Write maintained documentation and agent handoff notes in English. Historical reports and raw artifacts may retain their original language.
- Keep original evidence and hash inventories intact. Verify historical tracked paths against the matching Git revision. The RC13 relocation inventory uses `a1c5d3a` and the layered RC11 inventory uses `21c5577` for tracked content. Reproduction scripts can refresh logs. Verify the original inventory first and run replays in an isolated copy when preserving original output matters.

## Local Evidence and Reproduction

When the local evidence exists, the layered RC11 comparison can run on an isolated database and loopback port. The independent RC13 suite exercises preservation separately.

```bash
python3 -B var/refactor/layered-rc11/reproduce.py
python3 -B var/rc13/evidence/rc13/test_preservation.py
```

[RC13 acceptance](var/rc13/evidence/FINAL_REPORT.md) · [P0 database inventory and recovery](var/rc13/evidence/data/FINAL_REPORT.md) · [RC11 refactor acceptance](var/rc13/evidence/refactor/FINAL_REPORT.md) · [Layered RC11 acceptance](var/refactor/layered-rc11/REPORT.md) · [Source verification](var/rc13/evidence/sources/FINAL_REPORT.md) · [P2 persistence diagnostic](var/rc13/evidence/p2/FINAL_REPORT.md)
