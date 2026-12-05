#!/usr/bin/env python3
"""Authenticated remote task intake for Elenchus, meant for a VPN or loopback.

Requests are signed with HMAC-SHA256 using a shared key. Tasks are written to a
persistent queue before they are acknowledged, then run one at a time through
Harness V2. The execution mode is set locally; a sender cannot choose it.
APPLY mode is never available remotely.

    POST /tasks              {"intent": "..."}  -> 202 {"id": ...}
    GET  /tasks/<id>                            -> task state and result
    POST /tasks/<id>/cancel
    POST /tasks/<id>/approve  {"approval": {...}}  (signed with the approval key)
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from harness_v2 import Harness, JobStore, _atomic_json

MAX_BODY = 8192
MAX_INTENT = 2000
MAX_PENDING = 50
CLOCK_SKEW = 300
MIN_KEY_BYTES = 32
ALLOWED_MODES = ("READ_ONLY", "SUGGEST", "ASSIST")
_NONCE = re.compile(r"[0-9a-f]{32}")
_TASK_PATH = re.compile(r"/tasks/([0-9a-f]{24})(/cancel|/approve)?")
_CGNAT = ipaddress.ip_network("100.64.0.0/10")  # Tailscale addresses


def sign(key: bytes, method: str, path: str, timestamp: str, nonce: str, body: bytes) -> str:
    message = "\n".join((method, path, timestamp, nonce, hashlib.sha256(body).hexdigest()))
    return hmac.new(key, message.encode(), hashlib.sha256).hexdigest()


def check_bind_address(host: str) -> None:
    """Refuse wildcard and public addresses."""
    ip = ipaddress.ip_address(host)
    if ip.is_unspecified or not (ip.is_loopback or ip.is_private or ip in _CGNAT):
        raise ValueError(f"refusing to listen on {host}: use a loopback or VPN address")


class TaskQueue:
    """One JSON file per task. A single worker runs them in arrival order."""

    def __init__(self, base_dir: str, mode: str, llm, time_limit: int = 600):
        if mode not in ALLOWED_MODES:
            raise ValueError(f"remote mode must be one of {ALLOWED_MODES}")
        self.base_dir, self.mode, self.llm, self.time_limit = base_dir, mode, llm, time_limit
        self.dir = Path(base_dir) / "remote"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.cancel_requests: set[str] = set()
        # A task that was running when we stopped may have half-applied changes,
        # so it is reported and never re-run automatically.
        for task in self._all():
            if task["state"] == "running":
                self._update(task["id"], state="interrupted", finished=time.time())

    def _path(self, task_id: str) -> Path:
        return self.dir / f"{task_id}.json"

    def get(self, task_id: str) -> dict | None:
        with self.lock:
            try:
                return json.loads(self._path(task_id).read_text(encoding="utf-8"))
            except FileNotFoundError:
                return None

    def _all(self) -> list[dict]:
        tasks = [self.get(p.stem) for p in self.dir.glob("*.json")]
        return sorted((t for t in tasks if t), key=lambda t: t["created"])

    def _update(self, task_id: str, **changes) -> None:
        with self.lock:
            task = self.get(task_id)
            task.update(changes)
            _atomic_json(self._path(task_id), task)

    def submit(self, task_id: str, intent: str) -> None:
        """Persist a new task. Task files are kept, so a replayed ID is refused."""
        with self.lock:
            if self._path(task_id).exists():
                raise FileExistsError(task_id)
            if sum(t["state"] == "queued" for t in self._all()) >= MAX_PENDING:
                raise OverflowError("queue is full")
            _atomic_json(self._path(task_id), {
                "id": task_id, "intent": intent, "mode": self.mode,
                "state": "queued", "created": time.time(),
            })
        self.wake.set()

    def cancel(self, task_id: str) -> None:
        with self.lock:
            state = self.get(task_id)["state"]
            if state in ("queued", "awaiting_approval"):
                self._update(task_id, state="cancelled", finished=time.time())
            elif state == "running":
                self.cancel_requests.add(task_id)

    def approve(self, task_id: str, token: dict) -> bool:
        """Requeue a paused task. The signature is checked later by the broker."""
        with self.lock:
            if self.get(task_id)["state"] != "awaiting_approval" or token.get("task") != task_id:
                return False
            self._update(task_id, state="queued", approval=token)
        self.wake.set()
        return True

    def run_next(self) -> bool:
        with self.lock:
            task = next((t for t in self._all() if t["state"] == "queued"), None)
            if not task:
                return False
            self._update(task["id"], state="running", started=time.time())
        task_id = task["id"]
        deadline = time.monotonic() + self.time_limit
        caller = {"uid": getattr(os, "getuid", lambda: None)(),
                  "gid": getattr(os, "getgid", lambda: None)(),
                  "user": "ai-agent", "home": "/tmp", "cwd": "/tmp"}
        try:
            store = JobStore(self.base_dir, "remote-" + task_id, lambda *a, **k: None)
            token = task.get("approval")
            if token:
                store.load_state()
            else:
                store.create(task["intent"], self.mode, caller)
            harness = Harness(
                store, caller, self.mode, self.llm,
                cancelled=lambda: task_id in self.cancel_requests or time.monotonic() > deadline)
            harness.approval = token
            status = harness.resume() if token else harness.run(task["intent"])
            result = {
                "status": status.value,
                "reason": store.state.get("reason"),
                "approval": store.state.get("approval") if status.value == "NEEDS_APPROVAL" else None,
                "steps": [{"id": r.get("step_id"),
                           "tool": r.get("action", {}).get("tool"),
                           "ok": r.get("actual_result", {}).get("ok"),
                           "executed": r.get("actual_result", {}).get("state_delta", {}).get("executed", True),
                           "summary": str(r.get("actual_result", {}).get("summary", ""))[:300],
                           "output": str(r.get("actual_result", {}).get("stdout", ""))[:1000]}
                          for r in store.state.get("step_records", [])],
            }
            state = "awaiting_approval" if status.value == "NEEDS_APPROVAL" else "finished"
            self._update(task_id, state=state, result=result, approval=None, finished=time.time())
        except Exception as exc:
            self._update(task_id, state="finished", finished=time.time(),
                         result={"status": "FAILED", "reason": str(exc)[:500]})
        finally:
            self.cancel_requests.discard(task_id)
        return True

    def work_forever(self) -> None:
        while True:
            self.wake.clear()
            if not self.run_next():
                self.wake.wait(5)


def make_server(host: str, port: int, key: bytes, queue: TaskQueue) -> ThreadingHTTPServer:
    check_bind_address(host)
    if len(key) < MIN_KEY_BYTES:
        raise ValueError(f"key must be at least {MIN_KEY_BYTES} bytes")
    seen: dict[str, float] = {}
    seen_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def _reply(self, code: int, payload: dict) -> None:
            data = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authenticate(self) -> tuple[bytes, str] | None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not 0 <= length <= MAX_BODY:
                self._reply(413, {"error": "invalid body size"})
                return None
            body = self.rfile.read(length)
            stamp = self.headers.get("X-Timestamp", "")
            nonce = self.headers.get("X-Nonce", "")
            signature = self.headers.get("X-Signature", "")
            expected = sign(key, self.command, self.path, stamp, nonce, body)
            now = time.time()
            if (not hmac.compare_digest(expected.encode(), signature.encode("utf-8", "replace"))
                    or not _NONCE.fullmatch(nonce) or not stamp.isdigit()
                    or abs(now - int(stamp)) > CLOCK_SKEW):
                self._reply(401, {"error": "authentication failed"})
                return None
            with seen_lock:
                for old in [n for n, expiry in seen.items() if expiry < now]:
                    del seen[old]
                replayed = nonce in seen
                seen[nonce] = now + 2 * CLOCK_SKEW
            if replayed:
                self._reply(409, {"error": "replayed request"})
                return None
            return body, nonce

        def do_GET(self) -> None:
            if self._authenticate() is None:
                return
            match = _TASK_PATH.fullmatch(self.path)
            task = queue.get(match[1]) if match and not match[2] else None
            self._reply(200, task) if task else self._reply(404, {"error": "not found"})

        def do_POST(self) -> None:
            auth = self._authenticate()
            if auth is None:
                return
            body, nonce = auth
            match = _TASK_PATH.fullmatch(self.path)
            if match and match[2] == "/approve" and queue.get(match[1]):
                try:
                    token = json.loads(body.decode("utf-8"))["approval"]
                    accepted = queue.approve(match[1], token)
                except (ValueError, KeyError, TypeError, AttributeError):
                    return self._reply(400, {"error": "invalid approval"})
                if not accepted:
                    return self._reply(409, {"error": "task is not awaiting this approval"})
                return self._reply(202, {"id": match[1], "state": "queued"})
            if match and match[2] == "/cancel" and queue.get(match[1]):
                queue.cancel(match[1])
                return self._reply(200, queue.get(match[1]))
            if self.path != "/tasks":
                return self._reply(404, {"error": "not found"})
            try:
                intent = json.loads(body.decode("utf-8"))["intent"]
                intent = intent.replace("<|im_start|>", "").replace("<|im_end|>", "").strip()
                if not intent or len(intent) > MAX_INTENT:
                    raise ValueError
            except (ValueError, KeyError, TypeError, AttributeError):
                return self._reply(400, {"error": "body must be {\"intent\": \"...\"}"})
            task_id = hashlib.sha256(nonce.encode()).hexdigest()[:24]
            try:
                queue.submit(task_id, intent)
            except FileExistsError:
                return self._reply(409, {"error": "replayed request"})
            except OverflowError as exc:
                return self._reply(429, {"error": str(exc)})
            self._reply(202, {"id": task_id, "state": "queued", "mode": queue.mode})

    return ThreadingHTTPServer((host, port), Handler)


def drop_privileges(user: str = "ai-agent") -> None:
    import pwd
    entry = pwd.getpwnam(user)
    os.initgroups(user, entry.pw_gid)
    os.setgid(entry.pw_gid)
    os.setuid(entry.pw_uid)


def main() -> None:
    from task_runner import _llm_post
    key_file = os.environ.get("AI_REMOTE_KEY_FILE", "/etc/ai-agent/remote.key")
    # The key is read as root and the process then drops to ai-agent, so the
    # tools it runs cannot read the key file.
    key = Path(key_file).read_bytes().strip()
    if getattr(os, "geteuid", lambda: 1)() == 0:
        drop_privileges()
    queue = TaskQueue(os.environ.get("AI_AGENT_LOG_DIR", "/var/ai-agent"),
                      os.environ.get("AI_REMOTE_MODE", "ASSIST").upper(),
                      lambda prompt: _llm_post(prompt, n_predict=700),
                      int(os.environ.get("AI_REMOTE_TIME_LIMIT", "600")))
    server = make_server(os.environ.get("AI_REMOTE_HOST", "127.0.0.1"),
                         int(os.environ.get("AI_REMOTE_PORT", "8765")), key, queue)
    threading.Thread(target=queue.work_forever, daemon=True).start()
    print(f"[remote-api] listening on {server.server_address}, mode={queue.mode}", file=sys.stderr, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
