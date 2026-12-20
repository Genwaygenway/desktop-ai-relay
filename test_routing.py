"""Exercise the real locks and journals without starting clients or sending input."""

import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import desktop as d
import desktop_session
import ds_router as router
import project_scope as scope


class NoDelay(threading.Event):
    def wait(self, timeout=None):
        return self.is_set()


class Routing(unittest.TestCase):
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
        self.sent = []
        self.screens = {}
        self.checked = []
        self.answer = {"state": "verified", "text": "ok"}
        self.launched = stack.enter_context(
            patch.object(router, "launch", return_value="started")
        )
        stack.enter_context(
            patch.multiple(
                d,
                STATE=self.t3,
                STUDIO=base,
                quota=lambda k: None,
                inspect=self.inspect,
            )
        )
        stack.enter_context(patch.object(scope, "GRANTS", base / "grants"))

    def inspect(self, key, mode, payload=None):
        if mode == "check":
            self.checked.append(key)
            values = self.screens.get(key, ["ready"])
            state = values.pop(0) if len(values) > 1 else values[0]
            return {"state": state, "deepSeek": state in ("ready", "ready_new_task")}
        if mode == "send":
            self.sent.append(key)
            return {"state": "pressed"}
        return self.answer

    def call(self, n, start="workbuddy", routed=None):
        return d.execute(
            start, f"DS_TASK_{n:016x}\n测试\nDS_END", "test", NoDelay(), routed
        )

    def record(self, n):
        return json.loads((self.t3 / f"task-{n:016x}.json").read_text())

    def test_dispatch_from_clean_standalone_state(self):
        standalone = self.base / "state" / "standalone-studio"
        with patch.multiple(d, BASE=self.base, STUDIO=standalone):
            self.assertEqual(self.call(1), "ok")
        self.assertTrue((standalone / "state" / "channel.lock").is_file())
        self.assertEqual(self.record(1)["state"], "verified")

    def test_locked_dispatch_unlocks_once_and_restores_after_saved_reply(self):
        (self.t3 / "desktop-fallback.json").write_text('{"unlock_main":true}')
        locked = {"sessionVerified": True, "lockState": "locked"}
        unlocked = {**locked, "lockState": "unlocked"}
        ready = {**locked, "result": "ready", "accessibility": True,
                 "postEvents": True, "passwordTargetVerified": True}
        steps = []
        receipts = iter([locked, locked, ready, {"result": "unlocked_confirmed", "submitted": True},
                         unlocked, unlocked, {}, locked])

        def os_call(*args):
            steps.append(args)
            if args[0] == "relock":
                self.assertEqual(self.record(1)["state"], "verified")
            return next(receipts)

        with (
            patch.object(desktop_session, "mac_unlock", side_effect=os_call),
            patch.object(desktop_session, "console", return_value={"front": 3, "lastInput": 900}),
            patch.object(desktop_session.subprocess, "run"),
            patch.object(desktop_session.subprocess, "Popen") as awake,
        ):
            self.assertEqual(self.call(1), "ok")
        self.assertEqual(steps, [
            ("status",), ("status",), ("preflight", "--clear-first"),
            ("unlock", "--authorize", "--clear-first"), ("status",), ("status",),
            ("relock", "--authorize"), ("status",),
        ])
        awake.return_value.wait.assert_called_once()
        self.assertFalse((self.t3 / "main-unlock-attempt").exists())

    def test_unconfirmed_unlock_falls_through_and_is_not_retried(self):
        (self.t3 / "desktop-fallback.json").write_text('{"unlock_main":true}')
        locked = {"sessionVerified": True, "lockState": "locked"}
        ready = {**locked, "result": "ready", "accessibility": True,
                 "postEvents": True, "passwordTargetVerified": True}

        def os_call(mode, *args):
            return {"status": locked, "preflight": ready, "unlock": {}}[mode]

        with (
            patch.object(desktop_session, "mac_unlock", side_effect=os_call) as unlock,
            patch.object(desktop_session.subprocess, "run"),
            patch.object(desktop_session.subprocess, "Popen"),
        ):
            self.assertEqual(self.call(1), "ok")
            self.assertEqual(self.call(2), "ok")
        self.assertEqual(self.sent, ["raccoon", "raccoon"])
        self.assertEqual(sum(c.args[0] == "unlock" for c in unlock.call_args_list), 1)
        self.assertEqual(self.record(2)["skipped"]["workbuddy"], "desktop_unlock_needs_review")

    def test_authorized_draft_is_saved_before_dispatch(self):
        (self.t3 / "desktop-fallback.json").write_text('{"clear_drafts":true}')
        self.screens["workbuddy"] = ["check_draft", "ready"]

        def inspect(key, mode, payload=None):
            if mode == "draft_snapshot":
                return {"state": "draft_saved_snapshot", "draft": "原草稿", "pid": "3", "launch": "123"}
            if mode == "clear_draft":
                (backup,) = (self.t3 / "draft-backups").glob("*.json")
                self.assertEqual(json.loads(backup.read_text())["draft"], payload["expectedDraft"])
                self.assertFalse(backup.stat().st_mode & 0o077)
                return {"state": "draft_cleared"}
            return self.inspect(key, mode, payload)

        with patch.object(d, "inspect", side_effect=inspect):
            self.assertEqual(self.call(1), "ok")
        self.assertEqual(self.sent, ["workbuddy"])

    def test_busy_and_launch(self):
        self.screens = {
            "workbuddy": ["ready", "busy"],
            "doubao": ["check_draft"],
            "loomy": ["not_running"],
            "trae": ["needs_local_cdp"],
            "phanthy": ["busy"],
            "qwen": ["needs_local_cdp"],
            **{k: ["busy"] for k in router.REMOTE_2G},
        }
        routes = []
        def start(key):
            self.screens[key] = ["ready_new_task"]
            return "started"

        with patch.object(router, "launch", side_effect=start) as launch:
            self.assertEqual(self.call(1, routed=routes.append), "ok")
            launch.assert_called_once_with("loomy")
        self.assertEqual(self.sent, ["loomy"])
        self.assertEqual(
            self.record(1)["skipped"],
            {
                "workbuddy": "busy", "doubao": "check_draft", "trae": "needs_local_cdp",
                "phanthy": "busy", "qwen": "needs_local_cdp",
                **{k: "busy" for k in router.REMOTE_2G},
            },
        )
        self.assertEqual(d.resolve_active(), "workbuddy")
        self.screens.clear()
        self.call(2)
        self.assertEqual(self.sent, ["loomy", "workbuddy"])
        d.execute(
            "workbuddy", "DS_READ_0000000000000001", "test", NoDelay(), routes.append
        )
        self.assertEqual(routes, ["loomy", "loomy"])
        self.assertEqual(len(self.sent), 2)

    def test_reuses_running_client_without_launching_earlier_clients(self):
        self.screens = {
            "workbuddy": ["not_running"],
            "doubao": ["not_running"],
            "loomy": ["not_running"],
            "trae": ["needs_local_cdp"],
            "phanthy": ["ready"],
        }
        self.assertEqual(self.call(19), "ok")
        self.launched.assert_not_called()
        self.assertEqual(self.sent, ["phanthy"])
        self.assertEqual(self.record(19)["skipped"]["doubao"], "not_running")
        self.assertEqual(self.record(19)["skipped"]["loomy"], "not_running")

    def test_quit_requires_saved_receipt_and_keeps_client_locked(self):
        operations = []

        def inspect(key, mode, payload=None):
            if mode == "quit_idle":
                with self.assertRaises(router.Locked), router.client_lock(self.state, key):
                    pass
                self.assertEqual(self.record(21)["state"], "verified")
                operations.append(key)
                return {"state": "closed"}
            return self.inspect(key, mode, payload)

        with patch.object(d, "inspect", side_effect=inspect):
            self.assertEqual(self.call(21), "ok")
            self.assertEqual(operations, ["workbuddy"])
            router.write_record(self.t3 / "task-pending.json", {"key": "doubao", "state": "pressed"})
            with router.lock(self.state / "channel.lock", shared=True), router.client_lock(self.state, "doubao"):
                self.assertEqual(d.close_idle(self.state, self.t3, "doubao"), "reserved")
            self.assertEqual(operations, ["workbuddy"])
            self.assertEqual(d.resolve_active(), "workbuddy")

    def test_cleanup_rechecks_transient_failure_but_leaves_busy_client(self):
        with (
            router.client_lock(self.state, "qwen"),
            patch.object(d.time, "sleep"),
            patch.object(d, "inspect", side_effect=[{"state": "quit_unconfirmed"}, {"state": "closed"}]) as client,
        ):
            self.assertEqual(d.close_idle(self.state, self.t3, "qwen"), "closed")
            self.assertEqual(client.call_count, 2)
        with (
            router.client_lock(self.state, "qwen"),
            patch.object(d, "inspect", return_value={"state": "busy"}) as client,
        ):
            self.assertEqual(d.close_idle(self.state, self.t3, "qwen"), "busy")
            client.assert_called_once()

    def test_remote_verified_cleanup_uses_same_receipt_after_journaling(self):
        self.screens = {key: ["busy"] for key in router.BUNDLES}
        proof = {"pid": 161, "started": "134109004000001234", "observed": 1797738933000}
        events = []

        def inspect(key, mode, payload=None):
            if key == "raccoon" and mode == "receipt":
                self.assertTrue(payload["closeWhenVerified"])
                events.append(mode)
                return {"state": "verified", "text": "ok", "closeProof": proof}
            if key == "raccoon" and mode == "quit_verified":
                self.assertEqual(self.record(23)["state"], "verified")
                self.assertEqual(payload, {"closeProof": proof})
                with self.assertRaises(router.Locked), router.client_lock(self.state, key):
                    pass
                events.append(mode)
                return {"state": "closed"}
            return self.inspect(key, mode, payload)

        with patch.object(d, "inspect", side_effect=inspect):
            self.assertEqual(self.call(23), "ok")
        self.assertEqual(events, ["receipt", "quit_verified"])
        self.assertEqual(self.record(23)["cleanup"], "closed")
        self.assertNotIn("closeProof", self.record(23))

    def test_remote_cleanup_falls_back_to_fresh_idle_check_if_identity_changes(self):
        proof = {"pid": 161, "started": "134109004000001234", "observed": 1797738933000}
        with (
            router.client_lock(self.state, "raccoon"),
            patch.object(d, "inspect", side_effect=[
                {"state": "quit_identity_changed"}, {"state": "closed"},
            ]) as client,
        ):
            self.assertEqual(d.close_idle(self.state, self.t3, "raccoon", close_proof=proof), "closed")
        self.assertEqual([request.args[1] for request in client.call_args_list], ["quit_verified", "quit_idle"])

    def test_startup_failure_spends_the_only_attempt_and_throttles_next_dispatch(self):
        self.screens = {key: ["not_running"] for key in router.ORDER}
        self.launched.return_value = "launch_failed"
        with self.assertRaisesRegex(d.Blocked, "not_started_this_dispatch"):
            self.call(19)
        # The primary host is throttled; the second dispatch can try the remote host.
        with self.assertRaisesRegex(d.Blocked, "startup_throttled"):
            self.call(20)
        # Third dispatch has both hosts throttled and launches nothing.
        with self.assertRaisesRegex(d.Blocked, "startup_throttled"):
            self.call(21)
        self.assertEqual(
            [c.args[0] for c in self.launched.call_args_list],
            ["workbuddy", "raccoon"],
        )
        self.assertIn("刚尝试过客户端启动", d.local_status("test"))
        self.assertEqual(self.sent, [])
        self.assertFalse(list(self.t3.glob("task-*.json")))

    def test_concurrent_six_and_duplicate(self):
        # Hold all independent deliveries (main G + 2G) inside the adapter at the same time.
        release = threading.Event()
        reached = {key: threading.Event() for key in router.ORDER}

        def waiting(key, mode, payload=None):
            if mode == "receipt":
                reached[key].set()
                self.assertTrue(release.wait(8))
            return self.inspect(key, mode, payload)

        with (
            patch.object(d, "inspect", waiting),
            ThreadPoolExecutor(max_workers=len(router.ORDER)) as pool,
        ):
            futures = []
            try:
                for n, key in enumerate(router.ORDER):
                    futures.append(pool.submit(self.call, n))
                    self.assertTrue(reached[key].wait(2), key)
                    if not n:
                        with self.assertRaises(d.Blocked):
                            self.call(n)
                overflow_id = len(router.ORDER) + 1
                with self.assertRaisesRegex(d.Blocked, "没有空闲"):
                    self.call(overflow_id)
                self.assertEqual(self.sent, list(router.ORDER))
                self.assertFalse((self.t3 / f"task-{overflow_id:016x}.json").exists())
            finally:
                release.set()
            self.assertEqual([f.result() for f in futures], ["ok"] * len(router.ORDER))

    def test_rejected_input_expires(self):
        with TemporaryDirectory() as tmp, patch.object(router.time, "time", return_value=1000):
            root = Path(tmp)
            rec = dict(key="workbuddy", at=990, state="write_unconfirmed", dispatchStage="draft", writtenCharacters=0)
            router.write_record(root / "task-a.json", rec)
            self.assertTrue(router.recent_input_failure(root, "workbuddy"))
            self.assertTrue(router.recent_input_failure(root, "workbuddy", client_started=989))
            self.assertFalse(router.recent_input_failure(root, "workbuddy", client_started=991))
            self.assertFalse(router.recent_input_failure(root, "doubao"))
            router.write_record(root / "task-a.json", dict(rec, at=400))
            self.assertFalse(router.recent_input_failure(root, "workbuddy"))

    def test_first_character_rejection_routes_after_readback_of_unchanged_editor(self):
        self.screens = {"workbuddy": ["ready"], "doubao": ["ready"]}
        operations = []

        def rejected(key, mode, payload=None):
            if mode == "send":
                operations.append(key)
                if key == "workbuddy":
                    return dict(state="input_rejected", dispatchStage="before_input",
                                writtenCharacters=0, clientStartedAt=900)
            return self.inspect(key, mode, payload)

        with patch.object(d, "inspect", rejected), patch.object(router.time, "time", return_value=1000):
            self.assertEqual(self.call(1), "ok")
            self.assertEqual(operations, ["workbuddy", "doubao"])
            self.assertEqual(self.record(1)["skipped"], {"workbuddy": "input_rejected"})
            self.assertTrue(router.recent_input_failure(self.t3, "workbuddy", client_started=900))
            self.assertFalse(router.recent_input_failure(self.t3, "workbuddy", client_started=1001))

    def test_doubao_stalled_verified_session_prefers_other_clients(self):
        self.screens = {
            "workbuddy": ["busy"], "doubao": ["verified_session_stalled"], "loomy": ["ready"],
        }
        self.assertEqual(self.call(1), "ok")
        self.assertEqual(self.sent, ["loomy"])
        self.assertEqual(self.record(1)["skipped"]["doubao"], "verified_session_stalled")
        self.launched.assert_not_called()

    def test_doubao_recovery_waits_for_normal_quit_and_keeps_client_lock(self):
        self.screens = {key: ["busy"] for key in router.ORDER}
        self.screens["doubao"] = ["verified_session_stalled", "verified_session_stalled", "not_running", "ready"]
        recovered = []

        def inspect(key, mode, payload=None):
            if mode == "recover":
                recovered.append(key)
                with self.assertRaises(router.Locked), router.client_lock(self.state, key):
                    self.fail("recovery did not hold the client lock")
                return {"state": "quit_requested"}
            return self.inspect(key, mode, payload)

        with patch.object(d, "inspect", inspect):
            self.assertEqual(self.call(1), "ok")
        self.assertEqual(recovered, ["doubao"])
        self.launched.assert_called_once_with("doubao")
        self.assertEqual(self.sent, ["doubao"])

    def test_doubao_without_quota_does_not_spend_the_only_launch(self):
        # 2026-12-18: doubao was quit and relaunched, then failed quota, starving loomy.
        self.screens = {key: ["busy"] for key in router.ORDER}
        self.screens["doubao"] = ["verified_session_stalled"]
        self.screens["loomy"] = ["not_running", "not_running", "ready"]
        recovered = []

        def inspect(key, mode, payload=None):
            if mode == "recover":
                recovered.append(key)
                return {"state": "quit_requested"}
            return self.inspect(key, mode, payload)

        def quota(key):
            if key == "doubao":
                raise d.Blocked("没有可确认的当日客户端额度记录")

        with patch.object(d, "inspect", inspect), patch.object(d, "quota", quota):
            self.assertEqual(self.call(1), "ok")
        self.assertEqual(recovered, [])
        self.launched.assert_called_once_with("loomy")
        self.assertEqual(self.sent, ["loomy"])
        self.assertEqual(self.record(1)["skipped"]["doubao"], "quota_unconfirmed")

    def test_stale_pressed_reply_is_collected_and_frees_the_client(self):
        router.write_record(self.t3 / "task-00000000000000aa.json", dict(
            key="workbuddy", token="DX0123456789AB", state="pressed", at=1, thread="old",
        ))
        receipts = []

        def inspect(key, mode, payload=None):
            if mode == "receipt" and payload["token"] == "DX0123456789AB":
                receipts.append(key)
                return {"state": "verified", "text": "late answer"}
            return self.inspect(key, mode, payload)

        with patch.object(d, "inspect", inspect):
            self.assertEqual(self.call(1), "ok")
        self.assertEqual(receipts, ["workbuddy"])
        self.assertEqual(self.sent, ["workbuddy"])
        old = json.loads((self.t3 / "task-00000000000000aa.json").read_text())
        self.assertEqual((old["state"], old["answer"], old["late"]), ("verified", "late answer", True))

    def test_stale_pressed_without_reply_stays_reserved_and_is_never_resent(self):
        router.write_record(self.t3 / "task-00000000000000ab.json", dict(
            key="workbuddy", token="DX0123456789AC", state="pressed", at=1, thread="old",
        ))
        def inspect(key, mode, payload=None):
            if mode == "receipt" and payload["token"] == "DX0123456789AC":
                return {"state": "pending"}
            return self.inspect(key, mode, payload)

        with patch.object(d, "inspect", inspect):
            self.assertEqual(self.call(1), "ok")
        self.assertEqual(self.sent, ["doubao"])
        self.assertEqual(self.record(1)["skipped"], {"workbuddy": "reserved"})
        old = json.loads((self.t3 / "task-00000000000000ab.json").read_text())
        self.assertEqual(old["state"], "pressed")

    def test_settle_skips_records_whose_dispatch_still_holds_the_task_lock(self):
        router.write_record(self.t3 / "task-00000000000000ac.json", dict(
            key="workbuddy", token="DX0123456789AD", state="pressed", at=1,
        ))
        with router.lock(self.t3 / "task-00000000000000ac.lock"):
            d.settle_pending("workbuddy")
        old = json.loads((self.t3 / "task-00000000000000ac.json").read_text())
        self.assertEqual(old["state"], "pressed")

    def test_quota_log_accepts_mixed_line_formats(self):
        log = "\n".join([
            "- 豆包工作（`com.work.pc.doubao`）06:07，今日领取情况无法核实。",
            "- 豆包工作侧栏显示「今日签到领 200 额度」。点击「立即签到」后出现绿色「签到成功」。",
            "- Loomy（`com.loomy.desktop`）今日签到剩余 0，领取失败。",
            "- 千问办公本次实查可用 850.07 积分。",
        ])
        folder = self.base / "quota-log"
        folder.mkdir()
        (folder / (d.time.strftime("%Y-%m-%d") + ".md")).write_text(log)
        with patch("config.quota_log_dir", return_value=folder):
            self.real_quota("doubao")
            self.real_quota("qwen")
            for key in ("loomy", "workbuddy"):
                with self.assertRaises(d.Blocked):
                    self.real_quota(key)

    real_quota = staticmethod(d.quota)

    def test_self_activating_cold_start_is_rechecked_without_hiding_foreground(self):
        self.screens = {key: ["busy"] for key in router.ORDER}
        self.screens["doubao"] = ["not_running", "not_running", "not_hidden_or_busy", "ready"]
        self.launched.return_value = "not_hidden_or_busy"
        def inspect(key, mode, payload=None):
            if key == "doubao" and mode == "prepare":
                return {"state": "not_hidden_or_busy"}
            return self.inspect(key, mode, payload)

        with patch.object(d, "inspect", inspect):
            self.assertEqual(self.call(1), "ok")
        self.launched.assert_called_once_with("doubao")
        self.assertEqual(self.sent, ["doubao"])

    def test_workbuddy_short_draft_cleanup_is_authorized_only_after_a_current_failed_write(self):
        screen = dict(state="check_draft", draftCharacters=2, clientStartedAt=900)
        self.assertFalse(d.clears_recent_short_draft(screen))
        router.write_record(self.t3 / "task-prior.json", dict(
            key="workbuddy", state="draft_changed", dispatchStage="draft",
            clientStartedAt=900, at=990,
        ))
        with patch.object(d.time, "time", return_value=1000):
            self.assertTrue(d.clears_recent_short_draft(screen))
            self.assertTrue(d.clears_recent_short_draft(dict(screen, clientStartedAt=900.000001)))
            self.assertFalse(d.clears_recent_short_draft(dict(screen, draftCharacters=3)))
            self.assertFalse(d.clears_recent_short_draft(dict(screen, clientStartedAt=950)))

    def test_no_replay_and_pending(self):
        self.answer = {"state": "not_running"}
        with self.assertRaises(d.Blocked):
            self.call(1)
        with self.assertRaises(d.Blocked):
            self.call(1)
        self.answer = {"state": "verified", "text": "late"}
        self.call(2)
        # The late reply is collected read-only, so workbuddy is free again without a resend.
        self.assertEqual(self.sent, ["workbuddy", "workbuddy"])
        first = self.record(1)
        self.assertEqual((first["state"], first["answer"], first["late"]), ("verified", "late", True))
        d.execute("workbuddy", "DS_READ_0000000000000001", "test", NoDelay())
        self.call(3)
        self.assertEqual(self.sent[-1], "workbuddy")

    def test_studio_reservation_and_order(self):
        (self.state / "channel.json").write_text('{"active":"doubao"}')
        folder = self.state / "relay"
        folder.mkdir()
        (folder / ("job-" + "a" * 32 + ".json")).write_text(
            '{"channel":"doubao","state":"pressed"}'
        )
        self.screens["trae"] = ["needs_local_cdp"]
        with router.client_lock(self.state, "loomy"):
            self.call(1, "doubao")
        self.assertEqual(self.sent, ["phanthy"])
        self.assertEqual(self.checked, ["trae", "phanthy"])
        self.assertEqual(d.resolve_active(), "doubao")
        self.launched.assert_not_called()

    def test_pinned_probe_and_errors(self):
        self.screens["workbuddy"] = ["busy"]
        with self.assertRaises(d.Blocked):
            d.execute(
                "workbuddy", "DS_VERIFY_workbuddy_123456ABCDEF", "test", NoDelay()
            )
        for reason in (
            "model_unconfirmed",
            "login_required",
            "rate_limited",
            "adapter_unconfirmed",
        ):
            with self.subTest(reason=reason):
                self.screens["workbuddy"] = [reason]
                with ExitStack() as lock_stack:
                    for other in router.ORDER:
                        if other != "workbuddy":
                            lock_stack.enter_context(router.client_lock(self.state, other))
                    with self.assertRaisesRegex(d.Blocked, reason):
                        self.call(1)
        self.assertEqual(set(self.checked), {"workbuddy"})
        self.assertFalse(self.sent)

    def test_preflight_checks_continue_to_next_client(self):
        self.screens = {
            "workbuddy": ["model_unconfirmed"],
            "doubao": ["rate_limited"],
            "loomy": ["login_required"],
            "trae": ["needs_local_cdp"],
        }
        self.assertEqual(self.call(1), "ok")
        self.assertEqual(self.sent, ["phanthy"])
        self.assertEqual(
            self.record(1)["skipped"],
            {key: states[0] for key, states in self.screens.items()},
        )
        self.assertEqual(d.resolve_active(), "workbuddy")

    def test_prepare_background_client_and_recheck_before_sending(self):
        operations = []

        def inspect(key, mode, payload=None):
            operations.append((key, mode))
            if key == "doubao" and mode == "prepare":
                return {"state": "ready", "deepSeek": True}
            return self.inspect(key, mode, payload)

        self.screens = {
            "workbuddy": ["busy"],
            "doubao": ["not_hidden_or_busy", "check_draft"],
        }
        with patch.object(d, "inspect", inspect):
            self.assertEqual(self.call(1), "ok")
        self.assertEqual(
            [mode for key, mode in operations if key == "doubao"],
            ["check", "prepare", "check", "quit_idle"],
        )
        self.assertEqual(self.record(1)["skipped"]["doubao"], "check_draft")
        self.assertEqual(self.sent, ["loomy"])

    def test_phanthy_default_model_is_rechecked_before_selection(self):
        operations = []
        self.screens = {
            "workbuddy": ["busy"], "doubao": ["busy"], "loomy": ["busy"],
            "trae": ["needs_local_cdp"], "phanthy": ["model_reset_to_default", "ready"],
        }

        def inspect(key, mode, payload=None):
            operations.append((key, mode))
            if key == "phanthy" and mode == "prepare":
                return {"state": "ready", "deepSeek": True}
            return self.inspect(key, mode, payload)

        with patch.object(d, "inspect", inspect):
            self.assertEqual(self.call(1), "ok")
        self.assertEqual(
            [mode for key, mode in operations if key == "phanthy"],
            ["check", "prepare", "check", "send", "receipt", "quit_idle"],
        )

    def test_retry_confirmed_unsent_task_after_client_is_hidden(self):
        self.screens = {
            "workbuddy": ["not_idle_home"],
            "doubao": ["new_task_unavailable"],
            "loomy": ["check_draft"],
            "trae": ["needs_local_cdp"],
            "phanthy": ["not_hidden_or_busy"],
            "qwen": ["needs_local_cdp"],
            **{k: ["remote_unreachable"] for k in router.REMOTE_2G},
        }
        prepare_result = "hide_unconfirmed"

        def inspect(key, mode, payload=None):
            if key == "phanthy" and mode == "prepare":
                return {"state": prepare_result, "deepSeek": True}
            return self.inspect(key, mode, payload)

        with patch.object(d, "inspect", inspect):
            with self.assertRaisesRegex(d.Blocked, "hide_unconfirmed"):
                self.call(1)
            self.assertFalse(self.sent)
            self.assertFalse((self.t3 / "task-0000000000000001.json").exists())
            status = d.local_status("test")
            self.assertIn("PhanthyWork 未确认窗口已收起", status)
            self.assertIn("TRAE CN 缺少本机连接", status)
            self.assertIn("Loomy 输入框或发送按钮状态未通过空白检查", status)

            prepare_result = "ready_new_task"
            self.screens["phanthy"].append("ready_new_task")
            self.assertEqual(self.call(1), "ok")
            self.assertEqual(self.sent, ["phanthy"])

    def test_auto_routes_again_only_after_proven_stop_before_input(self):
        writes = []

        def inspect(key, mode, payload=None):
            if key == "workbuddy" and mode == "send":
                return {"state": "focus_unconfirmed", "dispatchStage": "before_input"}
            if mode == "send":
                writes.append(key)
            return self.inspect(key, mode, payload)

        with patch.object(d, "inspect", inspect):
            self.assertEqual(self.call(1), "ok")
        self.assertEqual(writes, ["doubao"])
        self.assertEqual(self.record(1)["skipped"], {"workbuddy": "focus_unconfirmed"})

        def draft(key, mode, payload=None):
            if mode == "send":
                writes.append(key)
                return {"state": "focus_unconfirmed", "dispatchStage": "draft"}
            return self.inspect(key, mode, payload)

        with patch.object(d, "inspect", draft), self.assertRaisesRegex(d.Blocked, "未点击发送"):
            self.call(2)
        self.assertEqual(writes, ["doubao", "workbuddy"])
        self.assertEqual(self.record(2)["state"], "focus_unconfirmed")

    def test_confirmed_unsent_retry_is_bound_to_original_body(self):
        self.screens = {
            key: ["check_draft"] for key in router.ORDER if key != "workbuddy"
        }

        def stop(key, mode, payload=None):
            if mode == "send":
                return {"state": "check_draft", "dispatchStage": "before_input"}
            return self.inspect(key, mode, payload)

        with patch.object(d, "inspect", stop), self.assertRaises(d.Blocked):
            self.call(1)
        self.assertEqual(self.record(1)["state"], "confirmed_unsent")
        with self.assertRaisesRegex(d.Blocked, "禁止重发"):
            d.execute(
                "workbuddy", "DS_TASK_0000000000000001\n不同正文\nDS_END", "test", NoDelay()
            )
        self.assertEqual(self.call(1), "ok")
        self.assertEqual(self.sent, ["workbuddy"])

    def test_verified_reply_can_be_read_with_original_client_busy(self):
        self.assertEqual(self.call(1), "ok")
        self.assertEqual((self.t3 / "task-0000000000000001.json").stat().st_mode & 0o777, 0o600)
        with (
            router.client_lock(self.state, "workbuddy"),
            patch.object(d, "inspect", side_effect=AssertionError("client inspected")),
        ):
            self.assertEqual(
                d.execute("workbuddy", "DS_READ_0000000000000001", "read", NoDelay()), "ok"
            )

    def test_project_and_legacy_grant(self):
        root = self.base / "demo"
        root.mkdir()
        file = root / "a.py"
        file.write_text("value = 2")
        self.screens["workbuddy"] = ["not_hidden_or_busy"]
        self.answer["text"] = json.dumps({"path": "a.py", "old": "2", "new": "3"})

        def project(routes):
            uid = scope.issue(str(root), "workbuddy", "edit", [], "a.py", routes=routes)
            d.execute("workbuddy", f"DS_PROJECT_{uid}\nedit\nDS_END", "test", NoDelay())

        with self.assertRaises(d.Blocked):
            project(None)
        project(router.ORDER)
        self.assertEqual(self.sent, ["doubao"])
        self.assertEqual(file.read_text(), "value = 3")

    def test_non_idle_cold_start_falls_through_once_on_same_host(self):
        self.screens = {key: ["not_running"] for key in router.ORDER}

        def start(key):
            if key == "workbuddy":
                self.screens[key] = ["not_idle_home"]
            elif key == "doubao":
                self.screens[key] = ["ready"]
            return "started"

        clock = iter([0, 20, 21, 22, 23, 24, 25, 26])
        with (
            patch.object(router, "launch", side_effect=start) as launch,
            patch.object(router.time, "monotonic", side_effect=lambda: next(clock, 26)),
        ):
            self.assertEqual(self.call(31), "ok")
            self.assertEqual([c.args[0] for c in launch.call_args_list], ["workbuddy", "doubao"])
        self.assertEqual(self.sent, ["doubao"])
        self.assertEqual(self.record(31)["skipped"]["workbuddy"], "not_idle_home")

    def test_2g_cold_start_waits_for_transient_needs_local_cdp(self):
        self.screens = {key: ["busy"] for key in router.BUNDLES}
        self.screens.update({key: ["not_running"] for key in router.REMOTE_2G})

        def start(key):
            self.screens[key] = ["needs_local_cdp", "needs_local_cdp", "ready"]
            return "started"

        with patch.object(router, "launch", side_effect=start) as launch:
            self.assertEqual(self.call(32), "ok")
            launch.assert_called_once_with("raccoon")
        self.assertEqual(self.sent, ["raccoon"])


if __name__ == "__main__":
    unittest.main()
