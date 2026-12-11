# Changelog

## Unreleased

- Split RC11 into domain rules, application workflows, and adapters. The startup composition root injects data access, forecast inputs, and external data acquisition.
- Centralized SQLite queries, leases, and model ledger transactions in persistence modules. Standard backtests and validation snapshots now share the fixed-region sampling rules.
- Preserved the existing launch commands, public function signatures, HTTP interfaces, map, and database behavior. Development mode watches Python files across the package.

## Completed Package Migration

- Moved the RC11 application and its modules into an installable `src/` package and kept the workspace launcher.
- Extracted the map HTML, added a configurable SQLite path, and kept using existing databases.
- Added architecture documentation, the GitHub Actions regression workflow, and `AGENTS.md`.
