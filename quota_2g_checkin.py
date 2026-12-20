#!/usr/bin/env python3
"""Daily/monthly quota check-in & audit for remote Windows desktop clients.

Appends verified results to the configured quota_log_dir/YYYY-MM-DD.md
so desktop.py quota() recognizes remote channels automatically.
"""

import json
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import config as cfg
import desktop as d
import ds_router as router
import remote_2g


def inspect_client(key):
    state = d.STUDIO / "state"
    try:
        with router.lock(state / "channel.lock", shared=True), router.client_lock(state, key):
            if router.pending(state, d.STATE, key):
                return {"state": "reserved", "cleanup": "reserved"}
            try:
                result = remote_2g.inspect(key, "quota")
                if result["state"] == "not_running":
                    with router.lock(d.STATE / f"auto-launch-{router.host_of(key)}.lock"):
                        launched = router.launch(key)
                        result = (
                            router.wait_until_ready(
                                key, lambda candidate: remote_2g.inspect(candidate, "quota"), time.sleep,
                            )
                            if launched in ("started", "running")
                            else {"state": launched}
                        )
            finally:
                cleanup = d.close_idle(state, d.STATE, key)
    except router.Locked:
        return {"state": "reserved", "cleanup": "reserved"}
    return {**result, "cleanup": cleanup}


def run_checkin(append_log=True):
    date = time.strftime("%Y-%m-%d")
    now = time.strftime("%H:%M")
    log_dir = cfg.quota_log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{date}.md"

    host_label = remote_2g.HOST or "remote"
    results = {}
    lines = [f"\n## {now} 远端辅机（{host_label}）五款客户端每日/每月额度复核\n"]
    for key in remote_2g.REMOTE_KEYS:
        label = d.CLIENTS[key]
        res = inspect_client(key)
        results[key] = res
        state = res.get("state", "unknown")
        summary = res.get("summary") or state
        if state == "ok":
            lines.append(f"- {label}（二 G `{key}`）{now}，{summary}。")
        else:
            lines.append(f"- {label}（二 G `{key}`）{now}，状态待核（{state}）。")
    remaining = [f"{key}={res['cleanup']}" for key, res in results.items()
                 if res["cleanup"] not in ("closed", "not_running")]
    lines.append("\n退出复核：" + ("，".join(remaining) if remaining else "五款均已退出。"))

    if append_log:
        if not log_path.exists():
            log_path.write_text(f"# {date} 桌面客户端额度核对\n", encoding="utf-8")
        with log_path.open("a", encoding="utf-8") as fp:
            fp.write("\n".join(lines) + "\n")

    print(json.dumps({"date": date, "log": str(log_path), "results": results}, ensure_ascii=False, indent=2))
    return results


if __name__ == "__main__":
    run_checkin(append_log="--dry-run" not in sys.argv)
