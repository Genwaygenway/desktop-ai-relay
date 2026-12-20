"""Shared by the T3 provider and the studio relay on this Mac."""

import fcntl
import json
import os
import subprocess
import tempfile
import time
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

BASE = Path(__file__).resolve().parent
BUNDLES = {
    "workbuddy": "com.tencent.workbuddy.mac",
    "doubao": "com.work.pc.doubao",
    "loomy": "com.loomy.desktop",
    "trae": "cn.trae.app",
    "phanthy": "com.phanthy.work.desktop",
    "qwen": "cn.qwenwork.desktop.mac",
}
REMOTE_2G = ("raccoon", "lingxi", "officeace", "codearts", "minimax")
ORDER = tuple(BUNDLES) + REMOTE_2G
LOCAL_CDP = {"trae", "qwen"}
STARTUP_TIMEOUT = 25


def host_of(key):
    if key in REMOTE_2G:
        import config as cfg
        return cfg.remote_host() or "remote"
    return "main"


def read_json_safe(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None
BUSY = {
    "busy",
    "not_idle_home",
    "not_hidden_or_busy",
    "check_draft",
    "check_windows",
    "multiple_instances",
    "ambiguous_window",
    "new_task_unavailable",
}
PENDING = {"pressed", "outcome_unknown", "adapter_unconfirmed"}


class Locked(Exception):
    pass


def write_record(path, status):
    fd, tmp = tempfile.mkstemp(prefix=f".{path.stem}-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            json.dump(status, fp, ensure_ascii=False)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(tmp).unlink(missing_ok=True)


@contextmanager
def lock(path, shared=False):
    # Shared readers coexist. Old providers, rollover and maintenance take EX.
    with os.fdopen(
        os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+"
    ) as fp:
        try:
            fcntl.flock(
                fp, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB
            )
        except BlockingIOError:
            raise Locked(path.name) from None
        yield


def client_lock(state, key):
    if key not in ORDER:
        raise ValueError("unknown client")
    return lock(state / f"client-{key}.lock")


def pending(state, t3, key):
    # After a crash or a wait timeout the window can look empty before a reply arrives.
    for pattern in ("task-*.json", f"verify-{key}.json"):
        for path in t3.glob(pattern):
            rec = read_json_safe(path)
            if rec and rec.get("key") == key and rec.get("state") in PENDING:
                return True
    for path in (state / "relay").glob(f"echo-*-{key}.json"):
        rec = read_json_safe(path)
        if rec and rec.get("channel") == key and rec.get("state") in PENDING:
            return True
    for path in (state / "relay").glob("job-*.json"):
        rec = read_json_safe(path)
        if not rec or rec.get("channel") != key or rec.get("state") not in PENDING:
            continue
        uid = path.stem[4:]
        result = state / "handoff" / uid / "result.md"
        if (
            not result.is_file()
            or result.is_symlink()
            or result.stat().st_size > 160000
        ):
            return True
        lines = result.read_text(encoding="utf-8-sig").strip().splitlines()
        if len(lines) < 3 or lines[0].strip() != uid or lines[-1].strip() != "END":
            return True
    return False


def launch(key):
    # Never reopen an existing window or enable a debugging port on main G.
    if key in LOCAL_CDP:
        return "needs_local_cdp"
    if key in REMOTE_2G:
        import remote_2g

        return remote_2g.launch(key)
    try:
        out = subprocess.run(
            ["/usr/bin/swift", str(BASE / "launch.swift"), BUNDLES[key]],
            capture_output=True,
            text=True,
            timeout=STARTUP_TIMEOUT,
            check=True,
        )
        return (
            out.stdout.strip()
            if out.stdout.strip() in (
                "started", "running", "client_not_installed",
                "desktop_unavailable", "not_hidden_or_busy",
            )
            else "launch_failed"
        )
    except (OSError, subprocess.SubprocessError):
        return "launch_failed"


def wait_until_ready(key, check, wait):
    is_remote = key in REMOTE_2G
    deadline = time.monotonic() + (25 if is_remote else 15)
    transient = {
        "not_running",
        "page_not_ready",
        "check_windows",
        "view_changed",
        "not_idle_home",
        "model_unconfirmed",
        "editor_ambiguous",
        "not_hidden_or_busy",
    }
    if is_remote:
        # 2G clients bind their local CDP port a few seconds after process launch,
        # and initial WS handshakes may briefly fail before the renderer settles.
        transient.update({"needs_local_cdp", "adapter_unconfirmed", "page_unresponsive"})
    while True:
        if wait(0.6):
            return {"state": "cancelled"}
        report = check(key)
        if report["state"] not in transient or time.monotonic() >= deadline:
            return report


MAX_LAUNCHES_PER_HOST = 2
FALLTHROUGH_AFTER_LAUNCH = {
    "not_idle_home",
    "check_draft",
    "busy",
    "model_unconfirmed",
    "login_required",
    "rate_limited",
    "new_task_unavailable",
    "needs_local_cdp",
    "not_hidden_or_busy",
    "check_windows",
    "editor_ambiguous",
    "adapter_unconfirmed",
    "page_not_ready",
    "page_unresponsive",
}


class ColdStart:
    """Bounded per-host cold-start controller with fallthrough on non-idle clients."""

    def __init__(self):
        self.attempted = False
        self.attempted_hosts = set()
        self.host_attempts = {}
        self.started = None
        self.started_keys = set()

    def check(self, t3, key, check, wait, before_launch=None):
        host = host_of(key)
        if host in self.attempted_hosts:
            return {"state": "not_started_this_dispatch"}
        suffix = "" if host == "main" else f"-{host}"
        try:
            with lock(t3 / f"auto-launch{suffix}.lock"):
                last_attempt = t3 / f"auto-launch-attempt{suffix}"
                if (
                    last_attempt.exists()
                    and 0 <= time.time() - last_attempt.stat().st_mtime < STARTUP_TIMEOUT
                ):
                    return {"state": "startup_throttled"}
                if wait(0):
                    return {"state": "cancelled"}
                # Record the attempt before asking OS so cancellation or a
                # failed launcher cannot trigger a burst of new windows.
                last_attempt.touch(mode=0o600)
                self.attempted = True
                self.attempted_hosts.add(host)
                self.host_attempts[host] = self.host_attempts.get(host, 0) + 1
                if before_launch is not None:
                    state = before_launch()
                    if state != "not_running":
                        return {"state": state}
                state = launch(key)
                if state in ("needs_local_cdp", "client_not_installed"):
                    self.attempted_hosts.discard(host)
                    self.host_attempts[host] = max(0, self.host_attempts[host] - 1)
                    try:
                        last_attempt.unlink(missing_ok=True)
                    except OSError:
                        pass
                    return {"state": state}
                if state == "started":
                    self.started = key
                    self.started_keys.add(key)
                if state in ("started", "running", "not_hidden_or_busy"):
                    report = wait_until_ready(key, check, wait)
                    if (
                        report.get("state") in FALLTHROUGH_AFTER_LAUNCH
                        and self.host_attempts[host] < MAX_LAUNCHES_PER_HOST
                    ):
                        # Client launched fine but is not idle/usable; allow one
                        # fallback cold-start on the same host for this dispatch.
                        self.attempted_hosts.discard(host)
                        try:
                            last_attempt.unlink(missing_ok=True)
                        except OSError:
                            pass
                    return report
                return {"state": state}
        except Locked:
            return {"state": "startup_in_progress"}


@contextmanager
def select(
    state, t3, keys, check, wait=time.sleep, *, ready_states, cold_start=None, cleanup=None
):
    """Hold the first eligible client's lock through delivery."""
    with closing(candidates(
        state, t3, keys, check, wait, automatic=True,
        ready_states=ready_states, cold_start=cold_start, cleanup=cleanup,
    )) as choices:
        yield next(choices)


def same_input_session(first, second):
    # Reading NSRunningApplication.launchDate can differ by a fraction of a millisecond.
    return isinstance(first, (int, float)) and isinstance(second, (int, float)) and abs(first - second) < 0.01


def recent_input_failure(t3, key, client_started=None):
    # Restrict zero-character backoff to the affected WorkBuddy process.
    if key != "workbuddy":
        return False
    latest = max((r for p in t3.glob("task-*.json")
                  if (r := read_json_safe(p)) and r.get("key") == key),
                 key=lambda r: r.get("at", 0), default={})
    at = latest.get("at", 0)
    stamp = t3 / "workbuddy-input-rejection.json"
    if stamp.is_file():
        rejection = read_json_safe(stamp) or {}
        rejected_at = rejection.get("at", 0)
        origin = rejection.get("clientStartedAt")
        if (rejected_at >= at and (client_started is None or same_input_session(origin, client_started))
                and 0 <= time.time() - rejected_at < 600):
            return True
    return (
        latest.get("state") == "write_unconfirmed"
        and latest.get("dispatchStage") == "draft"
        and latest.get("writtenCharacters") == 0
        and (client_started is None or client_started <= at)
        and 0 <= time.time() - at < 600
    )


def candidates(
    state, t3, keys, check, wait, *, automatic, ready_states, cold_start=None,
    recover=None, cleanup=None, settle=None,
):
    from desktop_session import Session

    with Session(t3) as session:
        yield from _candidates(
            state, t3, keys, check, wait, automatic=automatic, ready_states=ready_states,
            cold_start=cold_start, recover=recover, cleanup=cleanup, settle=settle,
            session=session,
        )


def _candidates(
    state, t3, keys, check, wait, *, automatic, ready_states, cold_start,
    recover, cleanup, settle, session,
):
    """Hold each client lock until its caller returns or advances to the next."""
    skipped = {}
    stopped = []
    if cold_start is None:
        cold_start = ColdStart()

    for starting, pool in ((False, keys), (True, stopped)):
        for key in pool:
            if wait(0):
                yield None, {"state": "cancelled"}, skipped
                return
            with client_lock_if_free(state, key) as free:
                if not free or (settle is None and pending(state, t3, key)):
                    skipped[key] = "reserved"
                    continue
                if blocked := session.ensure(key, wait):
                    skipped[key] = blocked
                    continue
                if settle is not None and pending(state, t3, key):
                    # Collect replies that arrived after the original wait ended.
                    settle(key)
                if pending(state, t3, key):
                    skipped[key] = "reserved"
                    continue
                report = check(key)
                needs_recovery = (
                    key == "doubao" and report["state"] == "verified_session_stalled"
                    and recover is not None
                )
                if automatic and (report["state"] == "not_running" or needs_recovery):
                    if key in LOCAL_CDP:
                        report = {"state": "needs_local_cdp"}
                    elif starting:
                        before_launch = (lambda: recover(key)) if needs_recovery else None
                        report = cold_start.check(t3, key, check, wait, before_launch)
                    else:
                        stopped.append(key)
                reason = report["state"]
                if automatic and reason in ready_states and recent_input_failure(
                    t3, key, report.get("clientStartedAt")
                ):
                    skipped[key] = "recent_input_failure"
                    if cleanup:
                        cleanup(key)
                    continue
                if automatic and reason not in ready_states and reason != "cancelled":
                    skipped[key] = reason
                    started_here = starting and key in cold_start.started_keys
                    if cleanup and (
                        started_here or reason not in {
                            "busy", "not_running", "verified_session_stalled",
                            "not_started_this_dispatch", "startup_throttled", "startup_in_progress",
                            "desktop_unavailable", "desktop_locked", "remote_unreachable", "remote_disabled",
                        }
                    ):
                        cleanup(key)
                    continue
                skipped.pop(key, None)
                try:
                    yield key, report, skipped
                finally:
                    if cleanup:
                        cleanup(key)
    yield None, {"state": "all_busy"}, skipped


@contextmanager
def client_lock_if_free(state, key):
    with ExitStack() as stack:
        try:
            stack.enter_context(client_lock(state, key))
        except Locked:
            yield False
        else:
            yield True
