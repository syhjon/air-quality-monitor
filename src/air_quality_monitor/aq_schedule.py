"""Scheduling rules for regional observation collection."""

from datetime import datetime, timezone
import hashlib


RC11_RETRY = (900, 1800, 3600)
LEASE_SECONDS = 1800
MAX_ATTEMPTS = 4


def plan(now, config, encode):
    # UTC cycles; conservative initial delays are not assertions of availability.
    now = int(now)
    jobs = []
    for source in config['sources']:
        if source == 'cams':
            cycles = [(now // 3600 * 3600, None, 6, 0)]
        elif source == 'geos':
            run = (now - 10 * 3600 - 9 * 3600) // 86400 * 86400 + 9 * 3600
            cycles = [(run, run, 72, 0)]
        else:
            run = (now - 6 * 3600) // 21600 * 21600
            # Retain lead coverage into the following cycle; no backlog replay.
            cycles = [(run, run, 1, h) for h in (6, 9, 12, 15, 18)
                      if run + h * 3600 >= now - 1800]
        for cycle, run, hours, step in cycles:
            run_text = datetime.fromtimestamp(run, timezone.utc).isoformat() if run is not None else None
            args = dict(bbox=config['bbox'], spacing=config['spacing'], hours=hours,
                        run_text=run_text, step=step, noncommercial=config['noncommercial'])
            key = hashlib.sha256(encode(['rc11-v1', source, cycle, args])).hexdigest()
            jobs.append(dict(id=key, source=source, cycle=cycle, args=args))
    # Interleave sources so one series of wind steps cannot delay other sources.
    order = {source: index for index, source in enumerate(config['sources'])}
    return sorted(jobs, key=lambda job: (
        job['args']['step'] if job['source'] in ('gfs', 'ifs') else 0,
        order[job['source']],
    ))


def claim_transition(row, now):
    if row is None:
        return 'running', 1
    status, attempts, retry_at = row
    if status in ('normalized', 'exhausted', 'decoder_required') or retry_at > now:
        return None
    if attempts >= MAX_ATTEMPTS:
        return 'exhausted', attempts
    return 'running', attempts + 1


def completion(result, count, now, delays):
    status = result.get('status', 'failed')
    message = str(result.get('message', ''))[:1000]
    if status == 'normalized':
        state = 'normalized'
    elif status == 'raw_only' and 'ecCodes' in message:
        state = 'decoder_required'
    else:
        state = 'exhausted' if count >= MAX_ATTEMPTS else 'retry'
    retry = now + delays[min(count - 1, 2)] if state == 'retry' else 0
    return state, retry, message
