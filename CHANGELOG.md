# Changelog

All notable changes to this project will be documented in this file.

## [0.1.0] - 2026-12-20

### Changed
- Cold-start a missing Windows client while the desktop is locked. An unavailable or unresponsive renderer can be skipped when the relay has not submitted any input.
- Save verified replies before closing idle clients. Windows cleanup rechecks the process tree, session lock and process start times, then records the outcome. macOS cleanup verifies the native quit dialog when needed.
- Keep verified balance evidence when a later connection or renderer check is inconclusive. Preserve uncertain submissions on SSH failure so they can be checked without sending again.
- Initialize the standalone state directory before opening the dispatch lock. Include the quota parser tests in the standard test command.

### Added
- Unified configuration layer (`config.py`, `config.example.json`) supporting `DS_DESKTOP_*` environment overrides and standalone zero-external-volume operation.
- Host-level SSH exit 255 circuit breaker in `remote_2g.py` for fast fail-over on unreachable secondary hosts while preserving strict `outcome_unknown` no-resend semantics on `send` timeouts.
- Bounded per-host cold-start fallthrough (`MAX_LAUNCHES_PER_HOST = 2`) and remote CDP/adapter transient startup wait in `ds_router.py`.
- Concurrent channel readiness inspection in `status.py` (~3x faster than sequential probing).
- Health diagnostic and safe stale-pending archival CLI (`doctor.py`, `--json`, `--fix-stale`).
- Sanitized structured JSONL telemetry (`telemetry.py`, `0600` permissions, strict allowlist, automatic rotation).
- Windows zero-dependency loopback CDP bridge (`bridges/win_bridge.mjs`).
- Open-source repository scaffolding: `LICENSE` (MIT), `README.md`, `SECURITY.md`, `CONTRIBUTING.md`, `Makefile`, `pyproject.toml`, and GitHub Actions macOS/Linux CI (`.github/workflows/ci.yml`).
- Automated tests for dispatch, receipt verification, cleanup, quota parsing, fault handling and concurrent execution.
