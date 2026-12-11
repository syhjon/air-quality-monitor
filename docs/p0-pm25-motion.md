# P0 Taichung PM2.5 Motion Screen

This experiment checks whether apparent concentration motion is repeatable in the
verified P0 restore. It uses the same 72 hourly origins and 10 km Taichung study
area as the [persistence checkpoint](p0-persistence-replay.md). Each comparison
uses the two archived fields at `origin − 15 minutes` and `origin`.

## Method

- Project the sensors into local east/north meters using the study center.
  Match by hardware ID, exclude pairs with available positions more than 100 m
  apart, and hold the earlier position fixed. Group sensors in 250 m bins and
  average the paired readings in each bin to reduce the influence of dense
  clusters. The grouping scale controls density and spatial splitting.
- Estimate both fields on a 1,000 m grid. For each cell, weight up to eight
  groups by inverse squared distance, clipping distances below 50 m. Require at
  least three groups within 2,000 m and the nearest within 1,250 m. Unsupported
  cells are missing. The alternate interpolation uses inverse distance and a
  2,500 m neighbor radius.
- Compute masked phase cross-correlation for global displacement and TV-L1
  optical flow for local displacement. Standardize each field over their
  common support. Give both optical flow inputs the same neutral padding and
  summarize vectors only in the common mask eroded by two cells. Abstain below
  40 common cells, 12 interior cells, or a concentration standard deviation of
  0.25 µg/m³ in either frame.
- Split the 250 m groups into two repeatable spatial subsets using a hash of
  each bin index. Repeat both motion estimates on each subset. Separately,
  score each subset's grid at the opposite subset's locations by bilinear
  interpolation. Count missing estimates in the coverage denominator.

## Repeatability Rule

A window passes this exploratory screen when the primary global shift has
magnitude 1–4 grid cells and all four variants return estimates. Across the
primary, alternate and both subset variants, each global vector must have a
positive dot product with the primary global shift and differ by at most one
cell. Each local median must be at least half a cell, have a positive dot
product with the primary shift and differ from it by at most 1.5 cells. The
median local vector deviation must also be at most 1.5 cells in each variant.
On at least 30 shared evaluation cells in each variant, the global shift must
reduce standardized alignment MAE by at least 10% relative to zero shift.

Review the number and day distribution of qualifying windows before expanding
the experiment. A 1,000 m grid is an interpolation scale. Archived retrieval
and catalog limitations still apply to these retrospective diagnostics.

## Checkpoint Results

| Measurement | Result |
| --- | --- |
| Windows passing the full repeatability screen | 0 of 72 |
| Primary global zero shift | 70 windows |
| Primary global shift outside the screened range | 1 window |
| Insufficient common support | 1 window |
| Primary local median vector magnitude across estimable windows | Median 78 m, maximum 320 m per 15 minutes |
| Held-out spatial group coverage at each frame | 27,814 of 33,643 (82.67%) |
| Held-out spatial MAE in earlier and later frames | 3.63 and 3.64 µg/m³ |

The outlying estimate was 6 km east and 1 km south at the December 9, 2026
22:00 origin, Taiwan time. One subset returned zero shift and the primary local
flow remained below half a grid cell. The result provides limited evidence at
the tested time, scale, and sensor coverage. The held-out MAE measures
same-time spatial reconstruction.

- **PASS** All five synthetic checks and all 20 tests in the isolated
  research environment passed. The standard environment passed its 15
  applicable tests and skipped the five optional tests.
- **PASS** The isolated restore matched its manifest before and after replay.
  A repeat run produced byte-identical JSON Lines. Per-window totals and
  held-out error aggregates were verified independently.
- **FAIL** The 72-window archive did not supply a repeatable displacement at
  this scale under the exploratory rule defined before replay.
- **NOT RUN** Finer grids, advection candidates, and prospective scoring.
  Keep the candidate stage gated on stronger retrospective evidence and
  keep the issue-time evidence requirement.

## Reproduction

In a separate Python 3.12 environment, install `numpy==2.2.6`,
`scipy==1.15.3`, and `scikit-image==0.25.2`. Use the environment's Python
to run the synthetic checks before the archived replay.

```bash
python -B -m unittest discover -s tests -p test_p0_motion_replay.py -v

python -B -m scripts.p0_motion_replay \
  --restored-dir var/rc13/restores/p0_restore \
  --manifest-sha256 ce6511d53c230b5d19f9eb8da5bc48c95bbbe95e96020c1e3d19335e25db83f5 \
  --p0-end '2026-12-10T17:25:00+08:00'
```

The replay writes JSON Lines to standard output. Each window carries the
source block digests, catalog hash, and results for each gridding variant.
The final summary is emitted after re-verifying the restored files.
Local raw results, logs, resolved dependencies, and hashes are in
`var/research/p0-pm25-motion/`.

Algorithm references are the [scikit-image registration API](https://scikit-image.org/docs/stable/api/skimage.registration.html)
and the [SciPy nearest-neighbor query API](https://docs.scipy.org/doc/scipy/reference/generated/scipy.spatial.cKDTree.query.html).
