import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import desktop as d
import project_scope as s


class ProjectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        top = Path(temp.name).resolve()
        self.root = top / "demo"
        self.sub = self.root / "src"
        self.sub.mkdir(parents=True)
        (top / "state").mkdir()
        (top / "app").mkdir()
        (top / "app/channel.py").touch()
        self.target = self.sub / "maths.py"
        self.target.write_text("# not included\ndef add(x,y):\n    return x-y\n")
        self.guide = self.root / "guide.md"
        self.guide.write_text("addition only\n")
        self.other = top / "outside.py"
        self.other.write_text("unchanged\n")
        self.key = "workbuddy"
        self.task = "修正加法"
        self.answer = dict(path="src/maths.py", old="return x-y", new="return x+y")
        self.actions = []
        self.cancel = threading.Event()

        def fake(key, mode, payload=None):
            self.actions.append(mode)
            if mode == "check":
                return dict(state="ready", deepSeek=True)
            if mode == "send":
                self.assertIn("addition only", payload["prompt"])
                self.assertIn("return x-y", payload["prompt"])
                self.assertNotIn("not included", payload["prompt"])
                self.assertNotIn(str(self.root), payload["prompt"])
                return dict(state="pressed")
            return dict(state="verified", text=json.dumps(self.answer))

        for x in [
            patch.object(s, "GRANTS", top / "grants"),
            patch.multiple(
                d, STUDIO=top, STATE=top / "state", quota=lambda k: None, inspect=fake
            ),
            patch.object(self.cancel, "wait", return_value=False),
        ]:
            x.start()
            self.addCleanup(x.stop)

    def issue(self, write="src/maths.py:2-3", reads=None):
        return s.issue(
            str(self.root),
            self.key,
            self.task,
            ["guide.md"] if reads is None else reads,
            write,
        )

    def submit(self, uid, task=None):
        return d.execute(
            self.key,
            "DS_PROJECT_" + uid + "\n" + (task or self.task) + "\nDS_END",
            "demo-thread",
            self.cancel,
        )

    def tearDown(self):
        self.assertEqual(self.other.read_text(), "unchanged\n")

    def test_real_project_edit_and_no_replay(self):
        uid = self.issue()
        self.assertIn("已核对并写入", self.submit(uid))
        self.assertTrue(self.target.read_text().startswith("# not included\n"))
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "import runpy,sys; assert runpy.run_path(sys.argv[1])['add'](2,3)==5",
                str(self.target),
            ],
            check=True,
        )
        with self.assertRaises(d.Blocked):
            self.submit(uid)
        d.execute(self.key, "DS_READ_" + uid, "another-thread", self.cancel)
        self.assertEqual(1, self.actions.count("send"))

    def test_unauthorized_project(self):
        with self.assertRaises(d.Blocked):
            self.submit("a" * 16)
        uid = self.issue()
        with self.assertRaises(d.Blocked):
            self.submit(uid, "其他任务")
        with self.assertRaises(s.Denied):
            s.prepare(uid, self.task, "loomy")
        self.assertEqual(self.actions, [])

    def test_single_json_fence_still_obeys_the_approved_patch(self):
        grant, _ = s.prepare(self.issue(), self.task, self.key)
        fenced = "```json\n" + json.dumps(self.answer) + "\n```"
        with self.assertRaises(ValueError):
            s.apply(grant, "解答如下\n" + fenced)
        self.assertIn("已核对并写入", s.apply(grant, fenced))
        self.assertIn("return x+y", self.target.read_text())

    def test_lexical_escape(self):
        for name in (
            "../outside.py",
            str(self.other),
            "src/../../outside.py",
            "src//maths.py",
            r"..\outside.py",
            ".git/config.py",
            "src/./maths.py",
        ):
            with self.subTest(name=name), self.assertRaises(s.Denied):
                self.issue(name)

    def test_link_escape(self):
        (self.root / "parent").symlink_to(self.root.parent)
        (self.root / "alias.py").symlink_to(self.other)
        os.link(self.other, self.root / "hard.py")
        for name in ("parent/outside.py", "alias.py", "hard.py"):
            with self.subTest(name=name), self.assertRaises((OSError, s.Denied)):
                self.issue(name)
        link = self.root.parent / "rootlink"
        link.symlink_to(self.root)
        with self.assertRaises(OSError):
            s.issue(str(link), self.key, self.task, ["guide.md"], None)

    def test_symlink_swap_after_read(self):
        g, _ = s.prepare(self.issue(), self.task, self.key)
        self.target.rename(self.sub / "original.py")
        self.target.symlink_to(self.other)
        with self.assertRaises((s.Denied, OSError)):
            s.apply(g, json.dumps(self.answer))

    def test_scope_restrictions(self):
        for path in [
            ".env",
            "credentials.py",
            "deploy.sh",
            "deploy.ts",
            "src/secret.ts",
            "token.js",
        ]:
            with self.assertRaises(s.Denied):
                self.issue(path)
        self.target.write_text('password = "fake-value"\n')
        with self.assertRaises(s.Denied):
            self.issue("src/maths.py")

    def test_wrong_path_or_range(self):
        for key, value in [
            ("path", "../outside.py"),
            ("path", "guide.md"),
            ("old", "not included"),
        ]:
            before = self.target.read_bytes()
            original = self.answer.copy()
            self.answer[key] = value
            with self.assertRaises(d.Blocked):
                self.submit(self.issue())
            self.assertEqual(before, self.target.read_bytes())
            self.answer = original

    def test_readonly(self):
        uid = self.issue(None, ["guide.md", "src/maths.py:2-3"])
        before = self.target.read_bytes()
        self.submit(uid)
        self.assertEqual(before, self.target.read_bytes())

    def test_stale(self):
        uid = self.issue()
        self.target.write_text("user edit\n")
        with self.assertRaises(d.Blocked):
            self.submit(uid)
        self.assertEqual(self.actions, [])

    def test_expired(self):
        uid = self.issue()
        with patch.object(s.time, "time", return_value=9_000_000_000):
            with self.assertRaises(d.Blocked):
                self.submit(uid)
        self.assertEqual(self.actions, [])


if __name__ == "__main__":
    unittest.main()
