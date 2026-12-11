"""Compatibility import for the forecast module."""
import sys
from src.air_quality_monitor import aq_forecast

sys.modules[__name__] = aq_forecast
