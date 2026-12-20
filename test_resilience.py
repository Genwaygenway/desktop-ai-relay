"""Fault-injection, circuit-breaker, standalone-mode, doctor & telemetry tests."""

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import config as cfg
import desktop as d
import doctor
import ds_router as router
import remote_2g
import telemetry


class TestConfigAndStandalone(unittest.TestCase):
    def test_env_overrides_file_and_clean_defaults(self):
        with TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "custom.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "remote_host": "win-node",
                        "remote_breaker_sec": 30,
                        "provider_id": "pi_custom",
                        "display_name": "Custom Relay",
                    }
                ),
                encoding="utf-8",
            )
            raw = cfg.load_raw(cfg_file)
            self.assertEqual(cfg.remote_host(raw), "win-node")
            self.assertEqual(cfg.remote_breaker_sec(raw), 30.0)
            self.assertEqual(cfg.provider_id(raw), "pi_custom")
            self.assertEqual(cfg.display_name(raw), "Custom Relay")

            with patch.dict(
                os.environ,
                {"DS_DESKTOP_REMOTE_HOST": "", "DS_DESKTOP_REMOTE_BREAKER_SEC": "7"},
                clear=False,
            ):
                self.assertEqual(cfg.remote_host(raw), "")
                self.assertEqual(cfg.remote_breaker_sec(raw), 7.0)

    def test_standalone_studio_resolves_without_external_volume(self):
        standalone = BASE / "state" / "standalone-studio"
        with patch.object(d, "STUDIO", standalone):
            active = d.resolve_active()
            self.assertIn(active, d.CLIENTS)


class TestRemoteCircuitBreaker(unittest.TestCase):
    def setUp(self):
        remote_2g.reset_breaker()

    def tearDown(self):
        remote_2g.reset_breaker()

    def test_disabled_when_remote_host_empty(self):
        with patch.object(remote_2g, "HOST", ""):
            res = remote_2g._run_remote("raccoon", "check")
            self.assertEqual(res["state"], "remote_disabled")
            send_res = remote_2g._run_remote("raccoon", "send", {"text": "hi"})
            self.assertEqual(send_res["state"], "remote_disabled")
            self.assertEqual(send_res["dispatchStage"], "before_input")

    def test_ssh_255_trips_breaker_and_short_circuits_next_calls(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 255, "", "Connection refused")

        with (
            patch.object(remote_2g, "HOST", "test-win-host"),
            patch.object(remote_2g, "BREAKER_SEC", 20.0),
            patch.object(remote_2g.subprocess, "run", side_effect=fake_run),
        ):
            r1 = remote_2g._run_remote("raccoon", "check")
            self.assertEqual(r1["state"], "remote_unreachable")
            self.assertNotIn("circuitOpen", r1)

            # Subsequent remote channels must short-circuit without spawning SSH.
            r2 = remote_2g._run_remote("lingxi", "check")
            self.assertEqual(r2["state"], "remote_unreachable")
            self.assertTrue(r2.get("circuitOpen"))

            r3 = remote_2g._run_remote("officeace", "launch")
            self.assertEqual(r3["state"], "remote_unreachable")
            self.assertTrue(r3.get("circuitOpen"))
            self.assertEqual(len(calls), 1)

    def test_send_timeout_never_trips_breaker_and_returns_outcome_unknown(self):
        with (
            patch.object(remote_2g, "HOST", "test-win-host"),
            patch.object(
                remote_2g.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(cmd=["ssh"], timeout=10),
            ),
        ):
            res = remote_2g._run_remote("raccoon", "send", {"text": "hi"})
            self.assertEqual(res["state"], "outcome_unknown")
            self.assertFalse(remote_2g._breaker_open())


class TestDoctorAndTelemetry(unittest.TestCase):
    def test_doctor_archives_only_stale_unlocked_pending_records(self):
        with TemporaryDirectory() as tmp:
            t3 = Path(tmp) / "t3"
            studio_state = Path(tmp) / "studio" / "state"
            t3.mkdir(parents=True)
            studio_state.mkdir(parents=True)
            now = 1_800_000_000.0

            # Stale unlocked record (5 hours old) -> must be archived.
            stale_path = t3 / "task-0000000000000001.json"
            router.write_record(
                stale_path,
                {"key": "trae", "state": "pressed", "at": now - 5 * 3600},
            )
            # Fresh pending record (10 minutes old) -> must stay untouched.
            fresh_path = t3 / "task-0000000000000002.json"
            router.write_record(
                fresh_path,
                {"key": "qwen", "state": "pressed", "at": now - 600},
            )
            # Stale record whose client lock IS currently held -> must stay untouched.
            held_path = t3 / "task-0000000000000003.json"
            router.write_record(
                held_path,
                {"key": "loomy", "state": "pressed", "at": now - 6 * 3600},
            )

            with router.client_lock(studio_state, "loomy"):
                found = doctor.find_stale_pending(t3, studio_state, max_age_hours=2.0, now=now)
                self.assertEqual([x["file"] for x in found], ["task-0000000000000001.json"])

                archived = doctor.archive_stale_pending(t3, studio_state, max_age_hours=2.0, now=now)
                self.assertEqual(len(archived), 1)
                self.assertEqual(archived[0]["client"], "trae")

            self.assertEqual(router.read_json_safe(stale_path)["state"], "expired_unconfirmed")
            self.assertEqual(router.read_json_safe(fresh_path)["state"], "pressed")
            self.assertEqual(router.read_json_safe(held_path)["state"], "pressed")
            self.assertFalse(router.pending(studio_state, t3, "trae"))
            self.assertTrue(router.pending(studio_state, t3, "qwen"))

    def test_telemetry_sanitizes_sensitive_fields_and_paths(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp)
            secret_prompt = "TOP_SECRET_PROMPT_DO_NOT_LOG"
            telemetry.emit(
                "dispatch_test",
                state_dir=state,
                client="raccoon",
                host="remote",
                state="verified",
                elapsedMs=1234,
                prompt=secret_prompt,
                token="sk-live-secret",
                reason=f"path={Path.home()}/private/file",
            )
            log_file = state / "events.jsonl"
            self.assertTrue(log_file.is_file())
            self.assertEqual(log_file.stat().st_mode & 0o777, 0o600)
            raw = log_file.read_text(encoding="utf-8")
            self.assertNotIn(secret_prompt, raw)
            self.assertNotIn("sk-live-secret", raw)
            self.assertNotIn(str(Path.home()), raw)
            events = telemetry.read_recent(state_dir=state, limit=5)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["client"], "raccoon")


if __name__ == "__main__":
    unittest.main()
