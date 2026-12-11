"""Assemble regional analysis and replay over a consistent SQLite snapshot."""

from contextlib import closing
from functools import partial

from ..adapters import commands
from ..adapters.files.reports import rc8_json_file
from ..adapters.sqlite import database, regional, replay
from ..adapters.sqlite.registry import registry_read, save_model_validation
from ..application import fusion_transport, hybrid, hybrid_registration
from ..application import regional_compare as comparison
from ..application import regional_fusion as fusion


def regional_compare(kind, valid, bbox, spacing, asof=None, tolerance=0, km=60, wind_assumption=False):
    return comparison.regional_compare(
        kind, valid, bbox, spacing, asof, tolerance, km, wind_assumption,
        initialize=regional.init_regional_archive, open_archive=replay.regional_snapshot,
    )


def regional_fusion(kind, start, end, bbox, spacing, stride=60, lead=60, tolerance=0, km=60,
                    reference_km=5, wind_assumption=False, allow_unknown=False, retrospective=False,
                    audit_conn=None):
    return fusion.regional_fusion(
        kind, start, end, bbox, spacing, stride, lead, tolerance, km, reference_km,
        wind_assumption, allow_unknown, retrospective, audit_conn,
        initialize=regional.init_regional_archive, open_archive=replay.regional_snapshot,
    )


def rc8_fusion_replay(conn, path, kind, start, end):
    return fusion.rc8_fusion_replay(conn, path, kind, start, end,
                                    read_report=rc8_json_file, regional_fusion=regional_fusion)


def rc9_load_fits(conn, pm_path, wind_path, minutes, lat, lon, radius):
    return fusion_transport.rc9_load_fits(
        conn, pm_path, wind_path, minutes, lat, lon, radius,
        read_report=rc8_json_file, replay_fusion=rc8_fusion_replay,
    )


def rc9_external(conn, kind, valid, cut, fit, targets):
    return fusion_transport.rc9_external(partial(regional.fusion_source_rows, conn),
                                         kind, valid, cut, fit, targets)


def rc9_backtest(conn, fits, earliest, config):
    return fusion_transport.rc9_backtest(conn, fits, earliest, config, archive_factory=replay.ReleaseArchive)


def rc10_replay_registered(conn, r):
    return hybrid.rc10_replay_registered(conn, r, rc9_backtest=rc9_backtest)


def rc10_deployed_result(conn, r, slot, c, issued=None):
    return hybrid.rc10_deployed_result(conn, r, slot, c, issued, archive_factory=replay.ReleaseArchive)


def rc10_verify_ledger(conn, r, slot, issued, p):
    hybrid.rc10_verify_ledger(conn, r, slot, issued, p, rc10_deployed_result=rc10_deployed_result)


def rc10_register(model_path, pm_path, wind_path):
    def read_model(ident):
        with closing(database.db()) as conn:
            return registry_read(conn, ident)

    return hybrid_registration.rc10_register(
        model_path, pm_path, wind_path, read_report=rc8_json_file, database_path=database.DB_PATH,
        open_readonly=database.open_readonly, rc9_load_fits=rc9_load_fits, rc9_backtest=rc9_backtest,
        save_model_validation=save_model_validation, read_model=read_model,
    )


def rc9_cli(args):
    return commands.rc9_cli(args, rc9_load_fits=rc9_load_fits, rc9_backtest=rc9_backtest)
