# Security Policy

## Security Model & Non-Negotiable Invariants

1. **No Filesystem Access for Desktop Clients**: `project_scope.py` enforces strict allowlists (max 16 files, max 8 writable/creatable, 24,000 char ceiling), rejects symlinks, hidden paths, parent traversal (`..`), nested repositories, and sensitive/deployment files, and applies verified patches atomically on the host.
2. **Never Auto-Resend Ambiguous Submissions**: Any failure after input submission (`pressed`, `outcome_unknown`, `adapter_unconfirmed`) is recorded with `0600` permissions and never automatically retried. Recovery is strictly read-only (`DS_READ_<id>`) or explicit stale archival (`doctor.py --fix-stale`).
3. **Loopback-Only Debugging**: Local and remote CDP bridges bind exclusively to `127.0.0.1` and never expose debugging ports to LAN/WAN interfaces.
4. **Sanitized Telemetry**: `telemetry.py` enforces a strict allowlist of metadata keys (`client`, `host`, `state`, `elapsedMs`, `taskHash`) and never writes prompts, replies, drafts, or credentials to `state/events.jsonl`.
5. **No Secret Storage**: The relay does not collect, store, or transmit user credentials or API keys.

## Terms of Service & Responsible Use

This project is an orchestration and reliability toolkit for software already installed on hardware you own. Users are responsible for ensuring their usage complies with each desktop application's Terms of Service and applicable laws.

## Reporting a Vulnerability

Please open a private security advisory on GitHub or contact the maintainers privately rather than posting exploit details in public issues. Include reproduction steps, affected component (`project_scope.py`, `ds_router.py`, `bridge.swift`, or `bridges/win_bridge.mjs`), and impact assessment.
