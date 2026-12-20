import tempfile
import unittest
from pathlib import Path
from unittest import mock

import quota_tracker


class TestQuotaTracker(unittest.TestCase):
    def test_markdown_table_only_uses_quota_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "2026-12-20.md").write_text(
                "| 客户端 | 当日回执与余额 | 退出核查 |\n"
                "| WorkBuddy | 领取成功，积分余额 591.93 → 691.93。 | 余额待核 |\n"
                "| 豆包工作 | 签到成功，领取 200 额度。 | 有草稿 |\n"
                "| **PhanthyWork** | 钱包可用 / 当前余额 3,927 / 3,927。签到状态待核。 | 未再次领取 |\n"
                "| 千问办公 | 可用 850.07，月赠剩余 50.07。 | 退出未确认 |\n"
                "| TRAE CN | 已领取，后续显示额度不足。 | |\n"
                "- WorkBuddy（二 G）状态待核（page_not_ready）。\n"
                "| Loomy | 余额为 0.50，可用 0.50 积分。 | |\n"
                "- 商汤小浣熊（二 G）状态待核（remote_locked）。\n"
                "| WPS 灵犀 | 余额待核 | 今日已签到 |\n", encoding="utf-8",
            )
            with mock.patch("config.quota_log_dir", return_value=root):
                ordered, _, snapshot = quota_tracker.plan_route(
                    ("workbuddy", "doubao", "loomy", "trae", "phanthy", "qwen"),
                    date="2026-12-20", state_dir=root, prefer_higher_quota=False,
                )
                stale = quota_tracker.read_snapshot(date="2026-12-21", state_dir=root)
            self.assertEqual(ordered, ("workbuddy", "doubao", "loomy", "phanthy", "qwen"))
            self.assertEqual(snapshot["workbuddy"]["balance"], 691.93)
            self.assertEqual(snapshot["phanthy"]["balance"], 3927)
            self.assertEqual(snapshot["qwen"]["balance"], 850.07)
            self.assertEqual(snapshot["loomy"]["balance"], 0.50)
            self.assertTrue(snapshot["trae"]["exhausted"])
            self.assertFalse(snapshot["lingxi"]["available"])
            self.assertFalse(snapshot["raccoon"]["available"])
            self.assertFalse(stale["workbuddy"]["available"])

    def test_parses_balances_and_ranks_higher_quota_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log_dir = tmp_path / "logs"
            state_dir = tmp_path / "state"
            log_dir.mkdir()
            (log_dir / "2026-12-19.md").write_text(
                "\n".join(
                    [
                        "- WorkBuddy：复查余额 591.93，今日已领取。",
                        "- 豆包工作：今日签到领 200 额度，签到成功。",
                        "- Loomy：今日签到 余 5,000，今日已签到。",
                        "- PhanthyWork：钱包积分 3,728 / 3,728，今日已领 300 积分。",
                        "- 千问办公：余额为 0，已耗尽。",
                        "- 商汤小浣熊：可用积分: 6241（今日已打卡）。",
                    ]
                ),
                encoding="utf-8",
            )
            with mock.patch("config.quota_log_dir", return_value=log_dir):
                ordered, skipped, snap = quota_tracker.plan_route(
                    ("workbuddy", "doubao", "loomy", "phanthy", "qwen", "raccoon"),
                    date="2026-12-19",
                    state_dir=state_dir,
                )
            self.assertEqual(ordered, ("loomy", "phanthy", "workbuddy", "doubao", "raccoon"))
            self.assertEqual(skipped, {"qwen": "quota_exhausted"})
            self.assertEqual(snap["loomy"]["balance"], 5000.0)
            self.assertEqual(snap["phanthy"]["balance"], 3728.0)

            quota_tracker.record_usage("loomy", outcome="verified", task_id="task-1", date="2026-12-19", state_dir=state_dir)
            with mock.patch("config.quota_log_dir", return_value=log_dir):
                snap2 = quota_tracker.read_snapshot(date="2026-12-19", state_dir=state_dir)
            self.assertEqual(snap2["loomy"]["dispatchesToday"], 1)
            self.assertEqual(snap2["loomy"]["dispatchesTotal"], 1)


if __name__ == "__main__":
    unittest.main()
