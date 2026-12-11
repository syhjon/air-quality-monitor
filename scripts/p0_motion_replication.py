"""Replicate the fixed motion screen in older, disjoint archive episodes."""

import argparse
import json
import math
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path

from src.air_quality_monitor.domain.time_slots import hour_of

from .p0_motion_replay import LAG_SECONDS, replay
from .p0_persistence_replay import DATABASE_NAME, ORIGINS, STRIDE_SECONDS, emit, verify_restore


EPISODE_SECONDS = ORIGINS * STRIDE_SECONDS
CONFIG_FIELDS = ('environment', 'center', 'group_m', 'primary', 'alternate', 'lag_seconds')


def episode_cutoffs(first_block, anchor):
    """Use all full episodes before the anchor, keeping missing hours in scope."""
    first_eligible = hour_of(first_block + LAG_SECONDS) + STRIDE_SECONDS
    if anchor % STRIDE_SECONDS or anchor - first_eligible < EPISODE_SECONDS:
        raise ValueError('Expected an hourly anchor with at least one complete earlier episode.')
    count = (anchor - first_eligible) // EPISODE_SECONDS
    return first_eligible, list(range(anchor - (count - 1) * EPISODE_SECONDS,
                                      anchor + 1, EPISODE_SECONDS))


def run_replication(directory, manifest_hash, before):
    verify_restore(directory, manifest_hash)
    uri = (directory / DATABASE_NAME).as_uri() + '?mode=ro&immutable=1'
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        first, last = connection.execute('SELECT min(hour), max(hour) FROM history_hours').fetchone()
    anchor = int(before.timestamp())
    if before.microsecond or first is None or anchor > last:
        raise ValueError('Expected an hourly anchor within a nonempty archive.')
    eligible, cutoffs = episode_cutoffs(first, anchor)
    emit('replication_plan', restore_manifest_sha256=manifest_hash, first_archive_block_epoch=first,
         first_eligible_origin_epoch=eligible, first_origin_epoch=cutoffs[0] - EPISODE_SECONDS,
         episode_cutoffs_epoch=cutoffs, original_first_origin_epoch=anchor, display_timezone=before.isoformat())
    for cutoff in cutoffs:
        replay(directory, manifest_hash, datetime.fromtimestamp(cutoff, before.tzinfo))
    emit('replication_complete', episodes=len(cutoffs))


def parse_episodes(records):
    plan = next(records, {})
    if plan.get('record') != 'replication_plan':
        raise ValueError('Replication plan is missing.')
    eligible, cutoffs = episode_cutoffs(plan['first_archive_block_epoch'], plan['original_first_origin_epoch'])
    if (cutoffs != plan['episode_cutoffs_epoch'] or eligible != plan['first_eligible_origin_epoch']
            or cutoffs[0] - EPISODE_SECONDS != plan['first_origin_epoch']):
        raise ValueError('Replication plan does not describe consecutive eligible episodes.')
    episodes = []
    reference_config = None
    for cutoff in cutoffs:
        header = next(records, {})
        start = cutoff - EPISODE_SECONDS
        if (header.get('record') != 'input'
                or header['restore_manifest_sha256'] != plan['restore_manifest_sha256']
                or header['first_origin_epoch'] != start
                or header['last_origin_epoch'] != cutoff - STRIDE_SECONDS):
            raise ValueError('Episode header does not match the replication plan.')
        config = {field: header[field] for field in CONFIG_FIELDS}
        if reference_config is None:
            reference_config = config
        if config != reference_config or header['lag_seconds'] != LAG_SECONDS:
            raise ValueError('Episode settings or research environment changed.')
        windows = []
        for origin in range(start, cutoff, STRIDE_SECONDS):
            row = next(records, {})
            if (row.get('record') != 'window' or row['origin_epoch'] != origin
                    or row['earlier_epoch'] != origin - LAG_SECONDS):
                raise ValueError('Missing, duplicate, or out-of-order motion window.')
            windows.append(row)
        summary = next(records, {})
        if (summary.get('record') != 'summary' or summary['windows'] != ORIGINS
                or not summary['restore_verified_after_replay']
                or summary['screen_counts'] != Counter(row['screen'] for row in windows)):
            raise ValueError('Episode summary is missing or inconsistent.')
        episodes.append(windows)
    if next(records, {}) != {'record': 'replication_complete', 'episodes': len(cutoffs)} or next(records, None) is not None:
        raise ValueError('Replication is incomplete or contains unexpected records.')
    return plan, episodes


def aggregate(episodes, timezone):
    windows = [row for episode in episodes for row in episode]
    eligible = sum(row['spatial_groups'] for row in windows)
    counts = Counter(row['screen'] for row in windows)
    primary = Counter()
    repeatable_days = set()
    for row in windows:
        estimate = row['variants']['primary']
        if estimate['status'] != 'estimated':
            primary[estimate['status']] += 1
        else:
            magnitude = math.hypot(*estimate['global_ne'])
            primary['zero_shift' if magnitude == 0 else
                    'outside_shift_range' if not 1 <= magnitude <= 4 else 'within_shift_range'] += 1
        if row['screen'] == 'repeatable':
            repeatable_days.add(datetime.fromtimestamp(row['origin_epoch'], timezone).date().isoformat())
    holdout = []
    for index in (0, 1):
        scored = [row['holdout'][index] for row in windows if row['holdout'][index]['n']]
        total = sum(item['n'] for item in scored)
        holdout.append(dict(n=total, eligible=eligible, coverage=total / eligible if eligible else None,
                            mae=math.fsum(item['mae'] * item['n'] for item in scored) / total if total else None,
                            rmse=math.sqrt(math.fsum(item['rmse'] ** 2 * item['n'] for item in scored) / total)
                            if total else None))
    return dict(windows=len(windows), outcomes=counts, primary_outcomes=primary,
                repeatable_days=sorted(repeatable_days), holdout=holdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    run = commands.add_parser('run')
    run.add_argument('--restored-dir', type=Path, required=True)
    run.add_argument('--manifest-sha256', required=True)
    run.add_argument('--before', type=datetime.fromisoformat, required=True,
                     help='First origin of the original motion experiment, with time zone')
    summarize = commands.add_parser('summarize')
    summarize.add_argument('replay_file', type=Path)
    args = parser.parse_args()
    try:
        if args.command == 'run':
            if args.before.tzinfo is None:
                raise ValueError('--before must include a time zone.')
            run_replication(args.restored_dir.resolve(strict=True), args.manifest_sha256, args.before)
        else:
            with args.replay_file.open(encoding='utf-8') as stream:
                plan, episodes = parse_episodes(map(json.loads, stream))
            timezone = datetime.fromisoformat(plan['display_timezone']).tzinfo
            emit('replication_summary', **aggregate(episodes, timezone))
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        parser.exit(1, f'P0 motion replication failed: {error}\n')


if __name__ == '__main__':
    main()
