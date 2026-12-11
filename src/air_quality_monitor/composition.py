"""Bind the CLI and HTTP entry points to the production implementations."""

from functools import partial

from . import devserver, runtime
from .adapters import cli, commands, http
from .adapters.sqlite import regional, registry, weather, wind
from .application import backtest_jobs, history_queries
from .application import observations as live_observations
from .bootstrap import automation, models, observations, research

Handler = http.bind_handler(http.HttpOperations(
    backtest_status=backtest_jobs.backtest_status,
    rc11_status=automation.rc11_status,
    regional_status=regional.regional_status,
    weather_live_status=observations.weather_live_status,
    registry_reliability=models.registry_reliability,
    registry_summary=models.registry_summary,
    model_run=models.model_run,
    local_forecast=models.local_forecast,
    wind_snapshot=observations.wind_snapshot,
    wind_timeline=observations.wind_timeline,
    history_city_landmarks=history_queries.history_city_landmarks,
    history_raw_cache_hour=observations.history_raw_cache_hour,
    history_cache_hour=observations.history_cache_hour,
    history_status=observations.history_status,
    history_trend=observations.history_trend,
    history_search=observations.history_search,
    get_status=live_observations.get_status,
    search_observations=live_observations.search_observations,
    deployed_forecast=models.deployed_forecast,
    registry_change=models.registry_change,
    registry_score=models.registry_score,
    start_backtest=models.start_backtest,
    cancel_backtest=backtest_jobs.cancel_backtest,
    ensure_range=observations.ensure_range,
    load=live_observations.load,
    fetch_official=observations.fetch_official,
))


def main():
    workers = runtime.Workers(
        init_history=observations.init_history,
        init_wind=wind.init_wind,
        init_model_registry=registry.init_model_registry,
        init_weather_archive=weather.init_weather_archive,
        init_regional_archive=regional.init_regional_archive,
        history=observations.history_worker,
        collector=observations.collector,
        wind=observations.wind_worker,
        weather=observations.weather_live_worker,
        init_rc11_jobs=automation.init_rc11_jobs,
        regional=automation.rc11_regional_worker,
        prospect=automation.rc11_forecast_worker,
    )
    cli.run_cli(cli.CliOperations(
        rc11_status=automation.rc11_status,
        rc10_register=research.rc10_register,
        rc9_cli=research.rc9_cli,
        regional_cli=automation.regional_cli,
        release_audit_cli=automation.release_audit_cli,
        env_converter_cli=commands.env_converter_cli,
        weather_live_export=observations.weather_live_export,
        dev_supervisor=devserver.dev_supervisor,
        serve=partial(runtime.serve, handler=Handler, workers=workers),
    ))
