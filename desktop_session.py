"""Use the existing MacUnlock workflow when a DS operation needs the console."""

import json
import os
import subprocess
from contextlib import ExitStack
from pathlib import Path

import ds_router as router
import telemetry


def report(args):
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=24)
        value = json.loads(proc.stdout)
        return value if proc.returncode == 0 and isinstance(value, dict) else {}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def mac_unlock(*args):
    return report([str(Path.home() / ".local/bin/mac-unlock"), *args])


def console():
    return report([str(router.BASE / "bridge"), "--console-activity"])


def same_console(before, after):
    return (
        isinstance(before.get("front"), int)
        and before["front"] > 0
        and before["front"] == after.get("front")
        and isinstance(before.get("lastInput"), (int, float))
        and isinstance(after.get("lastInput"), (int, float))
        and after["lastInput"] <= before["lastInput"] + 0.5
    )


class Session(ExitStack):
    """Share a desktop already unlocked by its owner. Own any temporary unlock."""

    def __init__(self, state):
        super().__init__()
        self.state = state
        self.result = None
        self.enabled = (router.read_json_safe(state / "desktop-fallback.json") or {}).get("unlock_main") is True

    def ensure(self, key, cancelled):
        if not self.enabled or key not in router.BUNDLES:
            return None
        if self.result is None:
            try:
                self.result = self.acquire(cancelled) or "ready"
            except (OSError, subprocess.SubprocessError):
                self.result = "desktop_awake_unconfirmed"
            except router.Locked:
                self.result = "desktop_in_use"
        return None if self.result == "ready" else self.result

    def acquire(self, cancelled):
        guard = self.state / "main-desktop.lock"
        attempt = self.state / "main-unlock-attempt"
        with ExitStack() as shared:
            shared.enter_context(router.lock(guard, shared=True))
            current = mac_unlock("status")
            if current.get("sessionVerified") is not True:
                return "desktop_session_unconfirmed"
            if current.get("lockState") == "unlocked":
                attempt.unlink(missing_ok=True)
                self.enter_context(shared.pop_all())
                self.keep_awake()
                return None
            if current.get("lockState") != "locked":
                return "desktop_session_unconfirmed"

        self.enter_context(router.lock(guard))
        current = mac_unlock("status")
        if current.get("sessionVerified") is not True or current.get("lockState") != "locked":
            return "desktop_session_changed"
        if attempt.exists():
            return "desktop_unlock_needs_review"
        if cancelled(0):
            return "cancelled"

        self.keep_awake()
        subprocess.run(["/usr/bin/caffeinate", "-u", "-t", "2"], timeout=5, check=True)
        preflight = mac_unlock("preflight", "--clear-first")
        if preflight.get("result") != "ready" or not all(
            preflight.get(key) is True
            for key in ("sessionVerified", "accessibility", "postEvents", "passwordTargetVerified")
        ) or preflight.get("lockState") != "locked":
            return "desktop_unlock_preflight_blocked"
        if cancelled(0):
            return "cancelled"
        attempt.touch(mode=0o600, exist_ok=False)
        unlocked = mac_unlock("unlock", "--authorize", "--clear-first")
        if unlocked.get("result") != "unlocked_confirmed" or unlocked.get("submitted") is not True:
            return "desktop_unlock_unconfirmed"
        current = mac_unlock("status")
        if current.get("sessionVerified") is not True or current.get("lockState") != "unlocked":
            return "desktop_unlock_unconfirmed"
        self.callback(self.restore, attempt, console())
        return None

    def keep_awake(self):
        process = subprocess.Popen(
            ["/usr/bin/caffeinate", "-di", "-w", str(os.getpid())],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.callback(self.stop_awake, process)

    @staticmethod
    def stop_awake(process):
        try:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
        except ProcessLookupError:
            pass

    @staticmethod
    def restore(attempt, original):
        current = mac_unlock("status")
        locked = current.get("sessionVerified") is True and current.get("lockState") == "locked"
        if current.get("sessionVerified") is True and current.get("lockState") == "unlocked":
            if same_console(original, console()):
                mac_unlock("relock", "--authorize")
                after = mac_unlock("status")
                locked = after.get("sessionVerified") is True and after.get("lockState") == "locked"
            else:
                telemetry.emit("desktop_restore", state_dir=attempt.parent, state="desktop_handoff")
                return
        if locked:
            try:
                attempt.unlink(missing_ok=True)
            except OSError:
                telemetry.emit("desktop_restore", state_dir=attempt.parent, state="unlock_marker_unconfirmed")
        else:
            telemetry.emit("desktop_restore", state_dir=attempt.parent, state="relock_unconfirmed")
