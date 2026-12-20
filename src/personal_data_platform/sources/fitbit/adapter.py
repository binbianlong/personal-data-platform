"""Fitbit source contract; data is re-acquired from the API, so there is no Raw to reload."""

from __future__ import annotations

from personal_data_platform.sources.contracts import Commands, DailyResult, DailyRun


class FitbitSource:
    source_id = "fitbit"
    stream = "health"
    dbt_selector = "tag:fitbit"
    # The daily repair itself reads and writes the base tables.
    required_relations: tuple[str, ...] = ()

    def add_command(self, commands: Commands) -> None:
        from .cli import configure

        configure(commands.add_parser("fitbit", help="receive and synchronize Fitbit health data"))

    def run_daily(self, run: DailyRun) -> DailyResult:
        from .runtime import run_daily

        return run_daily(run)
