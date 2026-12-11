# P1 Short WAL Load and Recovery

This drill adds a timed writer to the earlier [deterministic WAL recovery
check](p1-wal-recovery.md). Two verified disposable database copies start
from the same sealed SQLite archive. Each phase schedules 80 transactions
at 75 ms intervals. A separate writer connection appends a 121,484-byte
archived payload and the corresponding receipt to two dedicated fixture
tables in one commit. SQLite WAL autocheckpoint is set to 1,000 pages.

The control phase runs first. The test phase starts RC13 backup operations
after commits 10, 30, and 50. It records transaction latency and WAL file
size at each commit. Each backup is verified and reconstructed with the
existing package recovery wrapper. The expected snapshot prefix is bounded
by commits finished by the backup call and transactions started by the
recorded capture time.

## Results

| Phase | Completed | Transaction p95 | Transaction max | Peak sampled WAL |
| --- | ---: | ---: | ---: | ---: |
| Control | 80/80 | 1.252 ms | 5.781 ms | 4,239,512 bytes |
| With backups | 80/80 | 3.828 ms | 4.809 ms | 4,511,432 bytes |

| Backup trigger | Operation time | Overlapping commits | Restored committed prefix |
| --- | ---: | ---: | ---: |
| 10 | 448 ms | 5 | 10 |
| 30 | 442 ms | 5 | 30 |
| 50 | 442 ms | 5 | 50 |

Each operation time includes the page copy, integrity checks, and
publication. Overlap refers to the whole operation. The writer latency
measures from transaction start through commit, including any threshold
checkpoint. The p95 is the nearest-rank statistic across all 80 writes per
phase. The phases are sequential, approximately six seconds each, and
share the same local disk, so the latency difference remains descriptive.

- **PASS** All restored snapshots passed integrity checks. Both fixture
  tables matched the expected committed prefix with intact payload bytes.
  The 84 program files, 13 original tables, and 13,551 original rows also
  matched the earlier verified restore for each backup.
- **PASS** All 27 tests passed. The new test rejects missing receipts,
  noncontiguous generations, and generations outside the snapshot bounds.
- **NOT RUN** Sustained production write load, service latency,
  separate-device recovery, and release promotion.

## Reproduction

Use a fresh directory. Allow space for three backups, three restores, and
two disposable source copies. This checkpoint used about 628 MiB of
persistent output.

```bash
mkdir var/research/p1-wal-load-example

python3 -B -m scripts.p1_wal_load \
  --sealed-backup var/research/p1-package-recovery/backup \
  --manifest-sha256 d5bf9c6a0df031a14b6df3e302add535206cc44cd2315f18dff1c7863aec72cb \
  --output var/research/p1-wal-load-example
```

Retained logs, hashes, and verification results are in
`var/research/p1-wal-load/`.
