"""Test apparent PM2.5 displacement on the verified Taichung restore."""

import argparse
import hashlib
import math
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime
from importlib.metadata import version
from pathlib import Path

import numpy as np
from scipy.interpolate import RegularGridInterpolator

from src.air_quality_monitor.adapters.sqlite.replay import ReleaseArchive
from src.air_quality_monitor.domain.evaluation import ErrorMetrics
from src.air_quality_monitor.domain.geo import DEFAULT_CENTER_COORDS, distance_m
from src.air_quality_monitor.domain.time_slots import hour_of

from .p0_persistence_replay import (
    DATABASE_NAME, MAX_MOVEMENT_METERS, ORIGINS, STRIDE_SECONDS, emit, verify_restore,
)
from .pm25_motion import GridSpec, concentration_grid, displacement, motion_screen


GRID = GridSpec()
ALTERNATE = replace(GRID, power=1, neighbor_radius_m=2500)
GROUP_METERS = 250
LAG_SECONDS = 15 * 60
FOLDS = ('fold_0', 'fold_1')


def grouped_readings(first, second):
    """Anchor stable paired sensors to their first available location."""
    center_lat, center_lon = DEFAULT_CENTER_COORDS
    north_scale = math.pi * 6371008.8 / 180
    east_scale = north_scale * math.cos(math.radians(center_lat))
    targets = {row['hardware_id']: row for row in second}
    groups = defaultdict(list)
    for row in first:
        target = targets.get(row['hardware_id'])
        if target is None or distance_m(row['lat'], row['lon'], target['lat'], target['lon']) > MAX_MOVEMENT_METERS:
            continue
        east = (row['lon'] - center_lon) * east_scale
        north = (row['lat'] - center_lat) * north_scale
        cell = math.floor(east / GROUP_METERS), math.floor(north / GROUP_METERS)
        groups[cell].append((east, north, row['pm25'], target['pm25']))
    aggregated, folds = [], []
    for cell, values in sorted(groups.items()):
        aggregated.append(np.mean(values, axis=0))
        folds.append(hashlib.sha256(f'{cell[0]},{cell[1]}'.encode()).digest()[0] % 2)
    return (np.asarray(aggregated, dtype=float).reshape(-1, 4), np.asarray(folds, dtype=int),
            sum(map(len, groups.values())))


def grids(groups, spec):
    return tuple(concentration_grid(groups[:, :2], groups[:, column], spec) for column in (2, 3))


def score_holdout(fields, held_out, totals):
    for field, column, total in zip(fields, (2, 3), totals):
        estimate = RegularGridInterpolator((GRID.axis, GRID.axis), field,
                                            bounds_error=False)(held_out[:, (1, 0)])
        for predicted, observed in zip(estimate, held_out[:, column]):
            if np.isfinite(predicted):
                total.add(float(predicted), observed)


def replay(directory, manifest_hash, end):
    files = verify_restore(directory, manifest_hash)
    cutoff = hour_of(int(end.timestamp()))
    start = cutoff - ORIGINS * STRIDE_SECONDS
    counts = Counter()
    daily = defaultdict(Counter)
    holdout_total = [ErrorMetrics(), ErrorMetrics()]
    holdout_eligible = 0
    emit('input', files=files, restore_manifest_sha256=manifest_hash,
         nominal_window_end=end.isoformat(), first_origin_epoch=start,
         last_origin_epoch=cutoff - STRIDE_SECONDS, lag_seconds=LAG_SECONDS,
         center=DEFAULT_CENTER_COORDS, group_m=GROUP_METERS, primary=asdict(GRID),
         alternate=asdict(ALTERNATE), evidence='retrospective_only',
         environment={'python': sys.version.split()[0], **{
             package: version(package) for package in ('numpy', 'scipy', 'scikit-image')}})
    uri = (directory / DATABASE_NAME).as_uri() + '?mode=ro&immutable=1'
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.execute('PRAGMA query_only=ON')
        connection.execute('BEGIN')
        archive = ReleaseArchive(connection)
        for origin in range(start, cutoff, STRIDE_SECONDS):
            earlier = origin - LAG_SECONDS
            frames = [archive.snapshot(slot, *DEFAULT_CENTER_COORDS, GRID.radius_m / 1000)
                      for slot in (earlier, origin)]
            rows = [frame['rows'] if frame else [] for frame in frames]
            group, fold, paired = grouped_readings(*rows)
            totals = [ErrorMetrics(), ErrorMetrics()]
            variants = {'primary': displacement(*grids(group, GRID)),
                        'alternate': displacement(*grids(group, ALTERNATE))}
            for index, label in enumerate(FOLDS):
                fields = grids(group[fold == index], GRID)
                variants[label] = displacement(*fields)
                held_out = group[fold != index]
                score_holdout(fields, held_out, totals)
                score_holdout(fields, held_out, holdout_total)
            status = motion_screen(variants)
            counts[status] += 1
            daily[datetime.fromtimestamp(origin, end.tzinfo).date().isoformat()][status] += 1
            holdout_eligible += len(group)
            emit('window', earlier_epoch=earlier, origin_epoch=origin,
                 before_sensor_count=len(rows[0]), after_sensor_count=len(rows[1]),
                 paired_sensors=paired, spatial_groups=len(group),
                 variants=variants, screen=status, holdout=[m.result() for m in totals],
                 input_blocks=[archive.manifest[f'pm:{hour_of(t)}'] for t in (earlier, origin)],
                 catalog_sha256=archive.manifest['wot_catalog'])
    verify_restore(directory, manifest_hash)
    emit('summary', windows=ORIGINS, screen_counts=counts, by_day=daily,
         holdout_eligible_per_frame=holdout_eligible,
         holdout_before=holdout_total[0].result(), holdout_after=holdout_total[1].result(),
         restore_verified_after_replay=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--restored-dir', type=Path, required=True)
    parser.add_argument('--manifest-sha256', required=True)
    parser.add_argument('--p0-end', type=datetime.fromisoformat, required=True)
    args = parser.parse_args()
    if args.p0_end.tzinfo is None:
        parser.error('--p0-end must include a time zone')
    try:
        replay(args.restored_dir.resolve(strict=True), args.manifest_sha256, args.p0_end)
    except (OSError, ValueError, sqlite3.Error, KeyError) as error:
        parser.exit(1, f'P0 motion replay failed: {error}\n')


if __name__ == '__main__':
    main()
