"""Assemble regional acquisition and the background scheduler."""

import time

from ..adapters import commands
from ..adapters.sources import regional as sources
from ..adapters.sqlite import database, regional, scheduling
from ..application import automation, regional_ingest, registry
from ..domain.regional import REGIONAL_SOURCES
from .models import (
    deployed_forecast,
    model_store,
    registry_score,
    release_evidence_audit,
)
from .observations import database_path
from .research import regional_compare, regional_fusion

region = regional_ingest.RegionalIngestion(regional.RegionalArchive(), sources.request_regional,
                                           sources.download_samples, sources.decode_saved)
regional_http = region.regional_http
regional_fetch = region.regional_fetch
regional_redecode = region.regional_redecode

scheduler = automation.Automation(
    scheduling.ScheduleJobs(database.db, database_path, REGIONAL_SOURCES, lambda: time.time()),
    scheduling.PredictionSchedule(database.db, model_store.snapshot),
    regional_fetch, deployed_forecast, registry_score, registry.registry_eligible,
)
init_rc11_jobs = scheduler.init_rc11_jobs
rc11_claim = scheduler.rc11_claim
rc11_finish = scheduler.rc11_finish
rc11_collect_once = scheduler.rc11_collect_once
rc11_regional_worker = scheduler.rc11_regional_worker
rc11_forecast_once = scheduler.rc11_forecast_once
rc11_score_once = scheduler.rc11_score_once
rc11_forecast_worker = scheduler.rc11_forecast_worker
rc11_status = scheduler.rc11_status


def regional_cli(args):
    return commands.regional_cli(args, regional_fetch=regional_fetch, regional_redecode=regional_redecode,
                                 regional_compare=regional_compare, regional_fusion=regional_fusion)


def release_audit_cli(args):
    return commands.release_audit_cli(args, release_evidence_audit=release_evidence_audit)
