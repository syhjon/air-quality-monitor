# P1 Installed Recovery

The [multi-file recovery checkpoint](p1-package-recovery.md) proved that
the restored source launcher runs alongside the archived SQLite data. This
drill verifies the installed entry point produced from those same sealed files.

## Reproduction

Use Python 3.12 and a locally retained wheelhouse containing
`setuptools==80.9.0` and `wheel==0.45.1`. The checkpoint log and hash
inventory record the downloaded inputs. The drill creates independent
builder and runtime environments, builds and installs offline, and starts
the installed command with the existing loopback-only fixture.

Run from the repository root against the verified P1 restore and the
corresponding backup. Choose a fresh evidence folder for each run.

```bash
python3 -B -m scripts.p1_wheel_recovery \
  --restored var/research/p1-package-recovery/restored \
  --backup var/research/p1-package-recovery/backup \
  --manifest-sha256 d5bf9c6a0df031a14b6df3e302add535206cc44cd2315f18dff1c7863aec72cb \
  --wheelhouse var/research/p1-installed-recovery/build-wheelhouse \
  --guard var/rc13/evidence/regression/loopback_only \
  --output var/research/p1-installed-recovery
```

The output directory must exist. For a different sealed backup, supply its
independently recorded manifest digest. Save the JSON result, stderr, and
server log with the artifact.

## Acceptance

- **PASS** Built and installed `air_quality_monitor-2.0.0rc11-py3-none-any.whl`
  from commit `37c0b756834fec5b324697bbc95890fbd0bc8a6d`. All 78 package files,
  including the HTML and compatibility fingerprint, matched the restored
  bytes in both the wheel and the installed environment.
- **PASS** The installed `--help` ran from an empty working directory. The
  module loaded from the fresh runtime environment and retained the legacy
  model identity. The server selected the temporary working copy of SQLite,
  served matching HTML and the history worker, returned all 12 frames for
  the sealed historical hour, and exited cleanly. Optional regional and
  prospective acquisition flags were disabled.
- **PASS** The sealed backup and restore were reverified after the drill.
  All 26 tests passed in the research environment.
- **NOT RUN** Separate-device recovery, backup during concurrent writes, and
  RC13 promotion. This checkpoint exercised an isolated local runtime.

Local wheel, build dependencies, logs, and SHA-256 inventory are in
`var/research/p1-installed-recovery/`.
