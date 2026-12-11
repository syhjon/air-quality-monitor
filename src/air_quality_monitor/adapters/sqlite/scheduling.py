"""Bind the regional job store and prediction ledger to SQLite."""

from contextlib import closing

from ... import aq_schedule_sqlite
from ...serialization import registry_json


class ScheduleJobs:
    def __init__(self, connect, path, sources, clock):
        self.connect = connect
        self.path = path
        self.sources = sources
        self.clock = clock

    def initialize(self):
        aq_schedule_sqlite.initialize(self.connect)

    def claim(self, job, now):
        return aq_schedule_sqlite.claim(self.connect, job, now, registry_json)

    def finish(self, job_id, count, state, retry, now, message, attempt_id):
        return aq_schedule_sqlite.finish(self.connect, job_id, count, state, retry, now,
                                         message, attempt_id)

    def status(self):
        return aq_schedule_sqlite.status(self.path(), self.sources, self.clock)


class PredictionSchedule:
    def __init__(self, connect, snapshot):
        self.connect = connect
        self.snapshot = snapshot

    def scorable_runs(self, end):
        with closing(self.connect()) as connection:
            return [row[0] for row in connection.execute(
                'SELECT DISTINCT run_id FROM model_prediction_ledger '
                'WHERE scored IS NULL AND target<=? ORDER BY run_id', (end,)
            )]
