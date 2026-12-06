#!/usr/bin/env python3
"""Root-owned, local-only broker for the small V2 harness tool set.

The normal agent daemon stays unprivileged. This process accepts only
registered system-changing tools from the local ai-agent service user over a
Unix-domain socket and returns a bounded structured result.
"""

from __future__ import annotations

import argparse
import grp
import json
import os
import pwd
import socket
import struct
from dataclasses import asdict

import approvals
from harness_v2 import PolicyEngine, ToolExecutor, ToolResult


SOCKET_PATH = "/run/ai-agent/privileged.sock"
RUNTIME_DIR = "/run/ai-agent"
MAX_REQUEST_BYTES = 16384
# Creating this key turns on enforcement: destructive tools then need a signed
# approval, including requests that come from local APPLY mode.
APPROVAL_KEY = "/etc/ai-agent/approval.key"
USED_APPROVALS = "/var/lib/ai-agent-broker/used-approvals"

# The broker trusts nothing the ai-agent user sends. No tool that runs arbitrary
# commands or code is accepted, and root file access is confined to these trees.
BROKER_TOOLS = PolicyEngine.CHANGE - {"shell.script"}
WRITABLE_ROOTS = ("/home", "/tmp")
PATH_ARGS = {
    "dir.create": ("path",), "dir.remove": ("path",),
    "file.write": ("path",), "file.append": ("path",), "file.delete": ("path",),
    "file.move": ("src", "dst"), "data.csv_write": ("path",),
}
APP_ALIASES = frozenset({
    "browser", "chromium", "web", "chrome", "file_manager", "files", "thunar",
    "filemanager", "terminal", "console", "xfce4-terminal", "shell", "editor",
    "text_editor", "mousepad", "edit", "dashboard", "sentinel", "control_center",
})


def _under_writable_root(raw: object) -> bool:
    if not isinstance(raw, str) or not os.path.isabs(raw):
        return False
    real = os.path.realpath(raw)
    return any(real.startswith(os.path.realpath(root) + os.sep) for root in WRITABLE_ROOTS)


def check_approval(tool: str, args: dict, token: object,
                   key_file: str = APPROVAL_KEY, used_dir: str = USED_APPROVALS) -> str | None:
    """Return the reason to refuse, or None. Spends the token if one is given."""
    if token is not None:
        return approvals.consume(key_file, used_dir, token, tool, args)
    if tool in PolicyEngine.DESTRUCTIVE and os.path.exists(key_file):
        return "this action needs a signed approval"
    return None


def check_request(tool: object, args: object) -> str | None:
    """Return the reason a request is refused, or None if it is acceptable."""
    if not isinstance(tool, str) or tool not in BROKER_TOOLS or not isinstance(args, dict):
        return "tool is not permitted"
    for key in PATH_ARGS.get(tool, ()):
        if not _under_writable_root(args.get(key)):
            return f"'{key}' must be an absolute path under {', '.join(WRITABLE_ROOTS)}"
    if tool == "email.send":
        attachments = args.get("attachments") or []
        if isinstance(attachments, str):
            attachments = [attachments]
        if not isinstance(attachments, list) or not all(_under_writable_root(a) for a in attachments):
            return "attachments are outside the permitted directories"
    if tool == "app.launch":
        app = str(args.get("app") or args.get("name") or "browser").lower().strip()
        if app not in APP_ALIASES:
            return "application is not a known alias"
    return None


def _error(summary: str, detail: str = "", exit_code: int = 1) -> bytes:
    return (json.dumps(asdict(ToolResult(False, summary, stderr=detail, exit_code=exit_code))) + "\n").encode("utf-8")


def _peer_uid(conn: socket.socket) -> int:
    raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", raw)
    return uid


def _prepare_socket(path: str) -> socket.socket:
    os.makedirs(RUNTIME_DIR, mode=0o750, exist_ok=True)
    try:
        group_id = grp.getgrnam("ai-agent").gr_gid
    except KeyError as exc:
        raise RuntimeError("ai-agent group does not exist") from exc
    os.chown(RUNTIME_DIR, 0, group_id)
    os.chmod(RUNTIME_DIR, 0o750)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(path)
    os.chown(path, 0, group_id)
    os.chmod(path, 0o660)
    listener.listen(8)
    return listener


def serve(path: str = SOCKET_PATH) -> None:
    if os.geteuid() != 0:
        raise RuntimeError("harness_privileged.py must run as root")
    agent_uid = pwd.getpwnam("ai-agent").pw_uid
    executor = ToolExecutor({"uid": 0, "gid": 0, "user": "root", "home": "/root", "cwd": "/"},
                            allow_privilege_proxy=False)
    listener = _prepare_socket(path)
    try:
        while True:
            conn, _addr = listener.accept()
            with conn:
                try:
                    if _peer_uid(conn) != agent_uid:
                        conn.sendall(_error("Privileged request denied", "socket peer is not ai-agent", 126))
                        continue
                    data = bytearray()
                    while len(data) <= MAX_REQUEST_BYTES:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        data.extend(chunk)
                        if b"\n" in chunk:
                            break
                    if len(data) > MAX_REQUEST_BYTES:
                        conn.sendall(_error("Privileged request denied", "request is too large", 2))
                        continue
                    request = json.loads(bytes(data).split(b"\n", 1)[0].decode("utf-8"))
                    tool, args = request.get("tool"), request.get("args")
                    token = request.get("approval")
                    if request.get("verify_only") is True:
                        # Checks a signature for a step that runs unprivileged.
                        # Nothing is executed here.
                        if isinstance(tool, str) and isinstance(args, dict) and token is not None:
                            refusal = check_approval(tool, args, token)
                        else:
                            refusal = "nothing to verify"
                        if refusal:
                            conn.sendall(_error("Privileged request denied", refusal, 126))
                        else:
                            conn.sendall((json.dumps(asdict(ToolResult(True, "Approval verified"))) + "\n").encode("utf-8"))
                        continue
                    refusal = check_request(tool, args) or check_approval(tool, args, token)
                    if refusal:
                        conn.sendall(_error("Privileged request denied", refusal, 126))
                        continue
                    caller = request.get("caller")
                    if isinstance(caller, dict):
                        exec_inst = ToolExecutor(caller, allow_privilege_proxy=False)
                    else:
                        exec_inst = executor
                    result = exec_inst.run(tool, args)
                    conn.sendall((json.dumps(asdict(result), ensure_ascii=False) + "\n").encode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError, OSError, ValueError) as exc:
                    conn.sendall(_error("Privileged request failed", str(exc), 2))
    finally:
        listener.close()
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Elenchus privileged tool broker")
    parser.add_argument("--socket", default=SOCKET_PATH)
    args = parser.parse_args()
    serve(args.socket)


if __name__ == "__main__":
    main()
