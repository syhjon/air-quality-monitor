"""Compatibility import for the scheduler module."""
import sys
from src.air_quality_monitor import aq_schedule

sys.modules[__name__] = aq_schedule
