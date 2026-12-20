#!/usr/bin/env python3
"""Dual-host concurrent development task orchestrator (main G + 2G, 11 channels).

Supports:
1. Single multi-file / create-file dev task with optional post-apply verification command.
2. Batch parallel fan-out of independent dev subtasks across main G & 2G with write-conflict detection.
"""

import argparse
import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import desktop as d
import ds_router as router
import project_scope as scope


def detect_write_conflicts(specs):
    """Reject parallel batches with write-write or read-write conflicts on the same file."""
    writers = {}
    readers = {}
    conflicts = []
    for idx, spec in enumerate(specs):
        project = str(Path(spec["project"]).resolve())
        w_targets = list(spec.get("write") or []) + list(spec.get("create") or [])
        r_targets = list(spec.get("read") or [])
        for raw in w_targets:
            rel = raw.split(":", 1)[0].casefold()
            key = (project, rel)
            if key in writers:
                conflicts.append(("write-write", writers[key], idx, rel))
            else:
                writers[key] = idx
            if key in readers:
                for r_idx in readers[key]:
                    if r_idx != idx:
                        conflicts.append(("read-write", r_idx, idx, rel))
        for raw in r_targets:
            rel = raw.split(":", 1)[0].casefold()
            key = (project, rel)
            if key in writers and writers[key] != idx:
                conflicts.append(("write-read", writers[key], idx, rel))
            readers.setdefault(key, []).append(idx)
    return conflicts


def run_one(spec, *, thread_prefix="dev"):
    project = str(Path(spec["project"]).resolve())
    task = spec["task"].strip()
    reads = list(spec.get("read") or [])
    writes = list(spec.get("write") or [])
    creates = list(spec.get("create") or [])
    start_key = spec.get("start") or d.resolve_active()
    routes = router.ORDER[router.ORDER.index(start_key) :]
    uid = scope.issue(
        project,
        start_key,
        task,
        reads,
        writes,
        creates=creates,
        routes=routes,
    )
    routed = []
    t0 = time.monotonic()
    try:
        result = d.execute(
            start_key,
            f"DS_PROJECT_{uid}\n{task}\nDS_END",
            f"{thread_prefix}-{uid}",
            threading.Event(),
            on_route=routed.append,
        )
        return {
            "ok": True,
            "uid": uid,
            "project": project,
            "client": routed[-1] if routed else start_key,
            "host": router.host_of(routed[-1] if routed else start_key),
            "elapsedSec": round(time.monotonic() - t0, 2),
            "result": result,
        }
    except Exception as exc:
        return {
            "ok": False,
            "uid": uid,
            "project": project,
            "client": routed[-1] if routed else start_key,
            "host": router.host_of(routed[-1] if routed else start_key),
            "elapsedSec": round(time.monotonic() - t0, 2),
            "error": str(exc),
        }


def run_batch(specs, *, max_workers=None, verify_cmd=None, verify_cwd=None):
    conflicts = detect_write_conflicts(specs)
    if conflicts:
        raise ValueError(f"并发子任务存在写文件冲突: {conflicts}")
    workers = min(max_workers or len(router.ORDER), len(specs), len(router.ORDER))
    results = [None] * len(specs)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = {pool.submit(run_one, spec, thread_prefix=f"dev-{i}"): i for i, spec in enumerate(specs)}
        for fut in as_completed(futs):
            results[futs[fut]] = fut.result()

    summary = {
        "total": len(specs),
        "succeeded": sum(1 for r in results if r and r["ok"]),
        "failed": sum(1 for r in results if not r or not r["ok"]),
        "tasks": results,
    }
    if verify_cmd and summary["failed"] == 0:
        proc = subprocess.run(
            verify_cmd,
            shell=True,
            cwd=verify_cwd or specs[0]["project"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        summary["verify"] = {
            "returncode": proc.returncode,
            "passed": proc.returncode == 0,
            "stdout": proc.stdout[-2000:],
            "stderr": proc.stderr[-2000:],
        }
    return summary


def main():
    p = argparse.ArgumentParser(description="Dispatch single or parallel DS dev tasks across main G + 2G.")
    p.add_argument("--batch", help="JSON file containing a list of dev task specs")
    p.add_argument("--project", help="Project root for single task mode")
    p.add_argument("--task", help="Task description (or read from stdin)")
    p.add_argument("--read", action="append", default=[])
    p.add_argument("--write", action="append", default=[])
    p.add_argument("--create", action="append", default=[])
    p.add_argument("--verify-cmd", help="Optional shell command to verify after all patches apply")
    p.add_argument("--max-workers", type=int)
    args = p.parse_args()

    if args.batch:
        specs = json.loads(Path(args.batch).read_text(encoding="utf-8"))
        out = run_batch(specs, max_workers=args.max_workers, verify_cmd=args.verify_cmd)
    else:
        if not args.project:
            p.error("--project is required unless --batch is specified")
        task_text = args.task if args.task is not None else sys.stdin.read().strip()
        spec = {
            "project": args.project,
            "task": task_text,
            "read": args.read,
            "write": args.write,
            "create": args.create,
        }
        out = run_batch([spec], max_workers=1, verify_cmd=args.verify_cmd, verify_cwd=args.project)

    print(json.dumps(out, ensure_ascii=False, indent=2))
    if out["failed"] > 0 or (out.get("verify") and not out["verify"]["passed"]):
        sys.exit(1)


if __name__ == "__main__":
    main()
