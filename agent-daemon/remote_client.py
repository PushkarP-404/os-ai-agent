#!/usr/bin/env python3
"""Send signed tasks to an Elenchus machine.

    remote_client.py --key remote.key --url http://100.x.y.z:8765 submit "check disk usage"
    remote_client.py --key remote.key --url ... status <id>
    remote_client.py --key remote.key --url ... cancel <id>
    remote_client.py --key remote.key --url ... --approval-key approval.key approve <id>
"""
import argparse
import hashlib
import hmac
import json
import secrets
import sys
import time
import urllib.error
import urllib.request

import approvals


def request(url: str, key: bytes, method: str, path: str, body: bytes = b""):
    stamp, nonce = str(int(time.time())), secrets.token_hex(16)
    message = "\n".join((method, path, stamp, nonce, hashlib.sha256(body).hexdigest()))
    headers = {"X-Timestamp": stamp, "X-Nonce": nonce, "Content-Type": "application/json",
               "X-Signature": hmac.new(key, message.encode(), hashlib.sha256).hexdigest()}
    req = urllib.request.Request(url.rstrip("/") + path, data=body or None,
                                 headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as exc:
        return exc.code, json.load(exc)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8765")
    parser.add_argument("--key", required=True, help="path to the shared key file")
    parser.add_argument("--approval-key", help="path to the approval key (for approve)")
    parser.add_argument("action", choices=("submit", "status", "cancel", "approve"))
    parser.add_argument("value", help="task text for submit, otherwise the task id")
    args = parser.parse_args()
    with open(args.key, "rb") as fh:
        key = fh.read().strip()
    if args.action == "submit":
        code, data = request(args.url, key, "POST", "/tasks", json.dumps({"intent": args.value}).encode())
    elif args.action == "status":
        code, data = request(args.url, key, "GET", f"/tasks/{args.value}")
    elif args.action == "cancel":
        code, data = request(args.url, key, "POST", f"/tasks/{args.value}/cancel")
    else:
        if not args.approval_key:
            parser.error("approve needs --approval-key")
        code, data = request(args.url, key, "GET", f"/tasks/{args.value}")
        if code == 200 and data["state"] == "awaiting_approval":
            wanted = data["result"]["approval"]
            print(f"Task:   {data['intent']!r}\nAction: {wanted['tool']}\n"
                  f"Args:   {json.dumps(wanted['args'], indent=2)}")
            if input("Approve this exact action? [y/N] ").strip().lower() != "y":
                return 1
            with open(args.approval_key, "rb") as fh:
                token = approvals.create(fh.read().strip(), args.value, wanted["tool"], wanted["args"])
            code, data = request(args.url, key, "POST", f"/tasks/{args.value}/approve",
                                 json.dumps({"approval": token}).encode())
        elif code == 200:
            print("Task is not awaiting approval.")
            code = 409
    print(json.dumps(data, indent=2))
    return 0 if code < 300 else 1


if __name__ == "__main__":
    sys.exit(main())
