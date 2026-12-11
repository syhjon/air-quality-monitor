# P0 Taichung Persistence Replay

This checkpoint freezes the target pairs for retrospective PM2.5 research at 15, 30, and 60 minutes. Persistence uses the concentration at the origin as the prediction for the same sensor at the target time. Review the cohort and receipt rules before starting spatial gridding or scoring candidate models.

## Cohort Definition

- Use 72 hourly origins from December 7, 2026 at 17:00 through December 10, 2026 at 16:00, Taiwan time. The latest evaluated target is December 10 at 17:00. The study area is a 10 km radius around 24.178°N, 120.665°E.
- Use the existing archive reader and fixed-region filter at both times. Require valid PM2.5, the same hardware ID, and a distance of at most 100 m between the positions available to the replay. Each lead time has its own cohort.
- Save IDs by origin and lead so future candidates can score the exact pairs. Record candidate coverage against the entire frozen cohort, including abstentions. When comparing errors on a subset with candidate values, score persistence and the candidate on that identical subset and report its size.
- Preserve the origin and target block hashes, slot masks, recorded block-fetch times, and catalog hash. All paired rows in this replay used fallback catalog coordinates for at least one endpoint. The 100 m check reflects the positions available in this restore.

## Verification

| Lead | Pairs | Pair coverage | Scored origins | MAE | RMSE | Bias |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 15 min | 40,919 | 99.61% | 71/72 | 0.9946 | 6.2986 | +0.0113 |
| 30 min | 40,869 | 99.49% | 71/72 | 1.2553 | 6.5131 | −0.0159 |
| 60 min | 40,324 | 98.16% | 70/72 | 1.6770 | 8.8035 | +0.0033 |

Error units are µg/m³. Pair coverage divides matched pairs by the 41,080 valid origin observations. Scored-origin coverage divides origins with at least one pair by the 72 scheduled origins.

- **PASS** The pinned P0 manifest, archived program, and SQLite file matched before and after replay. SQLite `quick_check` passed through an immutable, read-only connection.
- **PASS** Pair counts and error metrics matched the historical diagnostic for all 216 origin-and-lead records and all three summaries. A second run produced byte-identical JSON Lines. The 15-test regression suite passed.
- **BLOCKED** The stored block versions for all 72 origins have recorded fetch times after their nominal issue cutoff. Earlier versions may have existed. The restore provides one saved catalog version and the last archived block versions, with retrospective evidence only.
- **NOT RUN** Spatial grid and motion experiments, candidate scoring, and prospective forecasting.

## Receipt Contract for Future Prospective Work

Record an immutable receipt for each input version that the forecast actually consumes. Capture the source identifier, upstream revision or model run when available, valid time, local acquisition completion time in UTC, exact payload SHA-256, and the exact catalog version and hash used for spatial selection. Link these receipts to the issue cutoff, actual issuance time, lead, target valid time, and model code and configuration versions. Record target observations and their receipts separately when scoring.

Require acquisition completion and catalog availability at or before the issue cutoff. For observations, also require a valid time at or before that cutoff. Treat missing or inconsistent provenance as unverified. The replay labels a chronologically compatible block timestamp `timestamp_compatible_only`, because a block-level timestamp cannot establish the first arrival of a particular slot or the catalog used at issue time.

## Reproduction

Use a new output path for each run. Take the trusted SHA-256 from the historical relocation inventory entry for `var/rc13/restores/p0_restore/manifest.json`. The command writes one input record, 216 cohort records, and three summaries to standard output. A valid run exits zero and ends with the summaries, which are emitted after checking the restore again. Outputs contain sensor IDs and belong in Git-ignored evidence.

```bash
python3 -B -m scripts.p0_persistence_replay \
  --restored-dir var/rc13/restores/p0_restore \
  --manifest-sha256 ce6511d53c230b5d19f9eb8da5bc48c95bbbe95e96020c1e3d19335e25db83f5 \
  --p0-end '2026-12-10T17:25:00+08:00'

python3 -B -m unittest discover -s tests -v
```

This checkpoint's local evidence is in `var/research/p0-persistence-replay/`.
