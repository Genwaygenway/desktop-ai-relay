#!/usr/bin/env python3
"""Health diagnostics, stale-pending auditor, and sanitized support bundle exporter.

Usage:
  python3 -B doctor.py                 # Human-readable health report
  python3 -B doctor.py --json          # Structured JSON report (sanitized)
  python3 -B doctor.py --fix-stale     # Safely archive expired pending records (never resends)
"""

import argparse
import fcntl
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import config as cfg
import ds_router as router
import telemetry


def _check_binary(name):
    path = shutil.which(name)
    return {"available": bool(path), "path": path or None}


def _detect_local_mac_clients():
    if platform.system() != "Darwin":
        return {}
    bundle_to_key = {bundle: key for key, bundle in router.BUNDLES.items()}
    found = {key: False for key in router.BUNDLES}
    apps_dir = Path("/Applications")
    if not apps_dir.is_dir():
        return found
    for app in apps_dir.glob("*.app"):
        plist = app / "Contents" / "Info.plist"
        if not plist.is_file():
            continue
        try:
            proc = subprocess.run(
                ["/usr/bin/defaults", "read", str(plist), "CFBundleIdentifier"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            bid = proc.stdout.strip()
            if bid in bundle_to_key:
                found[bundle_to_key[bid]] = True
        except (OSError, subprocess.SubprocessError):
            continue
    return found


def _lock_held(path):
    if not path.exists():
        return False
    try:
        with path.open("rb") as fp:
            fcntl.flock(fp, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return False
    except BlockingIOError:
        return True
    except OSError:
        return False


def find_stale_pending(state_dir, studio_state_dir, max_age_hours=None, now=None):
    """Find pending records older than max_age_hours whose client lock is not currently held."""
    cutoff_sec = (max_age_hours if max_age_hours is not None else cfg.stale_pressed_hours()) * 3600.0
    now = time.time() if now is None else now
    stale = []
    for path in sorted(Path(state_dir).glob("task-*.json")):
        rec = router.read_json_safe(path)
        if not rec or rec.get("state") not in router.PENDING:
            continue
        at = rec.get("at", 0)
        age = max(0.0, now - at) if isinstance(at, (int, float)) and at > 0 else cutoff_sec + 1
        key = rec.get("key")
        lock_held = bool(key) and _lock_held(Path(studio_state_dir) / f"client-{key}.lock")
        if age >= cutoff_sec and not lock_held:
            stale.append(
                {
                    "file": path.name,
                    "path": str(path),
                    "client": key,
                    "state": rec.get("state"),
                    "ageHours": round(age / 3600.0, 2),
                }
            )
    return stale


def archive_stale_pending(state_dir, studio_state_dir, max_age_hours=None, now=None):
    """Transition expired pending records to expired_unconfirmed without ever resending."""
    now = time.time() if now is None else now
    stale = find_stale_pending(state_dir, studio_state_dir, max_age_hours=max_age_hours, now=now)
    archived = []
    for item in stale:
        path = Path(item["path"])
        rec = router.read_json_safe(path)
        if not rec or rec.get("state") not in router.PENDING:
            continue
        rec["state"] = "expired_unconfirmed"
        rec["expiredAt"] = now
        rec["expiredReason"] = "doctor_stale_archive"
        router.write_record(path, rec)
        telemetry.emit(
            "stale_pending_archived",
            state_dir=state_dir,
            client=item["client"],
            state="expired_unconfirmed",
            reason=f"age_{item['ageHours']}h",
        )
        archived.append({"file": item["file"], "client": item["client"], "ageHours": item["ageHours"]})
    return archived


def run_doctor(*, fix_stale=False, max_age_hours=None, state_dir=None, studio_dir=None):
    state_dir = Path(state_dir) if state_dir is not None else BASE / "state"
    studio_dir = Path(studio_dir) if studio_dir is not None else cfg.studio_dir()
    studio_state = studio_dir / "state"

    checks = {
        "platform": platform.system(),
        "python": platform.python_version(),
        "binaries": {
            "python3": _check_binary("python3"),
            "swiftc": _check_binary("swiftc"),
            "ssh": _check_binary("ssh"),
            "node": _check_binary("node"),
        },
        "bridgeBinary": (BASE / "bridge").is_file() and os.access(BASE / "bridge", os.X_OK),
        "configFilePresent": (BASE / "config.json").is_file(),
        "standaloneMode": studio_dir == (BASE / "state" / "standalone-studio"),
        "studioDirExists": studio_dir.exists(),
        "quotaLogDirExists": cfg.quota_log_dir().exists(),
        "remoteConfigured": bool(cfg.remote_host()),
        "remoteBreakerSec": cfg.remote_breaker_sec(),
        "installedLocalClients": _detect_local_mac_clients(),
    }

    bridge_marker_ok = None
    if checks["bridgeBinary"] and platform.system() == "Darwin":
        try:
            proc = subprocess.run(
                [str(BASE / "bridge"), "--test-reply-markers"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            bridge_marker_ok = proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            bridge_marker_ok = False
    checks["bridgeMarkerSelfTest"] = bridge_marker_ok

    stale = find_stale_pending(state_dir, studio_state, max_age_hours=max_age_hours)
    archived = []
    if fix_stale and stale:
        archived = archive_stale_pending(state_dir, studio_state, max_age_hours=max_age_hours)
        stale = find_stale_pending(state_dir, studio_state, max_age_hours=max_age_hours)

    active_locks = [
        key for key in router.ORDER if _lock_held(studio_state / f"client-{key}.lock")
    ]
    recent_events = telemetry.read_recent(state_dir=state_dir, limit=20)

    issues = []
    if platform.system() == "Darwin" and not checks["bridgeBinary"]:
        issues.append("Compiled Swift bridge missing. Run `make build`.")
    if bridge_marker_ok is False:
        issues.append("Bridge reply-marker self-test failed.")
    if not checks["standaloneMode"] and not checks["studioDirExists"]:
        issues.append("Configured studio_dir does not exist.")
    if stale:
        issues.append(f"{len(stale)} stale pending record(s) blocking channels. Run `doctor.py --fix-stale`.")

    return {
        "ok": len(issues) == 0,
        "issues": issues,
        "checks": checks,
        "activeLocks": active_locks,
        "stalePending": [{k: v for k, v in item.items() if k != "path"} for item in stale],
        "archived": archived,
        "recentTelemetryCount": len(recent_events),
    }


def main():
    parser = argparse.ArgumentParser(description="Health check & stale-lock recovery for desktop-ds relay.")
    parser.add_argument("--json", action="store_true", help="Output sanitized JSON report")
    parser.add_argument("--fix-stale", action="store_true", help="Archive expired pending records safely")
    parser.add_argument("--max-age-hours", type=float, default=None, help="Stale pending age threshold in hours")
    args = parser.parse_args()

    report = run_doctor(fix_stale=args.fix_stale, max_age_hours=args.max_age_hours)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "HEALTHY" if report["ok"] else "ISSUES FOUND"
        print(f"Desktop DS Doctor: {status}")
        print(f"  Platform: {report['checks']['platform']} | Python {report['checks']['python']}")
        print(f"  Bridge binary: {report['checks']['bridgeBinary']} (self-test={report['checks']['bridgeMarkerSelfTest']})")
        print(f"  Remote host configured: {report['checks']['remoteConfigured']}")
        installed = [k for k, v in report["checks"].get("installedLocalClients", {}).items() if v]
        if report["checks"]["platform"] == "Darwin":
            print(f"  Installed local clients ({len(installed)}/{len(router.BUNDLES)}): {', '.join(installed) or 'none'}")
        print(f"  Active locks: {report['activeLocks'] or 'none'}")
        print(f"  Stale pending: {len(report['stalePending'])}")
        if report["archived"]:
            print(f"  Archived stale records: {len(report['archived'])}")
        for issue in report["issues"]:
            print(f"  [!] {issue}")
    sys.exit(0 if report["ok"] else 1)


if __name__ == "__main__":
    main()
