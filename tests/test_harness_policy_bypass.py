"""Regression tests: command.argv and the root broker must not bypass policy."""
import os
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent-daemon"))
for _name in ("grp", "pwd"):  # POSIX-only; stubbed so the checks run on Windows
    try:
        __import__(_name)
    except ImportError:
        sys.modules[_name] = types.ModuleType(_name)

from harness_privileged import check_request  # noqa: E402
from harness_v2 import Harness, JobStore, Plan, PolicyEngine, Step  # noqa: E402

BYPASSES = [
    ["sh", "-c", "rm -rf /etc"], ["bash", "-c", "true"], ["python3", "-c", "pass"],
    ["find", "/etc", "-delete"], ["find", "/", "-exec", "rm", "{}", ";"],
    ["sed", "-i", "s/a/b/", "/etc/passwd"], ["curl", "-o", "/etc/x", "http://x"],
    ["apk", "add", "x"], ["docker", "run", "x"], ["/tmp/ls"], ["/bin/rm", "x"],
    ["date", "-s", "2000-01-01"], ["hostname", "evil"], ["ss", "-K"],
]


def argv_step(argv):
    return Step("cmd", "run", "command.argv", {"argv": argv}, [], "read_only")


class TestArgvPolicy(unittest.TestCase):
    def test_mutating_argv_is_not_auto_allowed(self):
        for argv in BYPASSES:
            for mode, expected in (("READ_ONLY", "DENY"), ("SUGGEST", "SUGGEST"),
                                   ("ASSIST", "REQUIRE_APPROVAL")):
                with self.subTest(argv=argv, mode=mode):
                    self.assertEqual(PolicyEngine().decide(mode, argv_step(argv))[0], expected)

    def test_read_only_argv_still_allowed(self):
        for argv in (["ls", "-la"], ["find", "/etc", "-name", "x"], ["uptime"], ["ss", "-tulnp"]):
            with self.subTest(argv=argv):
                self.assertEqual(PolicyEngine().decide("READ_ONLY", argv_step(argv))[0], "ALLOW")


class TestHarnessPaths(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.marker = os.path.join(self.tmp, "marker")
        self.write = ["python3", "-c", f"open({self.marker!r}, 'w').close()"]
        caller = {"user": "t", "home": self.tmp, "cwd": self.tmp}
        store = JobStore(self.tmp, "job", lambda *a, **k: None)
        store.create("x", "ASSIST", caller)
        self.harness = Harness(store, caller, "ASSIST", lambda p: "")

    def test_parallel_batch_respects_policy(self):
        plan = Plan("g", [{"description": "d", "tool": "system.info", "args": {}}],
                    [argv_step(self.write)])
        self.harness._execute_plan(plan, set(), [])
        self.assertFalse(os.path.exists(self.marker))

    def test_verifiers_and_criteria_cannot_mutate(self):
        check = {"description": "d", "tool": "command.argv", "args": {"argv": self.write}}
        self.assertFalse(self.harness._verify(Step("s", "p", "system.info", {}, [check]))[0])
        self.assertFalse(self.harness._final_criteria(Plan("g", [check], []))[0])
        self.assertFalse(os.path.exists(self.marker))


class TestBroker(unittest.TestCase):
    def test_refused(self):
        for tool, args in (
            ("command.argv", {"argv": ["id"]}),
            ("shell.script", {"code": "id"}),
            ("file.write", {"path": "/etc/passwd"}),
            ("file.write", {"path": "/home/../etc/passwd"}),
            ("file.write", {"path": "relative"}),
            ("file.move", {"src": "/tmp/a", "dst": "/etc/a"}),
            ("email.send", {"attachments": ["/etc/shadow"]}),
            ("app.launch", {"app": "sh"}),
        ):
            with self.subTest(tool=tool, args=args):
                self.assertIsNotNone(check_request(tool, args))

    def test_accepted(self):
        self.assertIsNone(check_request("file.write", {"path": "/tmp/ok.txt"}))
        self.assertIsNone(check_request("service.restart", {"name": "sshd"}))


if __name__ == "__main__":
    unittest.main()
