"""Signed, single-use approvals for one exact tool call.

The approval key stays with the owner and with root on the target machine. The
ai-agent user never holds it, so it cannot approve its own actions.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time

MAX_LIFETIME = 600
MIN_KEY_BYTES = 32
_NONCE = re.compile(r"[0-9a-f]{32}")


def _signature(key: bytes, task: str, tool: str, args: dict, expires: int, nonce: str) -> str:
    message = json.dumps([task, tool, args, expires, nonce], sort_keys=True, separators=(",", ":"))
    return hmac.new(key, b"elenchus-approval\n" + message.encode(), hashlib.sha256).hexdigest()


def create(key: bytes, task: str, tool: str, args: dict, lifetime: int = 300) -> dict:
    expires, nonce = int(time.time()) + lifetime, secrets.token_hex(16)
    return {"task": task, "expires": expires, "nonce": nonce,
            "signature": _signature(key, task, tool, args, expires, nonce)}


def consume(key_file: str, used_dir: str, token: object, tool: str, args: dict) -> str | None:
    """Verify and spend an approval. Returns None on success, else the reason."""
    try:
        with open(key_file, "rb") as fh:
            key = fh.read().strip()
    except OSError:
        return "approvals are not configured on this machine"
    if len(key) < MIN_KEY_BYTES:
        return "approval key is too short"
    try:
        task, expires = token["task"], token["expires"]
        nonce, signature = token["nonce"], token["signature"]
        if not (isinstance(task, str) and type(expires) is int
                and _NONCE.fullmatch(nonce) and isinstance(signature, str)):
            return "approval is malformed"
        expected = _signature(key, task, tool, args, expires, nonce)
        if not hmac.compare_digest(expected.encode(), signature.encode("utf-8", "replace")):
            return "approval does not match this action"
    except (KeyError, TypeError):
        return "approval is malformed"
    if not time.time() <= expires <= time.time() + MAX_LIFETIME + 60:
        return "approval has expired or lasts too long"
    os.makedirs(used_dir, mode=0o700, exist_ok=True)
    try:  # O_EXCL makes each nonce usable exactly once, across restarts
        os.close(os.open(os.path.join(used_dir, nonce), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        return "approval was already used"
    return None
