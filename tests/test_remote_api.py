"""Remote task API: authentication, replay, queue persistence and mode limits."""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent-daemon"))
from remote_api import TaskQueue, check_bind_address, make_server  # noqa: E402
from remote_client import request  # noqa: E402

KEY = b"k" * 32


class TestRemoteApi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.queue = TaskQueue(self.tmp, "ASSIST", lambda p: "")
        self.server = make_server("127.0.0.1", 0, KEY, self.queue)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def submit(self, intent, key=KEY):
        return request(self.url, key, "POST", "/tasks", json.dumps({"intent": intent}).encode())

    def test_submit_run_and_report(self):
        code, data = self.submit("show system info")
        self.assertEqual(code, 202)
        self.assertTrue(self.queue.run_next())
        code, task = request(self.url, KEY, "GET", f"/tasks/{data['id']}")
        self.assertEqual((code, task["state"]), (200, "finished"))
        self.assertTrue(task["result"]["steps"])

    def test_wrong_key_rejected(self):
        self.assertEqual(self.submit("show system info", b"x" * 32)[0], 401)
        self.assertFalse(self.queue.run_next())

    def test_replay_rejected_even_after_restart(self):
        captured = {}
        real = urllib.request.urlopen

        def spy(req, **kw):
            captured["req"] = req
            return real(req, **kw)

        urllib.request.urlopen = spy
        try:
            self.assertEqual(self.submit("show system info")[0], 202)
        finally:
            urllib.request.urlopen = real
        for restart in (False, True):
            if restart:
                self.tearDown()
                self.setUp_same_dir()
            old = captured["req"]
            replay = urllib.request.Request(self.url + "/tasks", data=old.data,
                                            headers=dict(old.header_items()), method="POST")
            replay.remove_header("Host")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                real(replay, timeout=5)
            self.assertEqual(ctx.exception.code, 409)

    def setUp_same_dir(self):
        tmp = self.tmp
        self.setUp()
        self.server.shutdown()
        self.server.server_close()
        self.queue = TaskQueue(tmp, "ASSIST", lambda p: "")
        self.server = make_server("127.0.0.1", 0, KEY, self.queue)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def test_sender_cannot_escalate_mode(self):
        target = "/tmp/elenchus-remote-test.txt"
        _, data = self.submit(f"/apply delete {target}")
        self.queue.run_next()
        task = self.queue.get(data["id"])
        self.assertEqual(task["mode"], "ASSIST")
        self.assertEqual(task["result"]["status"], "NEEDS_APPROVAL")

    def test_queued_survives_restart_and_running_is_not_rerun(self):
        self.queue.submit("a" * 24, "show system info")
        self.queue.submit("b" * 24, "show system info")
        self.queue._update("a" * 24, state="running")
        again = TaskQueue(self.tmp, "ASSIST", lambda p: "")
        self.assertEqual(again.get("a" * 24)["state"], "interrupted")
        self.assertEqual(again.get("b" * 24)["state"], "queued")

    def test_cancel_queued(self):
        _, data = self.submit("show system info")
        request(self.url, KEY, "POST", f"/tasks/{data['id']}/cancel")
        self.assertFalse(self.queue.run_next())

    def test_unsafe_configuration_refused(self):
        for host in ("0.0.0.0", "8.8.8.8"):
            with self.assertRaises(ValueError):
                check_bind_address(host)
        check_bind_address("100.100.1.2")
        with self.assertRaises(ValueError):
            TaskQueue(self.tmp, "APPLY", lambda p: "")


if __name__ == "__main__":
    unittest.main()
