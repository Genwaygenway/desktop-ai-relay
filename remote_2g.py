"""SSH ControlMaster transport with circuit breaker for remote Windows desktop clients."""

import json
import os
import subprocess
import threading
import time
from pathlib import Path

import config as cfg
import telemetry

HOST = cfg.remote_host()
REMOTE_SCRIPT = cfg.remote_script()
BREAKER_SEC = cfg.remote_breaker_sec()
REMOTE_KEYS = ("raccoon", "lingxi", "officeace", "codearts", "minimax")

_BREAKER_LOCK = threading.Lock()
_BREAKER_UNTIL = 0.0


def reset_breaker():
    global _BREAKER_UNTIL
    with _BREAKER_LOCK:
        _BREAKER_UNTIL = 0.0


def _breaker_open():
    with _BREAKER_LOCK:
        return time.monotonic() < _BREAKER_UNTIL


def _trip_breaker():
    global _BREAKER_UNTIL
    with _BREAKER_LOCK:
        _BREAKER_UNTIL = time.monotonic() + BREAKER_SEC


def _control_path():
    # Keep Unix domain socket path well under macOS 104-byte SUN_LEN limit.
    sock_dir = Path("/tmp") / f"t3-ds-{os.getuid()}"
    sock_dir.mkdir(mode=0o700, exist_ok=True)
    safe_host = "".join(c if c.isalnum() or c in "-_." else "_" for c in (HOST or "remote"))
    return str(sock_dir / f"{safe_host}.sock")


def _ssh_cmd(remote_cmd):
    return [
        "/usr/bin/ssh",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=5",
        "-o", "ServerAliveInterval=10",
        "-o", "ServerAliveCountMax=2",
        "-o", "ControlMaster=auto",
        "-o", "ControlPersist=60",
        "-o", f"ControlPath={_control_path()}",
        HOST,
        remote_cmd,
    ]


def _run_remote(key, mode, payload=None, timeout=18):
    if key not in REMOTE_KEYS:
        return {"state": "invalid_client"}
    if not HOST:
        res = {"state": "remote_disabled"}
        if mode == "send":
            res["dispatchStage"] = "before_input"
        return res
    if _breaker_open() and mode not in ("send", "receipt"):
        res = {"state": "remote_unreachable", "circuitOpen": True}
        telemetry.emit("remote_circuit_skip", client=key, host=HOST, mode=mode, circuitOpen=True)
        return res
    raw_in = json.dumps(payload or {}, ensure_ascii=False)
    cmd = _ssh_cmd(f"node {REMOTE_SCRIPT} {mode} {key}")
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            input=raw_in,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout,
            env={
                "HOME": str(Path.home()),
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            },
        )
    except subprocess.TimeoutExpired:
        # Never assume unsent on a send timeout; caller must verify via receipt.
        state = "outcome_unknown" if mode == "send" else "remote_unreachable"
        telemetry.emit(
            "remote_timeout",
            client=key,
            host=HOST,
            mode=mode,
            state=state,
            elapsedMs=int((time.monotonic() - t0) * 1000),
        )
        return {"state": state}
    except OSError:
        _trip_breaker()
        res = {"state": "remote_unreachable"}
        if mode == "send":
            res["dispatchStage"] = "before_input"
        telemetry.emit("remote_oserror", client=key, host=HOST, mode=mode, state="remote_unreachable")
        return res

    if proc.returncode == 255:
        # A transport failure can occur after the remote bridge accepted the prompt.
        _trip_breaker()
        res = {"state": "remote_unreachable"}
        if mode == "send":
            res["state"] = "outcome_unknown"
        telemetry.emit(
            "remote_ssh_255",
            client=key,
            host=HOST,
            mode=mode,
            state="remote_unreachable",
            elapsedMs=int((time.monotonic() - t0) * 1000),
        )
        return res

    # Transport succeeded: clear any prior breaker window.
    reset_breaker()

    stdout = (proc.stdout or "").strip()
    if not stdout:
        return {"state": "outcome_unknown" if mode == "send" else "adapter_unconfirmed"}
    # Take the last JSON line in case of stray banner noise.
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                report = json.loads(line)
                if isinstance(report, dict) and isinstance(report.get("state"), str):
                    return report
            except ValueError:
                continue
    return {"state": "outcome_unknown" if mode == "send" else "adapter_unconfirmed"}


def inspect(key, mode, payload=None):
    timeout = 30 if mode in ("send", "quit_verified") or (payload or {}).get("closeWhenVerified") else 16
    report = _run_remote(key, mode, payload, timeout=timeout)
    if report.get("state") == "verified" and (payload or {}).get("challenge") == "0":
        answer = report.get("text")
        if not isinstance(answer, str) or not answer.strip() or len(answer) >= 60000:
            return {"state": "invalid_receipt"}
    return report


def launch(key):
    report = _run_remote(key, "launch", {}, timeout=22)
    state = report.get("state", "launch_failed")
    if state in (
        "started",
        "running",
        "client_not_installed",
        "remote_locked",
        "remote_unreachable",
        "needs_local_cdp",
        "process_unconfirmed",
        "launch_script_failed",
        "launch_task_failed",
        "launch_unconfirmed",
    ):
        return state
    return "launch_failed"


def quota_all():
    results = {}
    for key in REMOTE_KEYS:
        results[key] = _run_remote(key, "quota", {}, timeout=12)
    return results
