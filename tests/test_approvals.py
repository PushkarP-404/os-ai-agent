"""Signed single-use approvals, from the remote queue through the broker check."""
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

import approvals  # noqa: E402
from harness_privileged import check_approval  # noqa: E402
from harness_v2 import PolicyEngine, PrivilegedToolClient, ToolExecutor, ToolResult  # noqa: E402
from remote_api import TaskQueue  # noqa: E402

KEY = b"a" * 32
ARGS = {"path": "/tmp/elenchus-approval-test.txt"}
TASK = "c" * 24


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.key_file = os.path.join(self.tmp, "approval.key")
        self.used = os.path.join(self.tmp, "used")

    def write_key(self):
        with open(self.key_file, "wb") as fh:
            fh.write(KEY)

    def check(self, token, tool="file.delete", args=ARGS):
        return check_approval(tool, args, token, self.key_file, self.used)


class TestBrokerApproval(Base):
    def test_valid_once_only(self):
        self.write_key()
        token = approvals.create(KEY, TASK, "file.delete", ARGS)
        self.assertIsNone(self.check(token))
        self.assertIn("already used", self.check(token))

    def test_refusals(self):
        self.write_key()
        good = approvals.create(KEY, TASK, "file.delete", ARGS)
        for token, kwargs in (
            (None, {}),
            (good, {"args": {"path": "/tmp/other"}}),
            (good, {"tool": "dir.remove"}),
            (dict(good, task="d" * 24), {}),
            (approvals.create(b"z" * 32, TASK, "file.delete", ARGS), {}),
            (approvals.create(KEY, TASK, "file.delete", ARGS, lifetime=-5), {}),
            (approvals.create(KEY, TASK, "file.delete", ARGS, lifetime=86400), {}),
            ({"nonce": "../x"}, {}),
        ):
            with self.subTest(token=token, kwargs=kwargs):
                self.assertIsNotNone(self.check(token, **kwargs))

    def test_without_key_tokens_are_refused_and_behaviour_is_unchanged(self):
        self.assertIsNone(self.check(None))
        self.assertIsNotNone(self.check(approvals.create(KEY, TASK, "file.delete", ARGS)))


class TestRemoteApprovalFlow(Base):
    def setUp(self):
        super().setUp()
        self.write_key()
        self.executed = []
        self.real = PrivilegedToolClient.run
        test = self

        def fake_broker(client, tool, args, caller=None, approval=None, verify_only=False):
            reason = test.check(approval, tool, args)
            if reason:
                return ToolResult(False, reason, exit_code=126)
            if not verify_only:
                test.executed.append(tool)
                if tool == "file.delete" and os.path.exists(args["path"]):
                    os.unlink(args["path"])
            return ToolResult(True, "ok")

        PrivilegedToolClient.run = fake_broker
        self.real_proxied = ToolExecutor._proxied  # act as the unprivileged user
        ToolExecutor._proxied = lambda ex, tool: tool in PolicyEngine.CHANGE and ex.privileged is not None
        self.queue = TaskQueue(self.tmp, "ASSIST", lambda p: "")
        self.queue.submit(TASK, "delete " + ARGS["path"])
        self.queue.run_next()

    def tearDown(self):
        PrivilegedToolClient.run = self.real
        ToolExecutor._proxied = self.real_proxied

    def pending(self):
        task = self.queue.get(TASK)
        self.assertEqual(task["state"], "awaiting_approval")
        return task["result"]["approval"]

    def test_approved_step_runs(self):
        wanted = self.pending()
        self.assertEqual(self.executed, [])
        token = approvals.create(KEY, TASK, wanted["tool"], wanted["args"])
        self.assertTrue(self.queue.approve(TASK, token))
        self.queue.run_next()
        self.assertIn("file.delete", self.executed)
        task = self.queue.get(TASK)
        self.assertEqual((task["state"], task["result"]["status"]), ("finished", "SUCCEEDED"))

    def test_forged_approval_does_not_run(self):
        wanted = self.pending()
        token = approvals.create(b"z" * 32, TASK, wanted["tool"], wanted["args"])
        self.queue.approve(TASK, token)
        self.queue.run_next()
        self.assertNotIn("file.delete", self.executed)
        result = self.queue.get(TASK)["result"]
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("does not match", result["reason"])

    def test_approval_for_another_task_rejected(self):
        wanted = self.pending()
        token = approvals.create(KEY, "d" * 24, wanted["tool"], wanted["args"])
        self.assertFalse(self.queue.approve(TASK, token))


if __name__ == "__main__":
    unittest.main()
