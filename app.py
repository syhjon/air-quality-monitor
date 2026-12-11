#!/usr/bin/env python3
"""Compatibility entry point for source checkouts."""
import sys

from src.air_quality_monitor import app

if __name__ == '__main__':
    app.main()
else:
    sys.modules[__name__] = app
