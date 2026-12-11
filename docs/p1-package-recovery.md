# P1 Multi-file Package Recovery

This drill pairs a verified P0 SQLite restore with an explicit committed RC11
application tree. The RC13 preservation tool archives a Git ZIP in its
content-addressed report slot and seals the ZIP, launcher, and consistent
SQLite copy in one manifest. The ZIP contains the root launch and compatibility
modules, package and web assets, README, packaging metadata, and model
compatibility fingerprint. Its Git archive comment records the commit.

During restore, the wrapper checks the trusted RC13 manifest SHA-256 and SQLite
integrity, verifies the sealed ZIP, and copies the database into a fresh
staging directory. It then publishes the reconstructed application using
RC13's atomic no-overwrite operation. Verification also requires the archived
launcher to match the separately sealed launcher.

## Reproduction

Run these commands from a checkout with the RC13 candidate and the verified
P0 restore available. Choose new destination directories and create their
parent first. Preserve the output manifest digest separately from the backup
and substitute that trusted value in the restore command. Set
`RECOVERY_MANIFEST_SHA256` to this digest before running the verify and restore
commands.

```bash
python3 -B -m scripts.p1_package_recovery backup \
  --restored-dir var/rc13/restores/p0_restore \
  --p0-manifest-sha256 ce6511d53c230b5d19f9eb8da5bc48c95bbbe95e96020c1e3d19335e25db83f5 \
  --revision 37c0b756834fec5b324697bbc95890fbd0bc8a6d \
  --to var/rc13/backups/p1-package

python3 -B releases/rc13/app.py \
  --rc13-verify var/rc13/backups/p1-package \
  --rc13-expect-sha "$RECOVERY_MANIFEST_SHA256"

python3 -B -m scripts.p1_package_recovery restore \
  --backup var/rc13/backups/p1-package \
  --manifest-sha256 "$RECOVERY_MANIFEST_SHA256" \
  --to var/rc13/restores/p1-package
```

Run the launcher from a separate writable copy of the verified restore.
Normal startup starts acquisition workers. For an offline drill, load the
existing loopback-only fixture and isolate the copy from production database
configuration before launching.

## Acceptance

- **PASS** All 84 restored application files matched the selected commit.
  The SQLite quick check, integrity check, schema, and table content
  hashes matched the verified source across all 13 tables and 13,551 rows.
- **PASS** The restored root launcher served byte-identical HTML, the history
  worker, and 12 frames for a sealed historical hour through localhost.
  The recovered application selected the correct local database and retained
  the legacy model fingerprint. The restore's files matched their original
  hashes after the drill.
- **PASS** A wrong digest and an existing destination both prevented
  publication. Tests also exercised archive path, symlink, and required-file
  validation. The isolated research environment passed all 26 tests.
- **FAIL, corrected in the fixture** The first smoke-test invocation used port
  0. RC11 requires an explicit port in the range 1–65535. The repeated smoke
  test used a reserved loopback port and exited cleanly.
- **NOT RUN** Separate-device recovery, installed wheel launch, a live
  production backup during concurrent writes, and an RC13 promotion.

The drill evidence is in `var/research/p1-package-recovery/`. This stage used
the committed package and the preserved P0 database on the local device.
