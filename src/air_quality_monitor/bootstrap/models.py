"""Assemble model use cases with the observation and registry implementations."""

from functools import partial

from ..adapters.sources import regional as regional_sources
from ..adapters.sqlite import audit, database, environment, grid, history, replay
from ..adapters.sqlite import registry as registry_sqlite
from ..application import (
    archive_audit,
    backtest_jobs,
    backtests,
    deployment,
    extended_backtests,
    forecast,
    history_ingest,
    observations,
    registry,
    release_audit,
    release_validation,
    reliability,
)
from ..domain import evaluation
from .observations import grid_snapshot, history_search, wind_snapshot
from .research import (
    rc8_fusion_replay,
    rc10_deployed_result,
    rc10_replay_registered,
    rc10_verify_ledger,
)


def forecast_input_version(slot):
    return forecast.forecast_input_version(
        slot, load_versions=history.forecast_versions,
        catalog_version=history_ingest.catalog_version, city_revision=observations.city_revision,
    )


forecast_inputs = forecast.ForecastInputs(forecast_input_version, history_search, wind_snapshot)


def local_forecast(slot, center, radius, minutes, diffusivity, assumption):
    return forecast.local_forecast(slot, center, radius, minutes, diffusivity, assumption,
                                   inputs=forecast_inputs)


model_store = registry_sqlite.ModelRegistry(database.db, registry_sqlite.init_model_registry,
                                            rc10_deployed_result)


def registry_summary():
    return registry.registry_summary(store=model_store)


def registry_change(q):
    return registry.registry_change(q, store=model_store)


def model_run(ident):
    return registry.model_run(ident, store=model_store)


def deployed_forecast(slot, center, radius, minutes, assumption, scheduled_id=None):
    return deployment.deployed_forecast(slot, center, radius, minutes, assumption, scheduled_id,
                                        store=model_store, history_search=history_search)


def registry_score(q):
    return deployment.registry_score(q, store=model_store)


def registry_reliability(ident, now=None, audit_conn=None):
    return reliability.registry_reliability(ident, now, audit_conn,
                                            initialize=registry_sqlite.init_model_registry,
                                            read_scores=registry_sqlite.read_reliability_scores)


backtest_inputs = backtests.BacktestInputs(history_ingest.catalog_snapshot, history.local_hour,
                                          wind_snapshot)


def backtest_snapshot(slot, lat, lon, radius, catalog, all_points=False):
    return backtests.backtest_snapshot(slot, lat, lon, radius, catalog, all_points,
                                       read_hour=history.local_hour)


def run_backtest(config, cancel, progress):
    return backtests.run_backtest(config, cancel, progress, inputs=backtest_inputs)


def run_backtest_comparison(config, cancel, progress):
    return backtests.run_backtest_comparison(config, cancel, progress, inputs=backtest_inputs)


def run_grid_backtest(config, cancel, progress):
    return extended_backtests.run_grid_backtest(config, cancel, progress, inputs=backtest_inputs,
                                                init_grid=grid.init_grid, grid_snapshot=grid_snapshot)


def validate_environment_backtest(q):
    return extended_backtests.validate_environment_backtest(q, environment_archive=environment.environment_archive)


def run_environment_backtest(config, cancel, progress):
    return extended_backtests.run_environment_backtest(config, cancel, progress, inputs=backtest_inputs,
                                                       environment_archive=environment.environment_archive)


def run_release_backtest(config, cancel, progress):
    return release_validation.run_release_backtest(config, cancel, progress, open_archive=replay.open_archive)


def validate_unified_backtest(q):
    return release_validation.validate_unified_backtest(q, environment_archive=environment.environment_archive)


def run_unified_backtest(config, cancel, progress, audit_conn=None):
    return release_validation.run_unified_backtest(config, cancel, progress, audit_conn,
                                                   open_archive=replay.open_archive)


BACKTEST_MODES = (
    backtest_jobs.BacktestMode('unified_validation', validate_unified_backtest, run_unified_backtest),
    backtest_jobs.BacktestMode('release_validation', evaluation.validate_release_backtest, run_release_backtest),
    backtest_jobs.BacktestMode('environment_comparison', validate_environment_backtest, run_environment_backtest),
    backtest_jobs.BacktestMode('grid_comparison', evaluation.validate_grid_backtest, run_grid_backtest),
    backtest_jobs.BacktestMode('comparison', evaluation.validate_backtest_comparison, run_backtest_comparison),
)
DEFAULT_BACKTEST = backtest_jobs.BacktestMode(None, evaluation.validate_backtest, run_backtest)


def start_backtest(q):
    return backtest_jobs.start_backtest(q, modes=BACKTEST_MODES, default=DEFAULT_BACKTEST,
                                       save_model_validation=registry_sqlite.save_model_validation)


def audit_model(reads, tables, ident, start, end):
    def unified(snapshot, config, cancel, progress):
        return run_unified_backtest(config, cancel, progress, audit_conn=snapshot.connection)

    return release_audit.rc8_model_replay(
        reads, tables, ident, start, end, run_unified_backtest=unified,
        rc10_replay_registered=lambda snapshot, result: rc10_replay_registered(snapshot.connection, result),
    )


def audit_ledger(reads, tables, ident, now):
    return release_audit.rc8_ledger_audit(
        reads, tables, ident, now,
        registry_reliability=lambda snapshot, run_id, clock: registry_reliability(run_id, clock, snapshot.connection),
        rc10_verify_ledger=lambda snapshot, *args: rc10_verify_ledger(snapshot.connection, *args),
    )


def rc8_model_replay(conn, tables, ident, start, end):
    return audit_model(audit.AuditReads(conn), tables, ident, start, end)


def rc8_ledger_audit(conn, tables, ident, now):
    return audit_ledger(audit.AuditReads(conn), tables, ident, now)


audit_source = partial(
    archive_audit.rc8_source_audit,
    redecode=regional_sources.rc8_redecode_batch, ifs_ranges=regional_sources.regional_ifs_ranges,
)


def audit_fusion(reads, path, kind, start, end):
    return rc8_fusion_replay(reads.connection, path, kind, start, end)


def release_evidence_audit(path, start, end, pm_report=None, wind_report=None, model_id=None):
    return release_audit.release_evidence_audit(path, start, end, pm_report, wind_report, model_id,
                                                open_archive=audit.open_audit,
                                                rc8_history_audit=archive_audit.rc8_history_audit,
                                                rc8_source_audit=audit_source,
                                                rc8_model_replay=audit_model,
                                                rc8_ledger_audit=audit_ledger,
                                                rc8_fusion_replay=audit_fusion)


def rc8_history_audit(conn, tables, start, end, kind):
    return archive_audit.rc8_history_audit(audit.AuditReads(conn), tables, start, end, kind)


def rc8_source_audit(conn, tables, start, end, source):
    return audit_source(audit.AuditReads(conn), tables, start, end, source)
