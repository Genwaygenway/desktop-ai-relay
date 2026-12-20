"""Offline tests. No GUI, network, or real task records."""

import io
import json
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

import desktop as d
import electron

TASK = "DS_TASK_cafe1234cafe1234\n只分析这段文字。\nDS_END"
PROBE = "DS_VERIFY_loomy_012345ABCDEF"


class TestElectron(unittest.TestCase):
    def test_ambiguous_pages_are_never_connected(self):
        pages = [{"type": "page"}, {"type": "page"}]
        connection = Mock()
        connection.getresponse.return_value = io.StringIO(json.dumps(pages))
        with (
            patch.object(electron.http.client, "HTTPConnection", return_value=connection),
            patch.object(electron.websocket, "create_connection") as connect,
        ):
            with self.assertRaisesRegex(electron.PageUnavailable, "ambiguous_window"):
                list(electron.pages(43123))
        connect.assert_not_called()
        connection.close.assert_called_once_with()

    def test_empty_target_list_is_distinct_from_ambiguous_window(self):
        connection = Mock()
        connection.getresponse.return_value = io.StringIO("[]")
        with patch.object(electron.http.client, "HTTPConnection", return_value=connection):
            with self.assertRaisesRegex(electron.PageUnavailable, "page_not_ready"):
                list(electron.pages(43123))

    def test_visible_non_debug_client_reports_missing_connection(self):
        executable = electron.CLIENTS["qwen"][1]
        with patch.object(electron.subprocess, "check_output", side_effect=[
            "123 visible\n", executable + " --normal-start\n",
        ]):
            self.assertIsNone(electron.endpoint("qwen"))

    def test_visible_debug_client_reports_busy(self):
        executable = electron.CLIENTS["qwen"][1]
        command = executable + " --remote-debugging-address=127.0.0.1 --remote-debugging-port=43123"
        with patch.object(electron.subprocess, "check_output", side_effect=[
            "123 visible\n", command, "n127.0.0.1:43123\n",
        ]):
            self.assertEqual(electron.endpoint("qwen"), "busy")

    def test_pre_input_and_post_input_failures_are_distinguishable(self):
        payload = {"token": "DXABCDEFABCDEF", "prompt": "测试 ABCDEFABCDEF"}
        for key in ("trae", "qwen"):
            with self.subTest(key=key):
                socket = Mock()
                with (
                    patch.object(electron, "endpoint", return_value=("123", 43123)),
                    patch.object(electron, "pages", return_value=[socket]),
                    patch.object(electron.time, "sleep"),
                    patch.object(electron, "call") as rpc,
                    patch.object(electron, "ev", side_effect=["ready", "focus_failed"]),
                ):
                    report = electron.run(key, "send", payload)
                self.assertEqual(report["dispatchStage"], "before_input")
                rpc.assert_not_called()
                socket.close.assert_called_once_with()

                with (
                    patch.object(electron, "endpoint", return_value=("123", 43123)),
                    patch.object(electron, "pages", return_value=[socket]),
                    patch.object(electron.time, "sleep"),
                    patch.object(electron, "call") as rpc,
                    patch.object(electron, "ev", side_effect=["ready", "ready", "write_unconfirmed"]),
                ):
                    report = electron.run(key, "send", payload)
                self.assertEqual(report["dispatchStage"], "draft")
                rpc.assert_called_once_with(socket, "Input.insertText", text=payload["prompt"])

    def test_verified_previous_conversation_can_be_prepared_in_place(self):
        previous = "DZABCDEFABCDEF"
        socket = Mock()
        with (
            patch.object(electron, "endpoint", return_value=("123", 43123)),
            patch.object(electron, "pages", return_value=[socket]),
            patch.object(electron, "call") as rpc,
            patch.object(electron, "ev", side_effect=["not_idle_home", True]) as evaluate,
        ):
            report = electron.run("qwen", "check", {"previous": previous})
        self.assertEqual(report, {"state": "ready_new_task", "deepSeek": True})
        self.assertTrue(evaluate.call_args.args[1].endswith(f'["{previous}", false, false])'))
        rpc.assert_not_called()


class TestProvider(unittest.TestCase):
    def test_cdp_prefers_the_latest_verified_receipt_across_both_entry_points(self):
        with TemporaryDirectory() as directory:
            studio = Path(directory)
            state = studio / "state"
            relay = state / "relay"
            relay.mkdir(parents=True)
            rows = [
                (state / "last-qwen.json", {"end": "DZ111111111111"}),
                (relay / "echo-repair-qwen.json", {
                    "channel": "qwen", "state": "receipt_verified", "token": "AY2222222222",
                }),
                (relay / "echo-pending-qwen.json", {
                    "channel": "qwen", "state": "pressed", "token": "AY3333333333",
                }),
            ]
            for timestamp, (path, record) in enumerate(rows, start=1):
                path.write_text(json.dumps(record))
                os.utime(path, (timestamp, timestamp))
            with patch.multiple(d, STATE=state, STUDIO=studio):
                self.assertEqual(d.latest_cdp_receipt("qwen"), "AY2222222222")

    def test_doubao_multiline_prompt_roundtrip(self):
        body = '第一行\n"第二行"\\路径\t尾部\n' + "审校对比说明 " * 180
        _, payload = d.request("doubao", f"DS_TASK_cafe1234cafe1234\n{body}\nDS_END")
        self.assertNotIn("\n", payload["prompt"])
        self.assertEqual(json.loads(payload["prompt"].split("字符串）：", 1)[1]), body)

    def test_doubao_routed_project_preserves_scope_and_exact_text(self):
        body = "授权摘录\n" + json.dumps({"task": "保持焦点", "files": [
            {"path": "web/compare.js", "first": 3, "source": 'const title = "图像";\nreturn title;\n'}
        ]}, ensure_ascii=False)
        source = f"DS_TASK_cafe1234cafe1234\n{body}\nDS_END"
        with patch.object(d.secrets, "token_hex", return_value="012345abcdef"):
            _, payload = d.request("doubao", source)
        self.assertEqual(payload["token"], "DX012345ABCDEF")
        self.assertNotIn(payload["token"], payload["prompt"])
        self.assertNotIn("\n", payload["prompt"])
        self.assertEqual(json.loads(payload["prompt"].split("字符串）：", 1)[1]), body)

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        (base / "state").mkdir()
        (base / "app").mkdir()
        (base / "app/channel.py").touch()
        self.state = base / "state"
        self.cancel = threading.Event()
        self.calls = []
        self.screen = dict(state="ready", deepSeek=True)
        self.sent = "pressed"
        self.answer = dict(state="verified", text="回稿")

        def fake(key, mode, payload=None):
            self.calls.append(mode)
            if mode == "send":
                self.assertTrue(list(self.state.glob("*.json")))
                return {"state": self.sent}
            return self.screen if mode == "check" else self.answer

        stub = patch.multiple(
            d, STATE=self.state, STUDIO=base, quota=lambda k: None, inspect=fake
        )
        stub.start()
        self.addCleanup(stub.stop)
        waiter = patch.object(
            self.cancel, "wait", side_effect=lambda seconds: self.cancel.is_set()
        )
        waiter.start()
        self.addCleanup(waiter.stop)

    def submit(self, message=TASK, key="workbuddy"):
        return d.execute(key, message, "local-test", self.cancel)

    def test_draft_is_backed_up_before_a_clear_and_only_the_same_draft_is_retried(self):
        old = {"state": "draft_saved_snapshot", "draft": "旧草稿", "pid": "123", "launch": "45.6"}
        calls = []

        def inspect(key, mode, payload=None):
            calls.append(mode)
            if mode == "draft_snapshot":
                return old
            backup = next((self.state / "draft-backups").glob("*.json"))
            self.assertEqual(json.loads(backup.read_text())["draft"], old["draft"])
            self.assertEqual(backup.stat().st_mode & 0o077, 0)
            self.assertEqual(payload["expectedDraft"], old["draft"])
            return {"state": "draft_clear_unconfirmed" if mode == "clear_draft" else "draft_cleared"}

        with patch.object(d, "inspect", side_effect=inspect):
            self.assertEqual(d.clear_client_draft("loomy", keyboard=True)["state"], "draft_cleared")
        self.assertEqual(calls, ["draft_snapshot", "clear_draft", "draft_snapshot", "keyboard_clear"])

    def test_keyboard_send_follows_only_a_confirmed_pre_input_failure(self):
        for stage, expected in (("before_input", True), ("draft", False), ("submit", False)):
            with self.subTest(stage=stage), TemporaryDirectory() as directory:
                path = Path(directory) / "task-123.json"
                payload = {"prompt": "测试", "token": "DXABCDEFABCDEF"}
                def inspect(key, mode, payload):
                    if mode == "send":
                        return {"state": "focus_unconfirmed", "dispatchStage": stage}
                    if mode == "keyboard_send":
                        self.assertEqual(json.loads(path.read_text())["state"], "outcome_unknown")
                        return {"state": "pressed", "dispatchStage": "submit"}
                    return self.answer

                with (
                    patch.object(d, "inspect", side_effect=inspect) as adapter,
                    patch.object(d, "fallback_enabled", return_value=True),
                    patch.object(d, "save_receipt"),
                ):
                    if expected:
                        self.assertEqual(d.deliver("workbuddy", "task-123", payload, path,
                                                   "test", self.cancel, None, None, {}, "digest"), "回稿")
                    else:
                        with self.assertRaises(d.Blocked):
                            d.deliver("workbuddy", "task-123", payload, path,
                                      "test", self.cancel, None, None, {}, "digest")
                self.assertEqual(any(call.args[1] == "keyboard_send" for call in adapter.call_args_list), expected)

    def test_envelopes(self):
        for key in d.CLIENTS:
            msg = f"orchestrator context\nDS_VERIFY_{key}_ABCD12345678\ntrailer"
            name, payload = d.request(key, msg)
            self.assertEqual(name, "verify-" + key)
            self.assertNotIn(payload["token"], payload["prompt"])
            self.assertNotIn("context", payload["prompt"])
        _, p = d.request("workbuddy", "private\n" + TASK + "\ntrailer")
        self.assertNotIn("private", p["prompt"])
        self.assertNotIn("trailer", p["prompt"])

    def test_invalid(self):
        for msg in [
            "普通消息",
            TASK + "\n" + TASK,
            TASK.replace("只分析", "a" * 3600),
            PROBE,
        ]:
            with self.assertRaises(d.Blocked):
                self.submit(msg)
        self.assertEqual([], self.calls)

    def test_status_after_preflight_failure(self):
        self.screen.update(state="model_unconfirmed", deepSeek=False)
        with self.assertRaises(d.Blocked):
            self.submit()
        self.calls.clear()
        for query in ("这个失败查查原因", "查一下失败原因", "为什么报错？", "任务状态"):
            self.assertIn("未能确认选中的是 DeepSeek", self.submit(query))
        self.assertFalse(list(self.state.glob("task-*.json")))
        self.assertEqual(self.calls, [])
        self.screen.update(state="ready", deepSeek=True)
        self.assertEqual(self.submit(), "回稿")
        self.assertIn("已核对", self.submit("进度如何"))
        self.assertEqual(self.calls.count("send"), 1)

    def test_status_is_local_and_thread_scoped(self):
        d.remember_check("other", "phanthy", "model_unconfirmed")
        with patch.object(d, "STUDIO", self.state / "offline"):
            self.assertIn("没有可核对", self.submit("这个失败查查原因"))
        self.assertEqual(self.calls, [])

    def test_status_never_retries_or_exposes_content(self):
        self.sent = "write_unconfirmed"
        with self.assertRaises(d.Blocked):
            self.submit()
        self.calls.clear()
        before = list(self.state.glob("task-*.json"))[0]
        original = before.read_bytes()
        self.assertIn("未点击发送", self.submit("这个失败查查原因"))
        self.assertEqual(original, before.read_bytes())
        for msg in ("查查原因并重发", "任务状态，继续执行", TASK + "\n" + TASK):
            with self.assertRaises(d.Blocked):
                self.submit(msg)
        self.assertEqual(self.calls, [])

    def test_loomy_focus_failure_stops_before_press(self):
        self.sent = "focus_unconfirmed"
        (self.state / "channel.json").write_text('{"active":"loomy"}')
        with self.assertRaisesRegex(d.Blocked, "未点击发送"):
            self.submit(key="loomy")
        self.assertEqual(self.calls.count("send"), 1)
        self.calls.clear()
        self.assertIn("未点击发送", self.submit("任务状态", "loomy"))
        with self.assertRaises(d.Blocked):
            self.submit(key="loomy")
        self.assertEqual(self.calls, [])

    def test_status_uncertain(self):
        self.sent = "outcome_unknown"
        self.answer = {"state": "not_running"}
        with self.assertRaises(d.Blocked):
            self.submit()
        self.calls.clear()
        self.assertIn("不要重发", self.submit("查一下状态"))
        self.assertEqual(self.calls, [])

    def test_channels(self):
        with self.assertRaises(d.Blocked):
            self.submit(TASK, "doubao")
        (self.state / "channel.json").write_text('{"active":"paused"}')
        with self.assertRaises(d.Blocked):
            self.submit()
        self.assertEqual([], self.calls)

    def test_draft_or_model(self):
        for state, model in [
            ("check_draft", True),
            ("not_idle_home", True),
            ("ready", False),
            ("needs_local_cdp", False),
        ]:
            self.screen.update(state=state, deepSeek=model)
            with self.assertRaises(d.Blocked):
                self.submit()
        self.assertNotIn("send", self.calls)

    def test_canceled(self):
        self.cancel.set()
        with self.assertRaises(d.Blocked):
            self.submit()
        self.assertNotIn("send", self.calls)

    def test_once(self):
        self.assertEqual(self.submit(), "回稿")
        with self.assertRaises(d.Blocked):
            self.submit()
        self.assertEqual("回稿", self.submit("DS_READ_cafe1234cafe1234"))
        self.assertEqual(self.calls.count("send"), 1)

    def test_uncertain(self):
        self.sent = "outcome_unknown"
        self.answer = {"state": "not_running"}
        with self.assertRaises(d.Blocked):
            self.submit()
        with self.assertRaises(d.Blocked):
            self.submit()
        self.assertEqual(self.calls.count("send"), 1)

    def test_read_legacy_write_unconfirmed_without_resending(self):
        record = self.state / "task-cafe1234cafe1234.json"
        record.write_text(json.dumps(dict(
            state="write_unconfirmed", key="workbuddy", token="DX012345ABCDEF"
        )))
        before = record.read_bytes()
        self.answer = {"state": "pending"}
        with self.assertRaisesRegex(d.Blocked, "未查到匹配"):
            self.submit("DS_READ_cafe1234cafe1234")
        with self.assertRaises(d.Blocked):
            self.submit()
        self.assertEqual(self.calls, ["receipt"])
        self.assertEqual(record.read_bytes(), before)

    def test_expired_submission_can_only_read_original_receipt(self):
        record = self.state / "task-cafe1234cafe1234.json"
        record.write_text(json.dumps(dict(
            state="expired_unconfirmed", key="qwen", token="DX012345ABCDEF",
            dispatchStage="submit", expiredReason="doctor_stale_archive",
        )))
        lookup = "DS_READ_cafe1234cafe1234"
        before = record.read_bytes()
        seen = []

        def missing(key, mode, payload):
            seen.append((key, mode, payload["token"]))
            return {"state": "pending"}

        with patch.object(d, "inspect", side_effect=missing):
            with self.assertRaisesRegex(d.Blocked, "未查到匹配"):
                self.submit(lookup)
            with self.assertRaisesRegex(d.Blocked, "禁止重发"):
                self.submit()
        self.assertEqual(seen, [("qwen", "receipt", "DX012345ABCDEF")])
        self.assertEqual(record.read_bytes(), before)

        with patch.object(d, "inspect", return_value={"state": "verified", "text": "迟到回稿"}) as inspect:
            self.assertEqual(self.submit(lookup), "迟到回稿")
            self.assertEqual(self.submit(lookup), "迟到回稿")
            self.assertEqual(inspect.call_args_list, [
                call("qwen", "receipt", {"challenge": "0", "token": "DX012345ABCDEF"}),
                call("qwen", "quit_idle", None),
            ])
        self.assertEqual(json.loads(record.read_text())["state"], "verified")

    def test_late_echo(self):
        self.answer = {"state": "not_running"}
        with self.assertRaises(d.Blocked):
            self.submit(PROBE, "loomy")
        self.answer = {"state": "verified"}
        check = "DS_RECEIPT_loomy_DX012345ABCDEF"
        self.assertEqual("DX012345ABCDEF", self.submit(check, "loomy"))
        with self.assertRaises(d.Blocked):
            self.submit(PROBE[:-1] + "E", "loomy")
        self.assertEqual(self.calls.count("send"), 1)

    def test_studio_log_alone_insufficient(self):
        (self.state / "relay").mkdir()
        (self.state / "relay/echo-20000101-doubao.json").write_text(
            json.dumps(
                dict(state="receipt_verified", channel="doubao", token="AY1234567890")
            )
        )
        self.answer = dict(state="pending")
        with self.assertRaises(d.Blocked):
            self.submit("DS_CHECK_STUDIO_doubao_20000101", "doubao")
        self.assertEqual(self.calls, ["receipt"])


if __name__ == "__main__":
    unittest.main()
