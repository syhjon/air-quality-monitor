"""Use an archived wind grid or fetch it when explicitly requested."""

import gzip
import json
import time

from ..aq_forecast import WindGrid, grid_time


def grid_snapshot(slot, download=False, *, load, download_grid, save):
    requested=grid_time(slot)
    row = load(requested)
    if row:
        grid=WindGrid(json.loads(gzip.decompress(row[0])),requested)
        return grid,row[1],False
    if not download: raise ValueError('本機未封存該六小時網格。')
    payload, raw = download_grid(requested)
    grid=WindGrid(payload,requested); fetched=int(time.time())
    save(requested, gzip.compress(raw), fetched)
    return grid,fetched,True
