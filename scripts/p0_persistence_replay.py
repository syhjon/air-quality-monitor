"""Freeze and score the first retrospective Taichung evaluation cohort."""

import argparse
import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path

from src.air_quality_monitor.adapters.sqlite.replay import ReleaseArchive
from src.air_quality_monitor.domain.evaluation import ErrorMetrics
from src.air_quality_monitor.domain.geo import DEFAULT_CENTER_COORDS, distance_m
from src.air_quality_monitor.domain.time_slots import STEP, hour_of


HORIZONS = (15, 30, 60)
ORIGINS = 72
STRIDE_SECONDS = 3600
RADIUS_KM = 10
MAX_MOVEMENT_METERS = 100
DATABASE_NAME = 'air_quality.sqlite3'
CATALOG_POSITION = '裝置清單座標'


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def verify_restore(directory, expected_manifest_hash):
    manifest_path = directory / 'manifest.json'
    raw_manifest = manifest_path.read_bytes()
    if hashlib.sha256(raw_manifest).hexdigest() != expected_manifest_hash:
        raise ValueError('Restore manifest SHA-256 does not match the trusted digest.')
    files = json.loads(raw_manifest)['files']
    database = directory / DATABASE_NAME
    for suffix in ('-wal', '-shm', '-journal'):
        sidecar = database.with_name(database.name + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise ValueError('Restore contains SQLite sidecar files.')
    for name in ('app.py', DATABASE_NAME):
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f'Restore member is not a regular local file: {name}')
        if files[name] != {'bytes': path.stat().st_size, 'sha256': sha256(path)}:
            raise ValueError(f'Restore member does not match the manifest: {name}')
    return files


def score_pairs(origin, target, total):
    initial = origin['rows'] if origin else ()
    by_id = {row['hardware_id']: row for row in target['rows']} if target else {}
    metrics = ErrorMetrics()
    paired_ids = []
    counts = Counter(origin_rows=len(initial), target_rows=len(by_id),
                     missing_target=0, moved_over_limit=0, catalog_position_pairs=0)
    for row in initial:
        ident = row['hardware_id']
        future = by_id.get(ident)
        if future is None:
            counts['missing_target'] += 1
            continue
        if distance_m(row['lat'], row['lon'], future['lat'], future['lon']) > MAX_MOVEMENT_METERS:
            counts['moved_over_limit'] += 1
            continue
        if any(item['position_source'] == CATALOG_POSITION for item in (row, future)):
            counts['catalog_position_pairs'] += 1
        paired_ids.append(ident)
        metrics.add(row['pm25'], future['pm25'])
        total.add(row['pm25'], future['pm25'])
    counts.update(pairs=metrics.n, scored_origins=int(bool(metrics.n)))
    return sorted(paired_ids), counts, metrics.result()


def slot_receipt(archive, slot, issue_cutoff):
    """Describe the available block evidence without converting it to a receipt."""
    hour = hour_of(slot)
    block = archive.manifest[f'pm:{hour}']
    evidence = 'missing_block'
    if block is not None:
        fetched = block['fetched']
        if not block['mask'] & (1 << ((slot - hour) // STEP)):
            evidence = 'missing_slot_in_block'
        elif fetched < slot:
            evidence = 'block_fetched_before_slot_label'
        elif fetched > issue_cutoff:
            evidence = 'archived_version_after_issue'
        else:
            evidence = 'timestamp_compatible_only'
    return {'source': 'WoT PM2.5', 'valid_time_epoch': slot,
            'issue_cutoff_epoch': issue_cutoff, 'block': block,
            'catalog_sha256': archive.manifest['wot_catalog'],
            'timing_evidence': evidence}


def emit(record, **values):
    print(json.dumps(dict(record=record, **values), allow_nan=False, sort_keys=True))


def replay(directory, expected_manifest_hash, p0_end):
    files = verify_restore(directory, expected_manifest_hash)
    cutoff = hour_of(int(p0_end.timestamp()))
    start = cutoff - STRIDE_SECONDS * ORIGINS
    lat, lon = DEFAULT_CENTER_COORDS
    totals = {lead: ErrorMetrics() for lead in HORIZONS}
    counts_by_lead = {lead: Counter() for lead in HORIZONS}
    origin_timing = Counter()
    emit('input', restore_manifest_sha256=expected_manifest_hash, files=files,
         window_start_epoch=start, latest_target_epoch=cutoff, p0_end=p0_end.isoformat(),
         stride_seconds=STRIDE_SECONDS, origins=ORIGINS, horizons_minutes=HORIZONS,
         center_lat=lat, center_lon=lon, radius_km=RADIUS_KM,
         movement_limit_m=MAX_MOVEMENT_METERS, sqlite_version=sqlite3.sqlite_version,
         evidence='retrospective_archived_observations_only')
    uri = (directory / DATABASE_NAME).as_uri() + '?mode=ro&immutable=1'
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.execute('PRAGMA query_only=ON')
        connection.execute('BEGIN')
        if connection.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise ValueError('SQLite quick_check failed.')
        archive = ReleaseArchive(connection)
        for slot in range(start, cutoff, STRIDE_SECONDS):
            origin = archive.snapshot(slot, lat, lon, RADIUS_KM)
            origin_receipt = slot_receipt(archive, slot, slot)
            origin_timing[origin_receipt['timing_evidence']] += 1
            for lead in HORIZONS:
                target_slot = slot + lead * 60
                target = archive.snapshot(target_slot, lat, lon, RADIUS_KM)
                ids, counts, metrics = score_pairs(origin, target, totals[lead])
                counts_by_lead[lead].update(counts)
                emit('cohort', lead_minutes=lead, origin=origin_receipt,
                     target=slot_receipt(archive, target_slot, slot),
                     paired_hardware_ids=ids, counts=counts, persistence=metrics)
    verify_restore(directory, expected_manifest_hash)
    for lead in HORIZONS:
        counts = counts_by_lead[lead]
        emit('summary', lead_minutes=lead, counts=counts, persistence=totals[lead].result(),
             pair_coverage=counts['pairs'] / counts['origin_rows'] if counts['origin_rows'] else None,
             scored_origin_coverage=counts['scored_origins'] / ORIGINS,
             origin_timing=origin_timing, prospective_status='BLOCKED',
             restore_verified_after_replay=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--restored-dir', type=Path, required=True)
    parser.add_argument('--manifest-sha256', required=True,
                        help='Trusted P0 restore manifest digest from the historical inventory')
    parser.add_argument('--p0-end', type=datetime.fromisoformat, required=True)
    args = parser.parse_args()
    if args.p0_end.tzinfo is None:
        parser.error('--p0-end must include a time zone')
    try:
        replay(args.restored_dir.resolve(strict=True), args.manifest_sha256, args.p0_end)
    except (OSError, ValueError, sqlite3.Error, KeyError) as error:
        parser.exit(1, f'P0 replay failed: {error}\n')


if __name__ == '__main__':
    main()
