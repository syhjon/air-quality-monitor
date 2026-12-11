# Air Quality Monitor V2.0.0 RC13 Candidate

The [standalone candidate](app.py) is based on the RC12 handoff package. Run the commands in this guide from the repository root. The active application is documented in the [main README](../../README.md).

| Path | Purpose |
| --- | --- |
| `releases/rc13/` | Version-controlled candidate source and operating guide |
| `var/rc13/backups/` | Local consistent backups |
| `var/rc13/restores/` | Local isolated restores |
| `var/rc13/evidence/` | Local acceptance reports, raw logs, and verification tools |

Git ignores `var/`. Obtain the local backups and evidence before running the corresponding examples.

## Verify and Restore the Existing Backup

The RC13 backup contains a copy of the real P0 database and the RC11 program that was used with it. This pairing lets you restore the data with its matching application.

```bash
python3 releases/rc13/app.py --rc13-help

python3 releases/rc13/app.py --rc13-verify var/rc13/backups/rc13_backup \
  --rc13-expect-sha c81bddcbe645f3bca1034a21cffe9f36915588ef7c8946689f20403162375ea4

python3 releases/rc13/app.py --rc13-restore var/rc13/backups/rc13_backup \
  --rc13-restore-to var/rc13/restores/manual_restore \
  --rc13-expect-sha c81bddcbe645f3bca1034a21cffe9f36915588ef7c8946689f20403162375ea4
```

The destination `manual_restore` must be new and its parent must already exist. The restore command creates files. Before starting the restored program, review its data and configuration. A normal start uses the SQLite database in the restored directory and may make network requests to existing Taiwan data sources. To preserve the verified restore, run the program from a separate writable copy. Its database checksum will change when it receives new data.

## Create a Manual Backup or Research Snapshot

```bash
python3 releases/rc13/app.py --rc13-backup var/rc13/backups/manual_backup \
  --rc13-db var/rc13/backups/p0_baseline/air_quality.sqlite3 \
  --rc13-code var/rc13/backups/p0_baseline/app.py

python3 releases/rc13/app.py --rc13-snapshot var/rc13/backups/manual_model_store \
  --rc13-db var/rc13/backups/p0_baseline/air_quality.sqlite3 \
  --rc13-code var/rc13/backups/p0_baseline/app.py
```

- To freeze backtest inputs, create a snapshot, restore it into an isolated research directory, and point the existing offline CLI at the restored database. Use `--rc13-report` to include original report files. When preserving a registered validation run, `--rc13-model-id` checks the validation record against the archived program SHA-256. A snapshot contains the entire database, including any PM2.5 observations, wind markers and catalogs, model grids, weather and environmental data, regional raw and normalized data, receipts, validation records, and prospective scores present at capture time. Recovering an earlier overwritten record requires an older snapshot. A retrospective snapshot establishes what the database held at capture time.
- `--rc13-snapshot` returns a self-contained snapshot directory under `snapshots/`. The snapshot store deduplicates matching database, program, and report files by SHA-256 using read-only hard links on the same filesystem. A changed database requires a new complete database copy. File permissions protect against ordinary writes, while SHA-256 verifies integrity. Restores create independent working files.
- The output contains `manifest.json`, its SHA-256, database and program hashes, schema and row counts, key source and model identity summaries, and SQLite check results. Store the manifest digest separately and supply it through `--rc13-expect-sha`. Keep a verified backup on a separate storage device to cover local disk failure.
- The default free-space reserve is 64 MiB and the default operation deadline is 300 seconds. Adjust them with `--rc13-min-free-mib` and `--rc13-timeout`. Staging and destination share a filesystem, and publication uses an atomic rename that rejects an existing destination. After an interruption, check stderr for the `.rc13-partial-*` path. The code checks the deadline during backup callbacks, SQLite queries, and file block processing.
- Backup opens a read-only SQLite transaction on the source. SQLite still coordinates `-wal` and `-shm` for an active WAL database, and the backup can delay WAL checkpoint progress. Include concurrent production reads and writes, available disk space, and the backup destination in sustained operation testing. [SQLite Online Backup API](https://www.sqlite.org/backup.html) · [SQLite WAL](https://sqlite.org/wal.html)

The real-data recovery drill ran on macOS with APFS. The Linux no-overwrite publication path still needs validation on the target filesystem. Backup and restore are manual CLI operations.

## Verify the Local Archive

The original acceptance report is at `var/rc13/evidence/FINAL_REPORT.md`. Original logs, manifests, and hash inventories retain their historical paths. The original pre-relocation guide and test scripts are under `var/rc13/evidence/original-layout/`.

Run the standalone preservation tests against the current checkout.

```bash
python3 -B var/rc13/evidence/rc13/test_preservation.py
```

The relocation inventory at `var/rc13/evidence/SHA256SUMS.relocated.txt` pins the historical source tree and local evidence. The tracked files it references are from commit `a1c5d3a`. Check that inventory against an isolated copy of that source tree together with the original local evidence. For example, retrieve the exact guide included in the inventory and compare its digest.

```bash
git show a1c5d3a:releases/rc13/README.md | shasum -a 256
```

The historical `var/rc13/evidence/refactor_compare.py` script also uses the pre-package RC11 layout. Use its matching source tree for historical reproduction and see [AGENTS.md](../../AGENTS.md) for the current package checks.
