"""Current observation updates and background collection."""

import threading
from datetime import datetime, timedelta

from ..domain.geo import search
from ..domain.observations import normalize
from ..domain.time_slots import TAIPEI

LOCK = threading.Lock()


FETCH_LOCK = threading.Lock()


AUTO = {'phase': 'starting', 'last_attempt': '', 'last_success': '', 'next_attempt': '',
        'error': '', 'interval': 600, 'retry': 60, 'attempts': 0, 'successes': 0}


STATE = {'rows': [], 'source': '', 'loaded_at': '', 'skipped': 0, 'duplicates': 0, 'raw_count': 0, 'revision': 0}


def load(payload, source):
    rows, skipped, duplicates = normalize(payload)
    state = {'rows': rows, 'source': source, 'loaded_at': datetime.now(TAIPEI).isoformat(timespec='seconds'),
             'skipped': skipped, 'duplicates': duplicates, 'raw_count': len(payload)}
    with LOCK:
        state['revision'] = STATE['revision'] + 1
        STATE.update(state)
    return state


def now_text():
    return datetime.now(TAIPEI).isoformat(timespec='seconds')


def fetch_official(read_payload):
    # Exactly one upstream request at a time, including optional manual refresh.
    with FETCH_LOCK:
        with LOCK:
            AUTO.update(phase='fetching', last_attempt=now_text(), next_attempt='', error='')
            AUTO['attempts'] += 1
        print(f"[自動擷取] {now_text()} 開始請求官方 API", flush=True)
        try:
            state = load(read_payload(), '臺中市政府官方 API')
        except Exception as exc:
            with LOCK:
                AUTO.update(phase='error', error=str(exc), next_attempt=(datetime.now(TAIPEI)+timedelta(seconds=AUTO['retry'])).isoformat(timespec='seconds'))
            print(f"[自動擷取失敗] {exc}", flush=True)
            raise
        with LOCK:
            AUTO.update(phase='ready', last_success=state['loaded_at'], error='', next_attempt=(datetime.now(TAIPEI)+timedelta(seconds=AUTO['interval'])).isoformat(timespec='seconds'))
            AUTO['successes'] += 1
        print(f"[自動擷取成功] {len(state['rows'])} 台裝置；觀測時間 {max(r['time'] for r in state['rows'])}", flush=True)
        return state


def collector(stop, interval, retry, *, refresh):
    while not stop.is_set():
        try:
            refresh()
            delay = interval
        except Exception:
            delay = retry
        stop.wait(delay)


def get_status():
    with LOCK:
        return dict(AUTO, total=len(STATE['rows']), revision=STATE['revision'],
                    source=STATE['source'], loaded_at=STATE['loaded_at'],
                    latest_observation=max((r['time'] for r in STATE['rows']), default=''))


def search_observations(center, radius, map_all):
    with LOCK:
        state = dict(STATE)
    return search(state, center, radius, map_all=map_all)


def city_revision():
    with LOCK:
        return STATE['revision']


def official_catalog():
    with LOCK:
        rows = list(STATE['rows']) if STATE['source'] == '臺中市政府官方 API' else []
        return rows, STATE['revision']


def configure_collection(interval, retry):
    with LOCK:
        AUTO.update(interval=interval, retry=retry)
