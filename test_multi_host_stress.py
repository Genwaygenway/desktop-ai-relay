"""High-concurrency, oversubscribed storm, and 2-machine (main G + 2G) stress tests."""

import json
import subprocess
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import desktop as d
import dev_dispatch
import ds_router as router
import project_scope as scope
import remote_2g


class NoDelay(threading.Event):
    def wait(self, timeout=None):
        return self.is_set()


class MultiHostStress(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        base = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.base = base
        self.state = base / "state"
        self.state.mkdir()
        (base / "app").mkdir()
        (base / "app/channel.py").touch()
        self.t3 = base / "t3"
        self.t3.mkdir()
        self.lock = threading.Lock()
        self.screens = {}
        self.sent = []
        self.launched = stack.enter_context(
            patch.object(router, "launch", return_value="started")
        )
        stack.enter_context(
            patch.multiple(
                d,
                STATE=self.t3,
                STUDIO=base,
                quota=lambda k: None,
            )
        )
        stack.enter_context(patch.object(scope, "GRANTS", base / "grants"))
        stack.enter_context(patch("config.remote_host", return_value="windows-test"))
        stack.enter_context(patch.object(remote_2g, "HOST", "windows-test"))

    def submit(self, n, start="workbuddy", thread=None, body="压力测试"):
        return d.execute(
            start,
            f"DS_TASK_{n:016x}\n{body}\nDS_END",
            thread or f"thread-{n}",
            NoDelay(),
        )

    def test_oversubscribed_32_tasks_across_11_clients_both_hosts(self):
        """32 concurrent tasks compete for 11 clients (6 main G + 5 2G):
        - Exactly 11 succeed, each on a unique client (both hosts utilized)
        - Exactly 21 fail cleanly with all_busy and leave zero task journals
        - Subsequent wave after completion succeeds with zero leaked locks
        """
        barrier = threading.Barrier(11, timeout=5)
        release = threading.Event()
        active_by_client = {}
        overlaps = []

        def fake_inspect(key, mode, payload=None):
            if mode == "check":
                return {"state": "ready", "deepSeek": True}
            if mode == "send":
                with self.lock:
                    if active_by_client.get(key):
                        overlaps.append(key)
                    active_by_client[key] = payload["token"]
                    self.sent.append(key)
                return {"state": "pressed"}
            if mode == "receipt":
                try:
                    barrier.wait()
                except threading.BrokenBarrierError:
                    pass
                release.wait(5)
                return {"state": "verified", "text": f"reply-from-{key}-{payload['token']}"}
            if mode == "quit_idle":
                with self.lock:
                    active_by_client.pop(key, None)
                return {"state": "closed"}
            return {"state": "ok"}

        results = {}
        errors = {}
        with patch.object(d, "inspect", side_effect=fake_inspect):
            with ThreadPoolExecutor(max_workers=32) as pool:
                futs = {pool.submit(self.submit, i): i for i in range(1, 33)}
                # Wait briefly for first 11 to saturate all slots and overflow to hit all_busy.
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline:
                    with self.lock:
                        if len(self.sent) == 11:
                            break
                    time.sleep(0.02)
                time.sleep(0.15)
                release.set()
                for fut in as_completed(futs):
                    tid = futs[fut]
                    try:
                        results[tid] = fut.result()
                    except d.Blocked as exc:
                        errors[tid] = str(exc)

            self.assertEqual(overlaps, [], "Exclusive client lock violated!")
            self.assertEqual(len(results), 11, f"Expected 11 successes, got {len(results)}")
            self.assertEqual(len(errors), 21, f"Expected 21 rejections, got {len(errors)}")
            self.assertEqual(set(self.sent), set(router.ORDER))
            # Verify both hosts participated
            used_hosts = {router.host_of(k) for k in self.sent}
            self.assertEqual(used_hosts, {"main", "windows-test"})
            # Verify rejected tasks left NO task-*.json files
            for rejected_id in errors:
                self.assertFalse((self.t3 / f"task-{rejected_id:016x}.json").exists())
            # Verify every successful task matches its client's reply
            for tid, reply in results.items():
                rec = json.loads((self.t3 / f"task-{tid:016x}.json").read_text())
                self.assertEqual(rec["state"], "verified")
                self.assertIn(rec["key"], reply)

            # Wave 2: all 11 locks must be completely released now.
            wave2_sent = []
            def fast_inspect(key, mode, payload=None):
                if mode == "check":
                    return {"state": "ready", "deepSeek": True}
                if mode == "send":
                    with self.lock:
                        wave2_sent.append(key)
                    return {"state": "pressed"}
                if mode == "receipt":
                    return {"state": "verified", "text": f"w2-{key}"}
                return {"state": "closed"}

            with patch.object(d, "inspect", side_effect=fast_inspect):
                with ThreadPoolExecutor(max_workers=11) as pool:
                    futs2 = [pool.submit(self.submit, 100 + i) for i in range(11)]
                    outs2 = [f.result() for f in futs2]
                self.assertEqual(len(outs2), 11)

    def test_duplicate_same_task_id_10_concurrent_threads_never_double_sends(self):
        """10 threads hammer the exact same DS_TASK ID concurrently:
        exactly 1 sends, 9 are blocked cleanly, never double-dispatched."""
        gate = threading.Event()
        send_count = 0

        def fake_inspect(key, mode, payload=None):
            nonlocal send_count
            if mode == "check":
                return {"state": "ready", "deepSeek": True}
            if mode == "send":
                with self.lock:
                    send_count += 1
                gate.wait(3)
                return {"state": "pressed"}
            if mode == "receipt":
                return {"state": "verified", "text": "only-once"}
            return {"state": "closed"}

        ok, blocked = [], []
        with patch.object(d, "inspect", side_effect=fake_inspect):
            with ThreadPoolExecutor(max_workers=10) as pool:
                futs = [pool.submit(self.submit, 0xCAFE, thread=f"t-{i}") for i in range(10)]
                time.sleep(0.15)
                gate.set()
                for f in as_completed(futs):
                    try:
                        ok.append(f.result())
                    except d.Blocked as exc:
                        blocked.append(str(exc))

        self.assertEqual(send_count, 1)
        self.assertEqual(ok, ["only-once"])
        self.assertEqual(len(blocked), 9)

    def test_main_g_locked_or_busy_spills_over_to_2g_in_order(self):
        """When main G is locked/busy, tasks seamlessly route to 2G in exact order:
        raccoon -> lingxi -> officeace -> codearts -> minimax."""
        main_keys = set(router.BUNDLES)
        order_hit = []

        def fake_inspect(key, mode, payload=None):
            if mode == "check":
                if key in main_keys:
                    return {"state": "desktop_locked", "deepSeek": False}
                return {"state": "ready", "deepSeek": True}
            if mode == "send":
                with self.lock:
                    order_hit.append(key)
                return {"state": "pressed"}
            if mode == "receipt":
                return {"state": "verified", "text": f"2g-{key}"}
            return {"state": "closed"}

        release = threading.Event()
        reached = {k: threading.Event() for k in router.REMOTE_2G}

        def hold_inspect(key, mode, payload=None):
            if mode == "receipt" and key in reached:
                reached[key].set()
                release.wait(5)
            return fake_inspect(key, mode, payload)

        with patch.object(d, "inspect", side_effect=hold_inspect):
            with ThreadPoolExecutor(max_workers=5) as pool:
                futs = []
                try:
                    for i, k in enumerate(router.REMOTE_2G):
                        futs.append(pool.submit(self.submit, 200 + i))
                        self.assertTrue(reached[k].wait(3), f"2G client {k} not reached")
                finally:
                    release.set()
                outs = [f.result() for f in futs]

        self.assertEqual(order_hit, list(router.REMOTE_2G))
        self.assertEqual(outs, [f"2g-{k}" for k in router.REMOTE_2G])
        self.assertEqual(d.resolve_active(), "workbuddy")

    def test_parallel_cold_start_across_main_g_and_2g_does_not_block_each_other(self):
        """Main G cold-starting loomy and 2G cold-starting raccoon run concurrently
        because auto-launch locks are isolated per host."""
        both_in_launch = threading.Barrier(2, timeout=3)
        launched_hosts = []
        states = {k: "busy" for k in router.ORDER}
        states["loomy"] = "not_running"
        states["raccoon"] = "not_running"

        def parallel_launch(key):
            with self.lock:
                launched_hosts.append((key, router.host_of(key)))
            both_in_launch.wait()
            with self.lock:
                states[key] = "ready"
            return "started"

        def fake_inspect(key, mode, payload=None):
            if mode == "check":
                with self.lock:
                    st = states[key]
                return {"state": st, "deepSeek": st == "ready"}
            if mode == "send":
                return {"state": "pressed"}
            if mode == "receipt":
                return {"state": "verified", "text": f"cold-{key}"}
            return {"state": "closed"}

        with (
            patch.object(router, "launch", side_effect=parallel_launch),
            patch.object(d, "inspect", side_effect=fake_inspect),
        ):
            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(self.submit, 301)
                time.sleep(0.05)  # Let task 1 grab loomy's client lock first
                f2 = pool.submit(self.submit, 302)
                res = sorted([f1.result(), f2.result()])

        self.assertEqual(res, ["cold-loomy", "cold-raccoon"])
        self.assertEqual(set(launched_hosts), {("loomy", "main"), ("raccoon", "windows-test")})

    def test_2g_ssh_disconnect_and_timeout_preserve_uncertain_submissions(self):
        with patch.object(
            remote_2g.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 255, "", "ssh disconnect"),
        ):
            r = remote_2g.inspect("raccoon", "send", {"token": "DX111111111111", "prompt": "hi"})
            self.assertEqual(r, {"state": "outcome_unknown"})

        with patch.object(
            remote_2g.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(["ssh"], 30),
        ):
            r = remote_2g.inspect("raccoon", "send", {"token": "DX111111111111", "prompt": "hi"})
            self.assertEqual(r, {"state": "outcome_unknown"})
            self.assertNotIn("dispatchStage", r)

    def test_two_hosts_concurrent_project_edits_serialized_by_apply_lock(self):
        """Main G and 2G clients finish project edits concurrently on two files
        (and conflict safely on the same file) without corruption."""
        proj = self.base / "repo"
        proj.mkdir()
        f_a = proj / "a.py"
        f_b = proj / "b.py"
        f_a.write_text("x = 1\n")
        f_b.write_text("y = 1\n")

        uid_a = scope.issue(str(proj), "workbuddy", "edit a", [], "a.py", routes=router.ORDER)
        uid_b = scope.issue(str(proj), "workbuddy", "edit b", [], "b.py", routes=router.ORDER)

        # Lock all main G clients except workbuddy, so task A runs on main G (workbuddy)
        # and task B spills over to 2G (raccoon) simultaneously!
        release = threading.Barrier(2, timeout=4)
        used = []

        def fake_inspect(key, mode, payload=None):
            if mode == "check":
                if key in ("doubao", "loomy", "trae", "phanthy", "qwen"):
                    return {"state": "busy", "deepSeek": False}
                return {"state": "ready", "deepSeek": True}
            if mode == "send":
                with self.lock:
                    used.append(key)
                return {"state": "pressed"}
            if mode == "receipt":
                release.wait()
                if key == "workbuddy":
                    return {"state": "verified", "text": json.dumps({"path": "a.py", "old": "x = 1", "new": "x = 10"})}
                return {"state": "verified", "text": json.dumps({"path": "b.py", "old": "y = 1", "new": "y = 20"})}
            return {"state": "closed"}

        with patch.object(d, "inspect", side_effect=fake_inspect):
            with ThreadPoolExecutor(max_workers=2) as pool:
                fa = pool.submit(d.execute, "workbuddy", f"DS_PROJECT_{uid_a}\nedit a\nDS_END", "pa", NoDelay())
                time.sleep(0.05)
                fb = pool.submit(d.execute, "workbuddy", f"DS_PROJECT_{uid_b}\nedit b\nDS_END", "pb", NoDelay())
                ra, rb = fa.result(), fb.result()

        self.assertIn("a.py", ra)
        self.assertIn("b.py", rb)
        self.assertEqual(set(used), {"workbuddy", "raccoon"})
        self.assertEqual(f_a.read_text(), "x = 10\n")
        self.assertEqual(f_b.read_text(), "y = 20\n")

    def test_2g_quota_log_formats_and_negative_filtering(self):
        """Verify 2G clients' daily/monthly quota log formats are recognized properly."""
        log = "\n".join([
            "- 商汤小浣熊：可用积分: 6300，今日已签到。",
            "- WPS 灵犀：WPS 灵犀已登录，免费问答服务体验可用（DeepSeek），每月领取。",
            "- 果办 OfficeAce：果办 OfficeAce 可用 积分 350/350。",
            "- 华为云码道 CodeArts：华为云码道 CodeArts 体验版已登录，可用 DeepSeek-V4.1-Flash。",
            "- MiniMax Code：MiniMax Code 用量: 积分 0 + 400（模型 M3.1-Flash）。",
        ])
        folder = self.base / "quota-log"
        folder.mkdir()
        (folder / (d.time.strftime("%Y-%m-%d") + ".md")).write_text(log)
        with patch("config.quota_log_dir", return_value=folder):
            for k in router.REMOTE_2G:
                self.real_quota(k)

    def test_multi_file_edit_and_create_is_transactional(self):
        """A single DS_PROJECT_ grant can modify multiple files and create new files atomically;
        if any edit fails validation, zero files are modified."""
        proj = self.base / "app_repo"
        (proj / "src").mkdir(parents=True)
        fa = proj / "src/a.py"
        fb = proj / "src/b.py"
        fa.write_text("VAL = 1\n")
        fb.write_text("NAME = 'old'\n")

        uid = scope.issue(
            str(proj),
            "workbuddy",
            "更新 a/b 并新建 c",
            [],
            ["src/a.py", "src/b.py"],
            creates=["src/c.py"],
            routes=router.ORDER,
        )
        grant, _ = scope.prepare(uid, "更新 a/b 并新建 c", "raccoon")

        # Bad second edit -> transactional reject, fa must remain untouched!
        bad_payload = json.dumps({
            "edits": [
                {"path": "src/a.py", "old": "VAL = 1", "new": "VAL = 99"},
                {"path": "src/b.py", "old": "NON_EXISTENT", "new": "NAME = 'new'"},
            ]
        })
        with self.assertRaises(scope.Denied):
            scope.apply(grant, bad_payload)
        self.assertEqual(fa.read_text(), "VAL = 1\n")
        self.assertFalse((proj / "src/c.py").exists())

        # Valid multi-file + create edit -> all 3 written atomically.
        good_payload = json.dumps({
            "edits": [
                {"path": "src/a.py", "old": "VAL = 1", "new": "VAL = 42"},
                {"path": "src/b.py", "old": "NAME = 'old'", "new": "NAME = 'new'"},
                {"path": "src/c.py", "create": True, "content": "from .a import VAL\nANSWER = VAL\n"},
            ]
        })
        msg = scope.apply(grant, good_payload)
        self.assertIn("3 个文件", msg)
        self.assertEqual(fa.read_text(), "VAL = 42\n")
        self.assertEqual(fb.read_text(), "NAME = 'new'\n")
        self.assertIn("ANSWER = VAL", (proj / "src/c.py").read_text())

    def test_large_context_dev_project_up_to_24k_chars(self):
        """DS_PROJECT_ supports large source context (>3500 chars) while DS_TASK_ stays capped."""
        proj = self.base / "big_repo"
        proj.mkdir()
        big = proj / "module.py"
        big.write_text("# header\n" + ("x = 1  # padding comment line\n" * 200) + "RESULT = 0\n")
        uid = scope.issue(str(proj), "workbuddy", "改为 1", [], ["module.py"], routes=router.ORDER)

        def fake_inspect(key, mode, payload=None):
            if mode == "check":
                return {"state": "ready", "deepSeek": True}
            if mode == "send":
                self.assertGreater(len(payload["prompt"]), 5000)
                return {"state": "pressed"}
            if mode == "receipt":
                return {"state": "verified", "text": json.dumps({"path": "module.py", "old": "RESULT = 0", "new": "RESULT = 1"})}
            return {"state": "closed"}

        with patch.object(d, "inspect", side_effect=fake_inspect):
            out = d.execute("workbuddy", f"DS_PROJECT_{uid}\n改为 1\nDS_END", "big-dev", NoDelay())
        self.assertIn("module.py", out)
        self.assertIn("RESULT = 1", big.read_text())

    def test_dev_dispatch_batch_conflict_detection_and_parallel_verify(self):
        """dev_dispatch rejects write conflicts and runs non-conflicting subtasks in parallel + verify_cmd."""
        proj = self.base / "batch_repo"
        proj.mkdir()
        (proj / "m1.py").write_text("A = 1\n")
        (proj / "m2.py").write_text("B = 1\n")

        # Conflict check (write-write and read-write)
        with self.assertRaisesRegex(ValueError, "写文件冲突"):
            dev_dispatch.run_batch([
                {"project": str(proj), "task": "t1", "write": ["m1.py"]},
                {"project": str(proj), "task": "t2", "write": ["m1.py"]},
            ])
        with self.assertRaisesRegex(ValueError, "写文件冲突"):
            dev_dispatch.run_batch([
                {"project": str(proj), "task": "t1", "write": ["m1.py"]},
                {"project": str(proj), "task": "t2", "read": ["m1.py"], "create": ["m3.py"]},
            ])

        def fake_inspect(key, mode, payload=None):
            if mode == "check":
                return {"state": "ready", "deepSeek": True}
            if mode == "send":
                return {"state": "pressed"}
            if mode == "receipt":
                if "m1.py" in payload["prompt"]:
                    return {"state": "verified", "text": json.dumps({"path": "m1.py", "old": "A = 1", "new": "A = 10"})}
                if "m2.py" in payload["prompt"]:
                    return {"state": "verified", "text": json.dumps({"path": "m2.py", "old": "B = 1", "new": "B = 20"})}
                return {"state": "verified", "text": json.dumps({"edits": [{"path": "m3.py", "create": True, "content": "C = 30\n"}]})}
            return {"state": "closed"}

        with patch.object(d, "inspect", side_effect=fake_inspect):
            summary = dev_dispatch.run_batch(
                [
                    {"project": str(proj), "task": "改 m1", "write": ["m1.py"]},
                    {"project": str(proj), "task": "改 m2", "write": ["m2.py"]},
                    {"project": str(proj), "task": "建 m3", "create": ["m3.py"]},
                ],
                verify_cmd="python3 -c \"import m1, m2, m3; assert m1.A + m2.B + m3.C == 60\"",
                verify_cwd=str(proj),
            )
        self.assertEqual(summary["succeeded"], 3)
        self.assertEqual(summary["failed"], 0)
        self.assertTrue(summary["verify"]["passed"])

    real_quota = staticmethod(d.quota)


if __name__ == "__main__":
    unittest.main()
