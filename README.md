# Air Quality Monitor

## Quick Start

1. Open a terminal in the repository root and start the local server.

   ```bash
   python3 app.py
   ```

2. Keep the terminal open and visit [http://127.0.0.1:8765/](http://127.0.0.1:8765/) in your browser.
3. Click a sensor marker to see its PM2.5 reading, or drag the history timeline in the lower-left corner to select an observation time. On a fresh installation, wait for the initial data sync.

Press `Ctrl+C` in the server terminal when finished. During development, use `python3 app.py --dev` to restart the server after saving changes.

## Versions and Local Data

Air Quality Monitor requires Python 3.12 or later. These commands install the [src-layout package](docs/ARCHITECTURE.md) into your Python environment and launch the installed command.

```bash
python3 -m pip install -e .
air-quality-monitor
```

The application reuses an existing `air_quality.sqlite3` in the repository root. A fresh workspace defaults to `var/data/air_quality.sqlite3`. Set `AIR_QUALITY_DB_PATH` to select a different database.

The active application is RC11. The standalone RC13 candidate and its recovery guide are in [releases/rc13/](releases/rc13/README.md). Local backups, restored copies, and acceptance evidence are stored in `var/rc13/`, which Git ignores.

The [maintainer and agent handoff](AGENTS.md) describes the project goals, verification status, and development roadmap.
