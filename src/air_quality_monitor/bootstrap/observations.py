"""Assemble archive queries, historical collectors and weather imports."""

from ..adapters.sources import cwa, taichung, wot
from ..adapters.sqlite import database, environment, grid, history
from ..adapters.sqlite import weather as weather_sqlite
from ..adapters.sqlite import wind as wind_sqlite
from ..application import grid as grid_service
from ..application import (
    history_cache,
    history_ingest,
    history_queries,
    observations,
    weather,
    wind,
)


def database_path():
    return database.DB_PATH


archive = history.HistoryArchive(database.db)
wind_archive = wind_sqlite.WindArchive(database.db)
history_ingestion = history_ingest.HistoryIngestion(
    archive, wot.read_pm_catalog, wot.read_pm_hour, wind.WIND_WAKE.set, database_path,
)
wind_observations = wind.WindObservations(wind_archive, wot.read_wind_catalog, wot.read_wind_hour)

init_history = history_ingestion.init_history
ensure_range = history_ingestion.ensure_range
fetch_catalog = history_ingestion.fetch_catalog
fetch_hour = history_ingestion.fetch_hour
choose_job = history_ingestion.choose_job
history_worker = history_ingestion.history_worker

fetch_wind_catalog = wind_observations.fetch_wind_catalog
fetch_wind_hour = wind_observations.fetch_wind_hour
choose_wind_job = wind_observations.choose_wind_job
wind_worker = wind_observations.wind_worker
wind_snapshot = wind_observations.wind_snapshot
wind_timeline = wind_observations.wind_timeline

history_status_inputs = history_queries.HistoryStatusInputs(
    history.coverage, archive.catalog_fetched, wind_archive.versions,
    database_path, database.archive_disk_bytes,
)


def fetch_official():
    return observations.fetch_official(taichung.read_payload)


def collector(stop, interval, retry):
    observations.collector(stop, interval, retry, refresh=fetch_official)


def history_status(hours=24, selected=None, cache_end=None):
    return history_queries.history_status(hours, selected, cache_end, inputs=history_status_inputs)


def history_search(slot, center, radius, map_all=False, _prepared=None):
    return history_queries.history_search(slot, center, radius, map_all, _prepared,
                                          read_hour=history.local_hour)


def history_cache_hour(hour, center, radius):
    return history_cache.history_cache_hour(hour, center, radius,
                                           read_hour=history.archive_hour, history_search=history_search)


def history_raw_cache_hour(hour):
    return history_cache.history_raw_cache_hour(hour, read_hour=history.archive_hour)


def history_trend(start, end, lat, lon, radius, hardware):
    return history_cache.history_trend(start, end, lat, lon, radius, hardware,
                                       load_blocks=history.trend_blocks)


def grid_snapshot(slot, download=False):
    return grid_service.grid_snapshot(slot, download, load=grid.load,
                                      download_grid=wot.read_grid, save=grid.save)


def weather_live_fetch():
    return weather.weather_live_fetch(read=cwa.read_payload, store=weather_sqlite.weather_live_store)


def weather_live_worker(stop):
    weather.weather_live_worker(stop, fetch=weather_live_fetch)


def weather_live_status():
    return weather.weather_live_status(initialize=weather_sqlite.init_weather_archive,
                                       statistics=weather_sqlite.statistics)


def weather_live_export(base_id, start, end, output, do_import=False):
    return weather.weather_live_export(base_id, start, end, output, do_import,
                                       environment_archive=environment.environment_archive,
                                       weather_live_rows=weather_sqlite.weather_live_rows)
