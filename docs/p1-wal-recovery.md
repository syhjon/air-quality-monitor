# P1 SQLite WAL Recovery Drill

This checkpoint proves the transaction boundary of a multi-file recovery
backup while the SQLite source has an active writer. The fixture uses a
disposable copy of the verified [P1 package backup](p1-package-recovery.md).
It reuses the unchanged RC13 Online Backup API implementation and the
multi-file restore wrapper.

## Transaction Sequence

The drill stores a generation marker in each of two existing settings
tables on the disposable copy. The writer commits both markers at generation
1, begins generation 2, and holds it open while RC13 opens its read
transaction. After the first nonfinal backup step, a fixture hook yields
to the writer connection. The writer commits generation 2, rolls back a
one-table generation 3 change, and commits both markers at generation 4.
The backup then continues. This scheduling makes transaction overlap
deterministic and measures snapshot correctness under controlled writes.

## Results

| Check | Observed |
| --- | --- |
| Data remaining when writes started | 104,823,974 bytes |
| Writer marker values after first commit and after rollback | `[2, 2]` and `[2, 2]` |
| Writer marker values after final commit | `[4, 4]` |
| Restored marker values | `[1, 1]` |
| WAL frames checkpointed during backup | 4 of 8 |
| WAL frames checkpointed after backup | 8 of 8 |
| Standalone restore integrity check | Passed |

- **PASS** All 84 application files matched the earlier restore. The
  independent comparison removed only the two probe rows from a separate
  comparison copy and matched schema and row digests for all 13 tables and
  13,551 original rows. The sealed input and both restore outputs retained
  their hashes during verification.
- **PASS** The 26-test project suite and 8-test RC13 preservation suite
  passed, including the existing synthetic lock and snapshot tests.
- **NOT RUN** Sustained production write load, service latency under
  backup, and recovery from a separate storage device. The observed WAL
  counts describe the deterministic fixture.

## Reproduction

Choose a fresh output directory with sufficient room for the backup and
restore. Use the trusted seal from the earlier package drill.

```bash
mkdir var/research/p1-wal-recovery-example

python3 -B -m scripts.p1_wal_recovery \
  --sealed-backup var/research/p1-package-recovery/backup \
  --manifest-sha256 d5bf9c6a0df031a14b6df3e302add535206cc44cd2315f18dff1c7863aec72cb \
  --output var/research/p1-wal-recovery-example
```

Local logs, results, backups, and their hashes are under
`var/research/p1-wal-recovery/`.
