"""Public names from the single-file application and their current owners."""

import argparse
import csv
import gzip
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import threading
import time
import unicodedata
import urllib.request
import uuid
from collections import Counter, OrderedDict
from contextlib import closing, nullcontext
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit

from . import aq_forecast, aq_schedule as schedule, aq_schedule_sqlite as schedule_sqlite
from .bootstrap import automation as automation_wiring, models as model_wiring, observations as observations_wiring
from .bootstrap import research as research_wiring

from .adapters import commands as adapters_commands
from .adapters.files import environment as adapters_files_environment
from .adapters.files import reports as adapters_files_reports
from .adapters.sources import cwa as adapters_sources_cwa
from .adapters.sources import regional as adapters_sources_regional
from .adapters.sources import taichung as adapters_sources_taichung
from .adapters.sources import wot as adapters_sources_wot
from .adapters.sqlite import database as adapters_sqlite_database
from .adapters.sqlite import environment as adapters_sqlite_environment
from .adapters.sqlite import grid as adapters_sqlite_grid
from .adapters.sqlite import history as adapters_sqlite_history
from .adapters.sqlite import regional as adapters_sqlite_regional
from .adapters.sqlite import registry as adapters_sqlite_registry
from .adapters.sqlite import replay as adapters_sqlite_replay
from .adapters.sqlite import weather as adapters_sqlite_weather
from .adapters.sqlite import wind as adapters_sqlite_wind
from .adapters import web_assets as adapters_web_assets
from .application import archive_audit as application_archive_audit
from .application import automation as application_automation
from .application import backtest_jobs as application_backtest_jobs
from .application import backtests as application_backtests
from .application import deployment as application_deployment
from .application import extended_backtests as application_extended_backtests
from .application import forecast as application_forecast
from .application import fusion_transport as application_fusion_transport
from .application import grid as application_grid
from .application import history_cache as application_history_cache
from .application import history_ingest as application_history_ingest
from .application import history_queries as application_history_queries
from .application import hybrid as application_hybrid
from .application import hybrid_registration as application_hybrid_registration
from .application import observations as application_observations
from .application import regional_compare as application_regional_compare
from .application import regional_fusion as application_regional_fusion
from .application import regional_ingest as application_regional_ingest
from .application import registry as application_registry
from .application import release_audit as application_release_audit
from .application import release_validation as application_release_validation
from .application import reliability as application_reliability
from .application import weather as application_weather
from .application import wind as application_wind
from . import devserver as devserver
from .domain import environment as domain_environment
from .domain import evaluation as domain_evaluation
from .domain import fusion as domain_fusion
from .domain import geo as domain_geo
from .domain import model_protocols as domain_model_protocols
from .domain import observations as domain_observations
from .domain import regional as domain_regional
from .domain import time_slots as domain_time_slots
from . import model_version as model_version
from . import serialization as serialization
from . import settings as settings

OWNER_GROUPS = (
    (adapters_commands, 'env_converter_cli regional_cli release_audit_cli rc9_cli'),
    (adapters_files_environment,
     'ENV_CONVERT_FILE_LIMIT ENV_CONVERT_ROW_LIMIT env_converter_template env_tm2_to_latlon '
     'env_converter_number env_converter_rows env_converter_provenance '
     'convert_environment_manifest'),
    (adapters_files_reports, 'rc8_unzip rc8_json_file'),
    (adapters_sources_cwa, 'CWA_WEATHER_URL CWA_PUBLIC_AUTH weather_live_parse'),
    (adapters_sources_regional,
     'regional_cams_parse regional_geos_parse regional_geos_metadata regional_grib_framing '
     'regional_grib_records regional_wind_rows regional_ifs_ranges'),
    (adapters_sources_taichung, 'API_URL'),
    (adapters_sources_wot, 'WOT_ROOT WOT_CATALOG_URL WIND_CATALOG_URL GRID_URL read_json_url'),
    (adapters_sqlite_database, 'default_db_path DB_PATH db archive_disk_bytes'),
    (adapters_sqlite_environment, 'environment_archive'),
    (adapters_sqlite_grid, 'init_grid'),
    (adapters_sqlite_history, 'HOUR_CACHE HOUR_CACHE_LOCK record_retry local_hour'),
    (adapters_sqlite_regional, 'init_regional_archive regional_batch regional_status fusion_source_rows'),
    (adapters_sqlite_registry, 'init_model_registry save_model_validation registry_read'),
    (adapters_sqlite_replay, 'ReleaseArchive UnifiedArchive'),
    (adapters_sqlite_weather, 'init_weather_archive weather_live_store weather_live_rows'),
    (adapters_sqlite_wind, 'init_wind wind_retry'),
    (adapters_web_assets,
     'HTML_PATH DEV_CHILD DEV_VERSION HISTORY_CACHE_WORKER HTML DEV_SCRIPT page_html'),
    (application_archive_audit,
     'RC8_MAX_BATCHES RC8_MIN_SLOT_COVERAGE rc8_history_audit rc8_redecode_batch '
     'rc8_source_audit'),
    (application_automation,
     'RC11_STATE RC11_LOCK rc11_update init_rc11_jobs rc11_plan rc11_claim rc11_finish '
     'rc11_collect_once rc11_regional_worker rc11_forecast_once rc11_score_once '
     'rc11_forecast_worker rc11_status'),
    (application_backtest_jobs,
     'BACKTEST_LOCK BACKTEST_JOB start_backtest backtest_status cancel_backtest'),
    (application_backtests, 'backtest_snapshot run_backtest run_backtest_comparison'),
    (application_deployment, 'deployed_forecast registry_score'),
    (application_extended_backtests, 'run_grid_backtest validate_environment_backtest run_environment_backtest'),
    (application_forecast,
     'FORECAST_LOCK FORECAST_CACHE FORECAST_CACHE_MAX FORECAST_CACHE_MAX_BYTES '
     'FORECAST_CACHE_BYTES forecast_input_version local_forecast'),
    (application_fusion_transport,
     'RC9_PROTOCOL RC9_MODELS rc9_digest rc9_scope rc9_load_fits rc9_external rc9_origin '
     'rc9_gate rc9_backtest'),
    (application_grid, 'grid_snapshot'),
    (application_history_cache,
     'PRELOAD_LOCK PRELOAD_MAX_POINTS history_cache_hour history_raw_cache_hour TREND_CACHE '
     'TREND_CACHE_LOCK TREND_MAX_HOURS TREND_CACHE_LIMIT trend_hour history_trend'),
    (application_history_ingest,
     'HISTORY_LOCK HISTORY_WAKE HISTORY CATALOG CATALOG_LOCK CATALOG_GENERATION init_history '
     'ensure_range fetch_catalog fetch_hour choose_job history_worker'),
    (application_history_queries,
     'history_status fill_landmark history_metadata history_observation_rows history_search '
     'history_city_landmarks'),
    (application_hybrid,
     'rc10_config rc10_eligible rc10_replay_registered rc10_deployed_result '
     'rc10_verify_ledger'),
    (application_hybrid_registration, 'RC9_ORIGINAL_CODE rc10_canonical rc10_register'),
    (application_observations,
     'LOCK FETCH_LOCK AUTO STATE load now_text fetch_official collector get_status'),
    (application_regional_compare, 'regional_compare'),
    (application_regional_fusion, 'regional_fusion rc8_fusion_replay'),
    (application_regional_ingest, 'regional_http regional_fetch regional_redecode'),
    (application_registry, 'registry_eligible registry_summary registry_change'),
    (application_release_audit,
     'RC8_AUDIT_PROTOCOL rc8_model_replay rc8_ledger_audit release_evidence_audit'),
    (application_release_validation, 'run_release_backtest validate_unified_backtest run_unified_backtest'),
    (application_reliability, 'reliability_metrics reliability_bootstrap registry_reliability'),
    (application_weather,
     'WEATHER_STATUS WEATHER_LOCK weather_live_fetch weather_live_worker weather_live_status '
     'weather_live_export'),
    (application_wind,
     'WIND_WAKE WIND_LOCK WIND_STATUS fetch_wind_catalog fetch_wind_hour choose_wind_job '
     'wind_worker wind_snapshot'),
    (devserver, 'stop_child dev_supervisor'),
    (domain_environment,
     'ENV_MODEL ENV_FEATURES ENV_MAX_BYTES ENV_RIDGE env_time env_num env_text env_position '
     'validate_environment_data EnvironmentInputs EnvironmentalRidge'),
    (domain_evaluation,
     'BACKTEST_LIMIT BACKTEST_INTERVALS BACKTEST_STRATA ErrorMetrics BacktestStrata '
     'backtest_wind_speed validate_backtest validate_backtest_comparison '
     'validate_grid_backtest RC_PROTOCOL RC_THRESHOLDS validate_release_backtest '
     'release_gate UNIFIED_PROTOCOL unified_gate'),
    (domain_fusion,
     'REGIONAL_FUSION_PROTOCOL REGIONAL_FUSION_THRESHOLDS fusion_nearest fusion_vectors '
     'fusion_fit fusion_predictions fusion_scores fusion_gate'),
    (domain_geo,
     'distance_m _COORD_NUM _COORD_SIGNED parse_coordinates DEFAULT_CENTER '
     'DEFAULT_CENTER_COORDS center_has_observation nearest_observed resolve_center search'),
    (domain_model_protocols, 'RC10_PROTOCOL'),
    (domain_observations,
     'timestamp normalize parse_catalog decode_item split_slots inspect_hour parse_wind_hour '
     'wind_mask'),
    (domain_regional,
     'REGIONAL_SOURCES REGIONAL_MAX_BYTES REGIONAL_MAX_ROWS REGIONAL_DEFAULT_BBOX '
     'regional_bbox regional_run regional_targets rc11_config'),
    (domain_time_slots,
     'TAIPEI HOUR STEP WIND_STEP RANGES ARCHIVE_HOURS RECENT_CACHE_HOURS expected_slot '
     'hour_of iso_slot history_job_hours'),
    (model_version, 'APP_MODULES _model_code_sha RC4_CODE_SHA'),
    (serialization, 'registry_json'),
    (settings, 'HOST MAX_BYTES'),
)

OWNERS = {name: module for module, names in OWNER_GROUPS for name in names.split()}
BOUND_EXPORTS = (
    (observations_wiring, "init_history ensure_range fetch_catalog fetch_hour choose_job history_worker "
                          "fetch_official collector fetch_wind_catalog fetch_wind_hour choose_wind_job "
                          "wind_worker wind_snapshot history_status history_search history_cache_hour "
                          "history_raw_cache_hour history_trend grid_snapshot weather_live_fetch "
                          "weather_live_status weather_live_worker weather_live_export"),
    (model_wiring, "forecast_input_version local_forecast registry_summary registry_change deployed_forecast "
                   "registry_score registry_reliability backtest_snapshot run_backtest run_backtest_comparison "
                   "run_grid_backtest validate_environment_backtest run_environment_backtest run_release_backtest "
                   "validate_unified_backtest run_unified_backtest start_backtest rc8_model_replay rc8_ledger_audit "
                   "release_evidence_audit"),
    (automation_wiring, "regional_http regional_fetch regional_redecode regional_cli release_audit_cli "
                        "init_rc11_jobs rc11_claim rc11_finish rc11_collect_once rc11_regional_worker "
                        "rc11_forecast_once rc11_score_once rc11_forecast_worker rc11_status"),
    (research_wiring, "regional_compare regional_fusion rc8_fusion_replay rc9_load_fits rc9_external "
                      "rc9_backtest rc9_cli rc10_replay_registered rc10_deployed_result rc10_verify_ledger rc10_register"),
)
OWNERS.update({name: module for module, names in BOUND_EXPORTS for name in names.split()})
for name in ("FORECAST_DIFFUSIVITIES FORECAST_HORIZONS FORECAST_MODEL GRID_MAX_CELLS "
             "GRID_MODEL GRID_PERIOD SpatialBins WindGrid forecast_model grid_time number wind_vector").split():
    OWNERS[name] = aq_forecast
OWNERS["RC11_RETRY"] = schedule
OWNERS["rc8_unzip"] = serialization
OWNERS["rc8_redecode_batch"] = adapters_sources_regional
OWNERS["rc8_history_audit"] = model_wiring
OWNERS["rc8_source_audit"] = model_wiring
STANDARD_EXPORTS = (
    "argparse csv gzip hashlib json math os re sqlite3 subprocess threading time unicodedata "
    "urllib uuid Counter OrderedDict closing nullcontext datetime timedelta timezone "
    "BaseHTTPRequestHandler ThreadingHTTPServer Path HTTPError parse_qs urlencode urlsplit "
    "schedule schedule_sqlite"
).split()


class LegacyApp(ModuleType):
    """Forward old attributes, including assignments such as an isolated DB_PATH."""

    def __getattr__(self, name):
        if name in OWNERS:
            return getattr(OWNERS[name], name)
        raise AttributeError(f"module {self.__name__!r} has no attribute {name!r}")

    def __setattr__(self, name, value):
        if name in OWNERS:
            setattr(OWNERS[name], name, value)
        else:
            super().__setattr__(name, value)

    def __delattr__(self, name):
        if name in OWNERS:
            delattr(OWNERS[name], name)
        else:
            super().__delattr__(name)

    def __dir__(self):
        return sorted(set(super().__dir__()) | OWNERS.keys())


def install_exports(module):
    module.__class__ = LegacyApp
    module.__dict__.update({name: globals()[name] for name in STANDARD_EXPORTS})
    module.__all__ = sorted({"main", "Handler", *STANDARD_EXPORTS, *OWNERS} -
                            {name for name in OWNERS if name.startswith("_")})
