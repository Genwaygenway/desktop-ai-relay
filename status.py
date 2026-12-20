"""Read-only readiness and historical evidence. Never starts a desktop app."""

import fcntl
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor

import ds_router as router
import quota_tracker
from desktop import CLIENTS, READY_STATES, STATE, STUDIO, Blocked, inspect, resolve_active


def reserved(key):
    state = STUDIO / "state"
    try:
        with (state / f"client-{key}.lock").open("rb") as fp:
            fcntl.flock(fp, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        pass
    except BlockingIOError:
        return True
    return router.pending(state, STATE, key)


def report(key, quota_snap=None):
    row = {"client": key, "host": router.host_of(key)}
    qinfo = (quota_snap if quota_snap is not None else quota_tracker.read_snapshot()).get(key)
    row["quotaLogToday"] = bool(qinfo and qinfo["available"])
    if qinfo:
        row["quotaBalance"] = qinfo.get("balance")
        row["quotaUnit"] = qinfo.get("unit")
        row["dispatchesToday"] = qinfo.get("dispatchesToday", 0)
    snapshot = {"state": "reserved"} if reserved(key) else inspect(key, "check")
    if key in ("doubao", "loomy", "phanthy") and snapshot["state"] == "not_hidden_or_busy":
        snapshot = inspect(key, "check_background")
        if snapshot["state"] in READY_STATES and snapshot.get("windowHidden") is False:
            snapshot["state"] = "ready_after_hide"
    if snapshot["state"] in READY_STATES and router.recent_input_failure(
        STATE, key, snapshot.get("clientStartedAt")
    ):
        snapshot["state"] = "recent_input_failure"
    row.update(current=snapshot["state"], deepSeek=snapshot.get("deepSeek"))
    sources = [
        ("t3", STATE / f"verify-{key}.json"),
        (
            "studio",
            STUDIO / "state/relay" / f"echo-{time.strftime('%Y%m%d')}-{key}.json",
        ),
    ]
    for origin, path in sources:
        if path.is_file():
            data = json.loads(path.read_text())
            if data.get("channel", data.get("key")) != key:
                continue
            row[origin] = data["state"]
            if data["state"] in ("verified", "receipt_verified") and re.fullmatch(
                "DX[A-F0-9]{12}|AY[A-F0-9]{10}", data["token"]
            ):
                row[origin + "Receipt"] = data["token"]
    return row


if __name__ == "__main__":
    try:
        active = resolve_active()
    except Blocked as error:
        active = str(error)
    recommended, _, quota_snap = quota_tracker.plan_route(router.ORDER)
    with ThreadPoolExecutor(max_workers=len(CLIENTS)) as pool:
        clients = list(pool.map(lambda k: report(k, quota_snap), CLIENTS))
    print(
        json.dumps(
            dict(active=active, recommendedOrder=list(recommended), clients=clients),
            ensure_ascii=False,
            indent=2,
        )
    )
