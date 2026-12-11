"""Taiwan time and observation slot rules."""

import time
from datetime import datetime, timedelta, timezone

TAIPEI = timezone(timedelta(hours=8))


HOUR = 3600


STEP = 300


RANGES = (24, 72, 168, 720)


# V1.9.7.2: archival retention target is independent of the UI window.
ARCHIVE_HOURS = max(RANGES)


RECENT_CACHE_HOURS = 72


def expected_slot(now=None):
    # Upstream publication delay: do not request future slots; show actual available slots separately.
    now = time.time() if now is None else now
    return (int(now)//STEP-1)*STEP


def hour_of(slot):
    return int(slot)//HOUR*HOUR


def iso_slot(slot):
    return datetime.fromtimestamp(slot, TAIPEI).isoformat(timespec='seconds')


def history_job_hours(floor, endhour):
    # Finish nearest history first (72h, then 7d, then remaining archive).
    recent=max(floor,endhour-RECENT_CACHE_HOURS*HOUR)
    week=max(floor,endhour-168*HOUR)
    yield from range(endhour,recent-1,-HOUR)
    yield from range(recent-HOUR,week-1,-HOUR)
    yield from range(week-HOUR,floor-1,-HOUR)


WIND_STEP = 600
