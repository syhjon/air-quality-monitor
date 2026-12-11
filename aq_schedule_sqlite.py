"""Compatibility import for the scheduler's SQLite adapter."""
import sys
from src.air_quality_monitor import aq_schedule_sqlite

sys.modules[__name__] = aq_schedule_sqlite
