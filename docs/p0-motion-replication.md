# P0 Historical Motion Replication

This stage extends the [Taichung motion screen](p0-pm25-motion.md) to the
earlier portion of the same verified archive. The model, 15-minute lag,
1,000 m grid, sampling frequency, spatial splits, and screening thresholds
are inherited from the first experiment.

## Episode Selection

Use the first origin of the previous experiment, December 7, 2026 at 17:00
Taiwan time, as an exclusive boundary. Select every complete 72-origin block
backwards from this boundary. Emit them in chronological order. This rule
uses the archive bounds and does not select on concentrations or screen
results. Count any missing hour inside a selected block in the denominator.
The first eligible hourly origin must allow its preceding 15-minute frame to
fall within the archived hours. Report any leading hours left outside the
complete blocks, and check positive windows by date to avoid counting a
cluster of nearby origins as independent episodes.

## Results

The nine additional episodes covered November 10, 2026 at 17:00 through
December 7, 2026 at 16:00, Taiwan time. Three eligible hourly origins at the
beginning of the archive were left outside the complete blocks. Input frame
times were disjoint from the original 72-window experiment.

| Outcome | Earlier episodes | Original episode | Combined |
| --- | ---: | ---: | ---: |
| Windows | 648 | 72 | 720 |
| Passed the fixed screen | 0 | 0 | 0 |
| Primary global zero shift | 632 | 70 | 702 |
| Primary global shift outside the screen range | 2 | 1 | 3 |
| Insufficient support | 14 | 1 | 15 |

Both earlier nonzero global shifts occurred on November 22. They exceeded
7 km per 15 minutes, each had zero shift in at least one spatial subset,
and both had primary median local flow below 0.12 km. The replicated
same-time grid reconstruction covered 245,290 of 297,779 eligible
spatial-group evaluations per frame (82.37%). Pooled MAE was 5.47 µg/m³
for the earlier frames and 5.46 µg/m³ for the later frames.

- **PASS** The verified restore stayed identical through the nine episodes.
  The output contains 648 distinct hourly origins, completes all planned
  episodes, and uses unchanged interpolation and motion settings. All 23
  tests passed in the isolated research environment.
- **FAIL** The replicated archive still supplies no window meeting the fixed
  motion screen. The result applies to the sampled hours, study area, grid
  scale, lag, and archive provenance. The coarse global screen has limited
  sensitivity to smaller shifts.
- **NOT RUN** Finer grids and advection forecast testing. The separate
  multi-file recovery track is available for the next checkpoint.

## Reproduction

Use the same isolated Python environment as the previous motion checkpoint.
Generate the JSON Lines into a new local path, then summarize the completed
output. The summarizer checks for missing or duplicate windows and verifies
that every episode used the same manifest and settings.

```bash
python -B -m scripts.p0_motion_replication run \
  --restored-dir var/rc13/restores/p0_restore \
  --manifest-sha256 ce6511d53c230b5d19f9eb8da5bc48c95bbbe95e96020c1e3d19335e25db83f5 \
  --before '2026-12-07T17:00:00+08:00' > motion-replication.jsonl

python -B -m scripts.p0_motion_replication summarize motion-replication.jsonl
```

Local raw outputs, verification logs, and hashes are in
`var/research/p0-motion-replication/`.
