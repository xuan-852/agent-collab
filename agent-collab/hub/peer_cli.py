"""Scoped local peer question helper; no tokens in arguments or output."""
from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from urllib.parse import urlsplit, quote
from urllib.request import Request, urlopen
from urllib.error import HTTPError


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    ask = sub.add_parser("ask")
    ask.add_argument("--to", required=True)
    ask.add_argument("--question", required=True)
    ask.add_argument("--context", default="")
    ask.add_argument("--evidence", action="append", default=[])
    ask.add_argument("--expected-output", default="")
    ask.add_argument("--request-id", default=None)
    ask.add_argument("--wait", type=float, default=60)
    status = sub.add_parser("status")
    status.add_argument("request_id")
    args = parser.parse_args()
    base = os.environ.get("COLLAB_PEER_URL", "")
    token = os.environ.get("COLLAB_PEER_TOKEN", "")
    room = os.environ.get("COLLAB_PEER_ROOM", "")
    parsed = urlsplit(base)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or parsed.username or parsed.password or parsed.query or parsed.fragment:
        parser.error("Hub must be an explicit local HTTP endpoint")
    if not token or not room:
        parser.error("No active Hub peer capability; use HANDOFF instead")

    def call(path, data=None):
        req = Request(base.rstrip("/") + path, data=json.dumps(data).encode() if data is not None else None,
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        try:
            with urlopen(req, timeout=10) as response:
                return json.load(response)
        except HTTPError as exc:
            # Server returns structured failures; never echo request headers/environment.
            body = json.loads(exc.read().decode("utf-8"))
            print(json.dumps(body, ensure_ascii=False))
            raise SystemExit(2) from None

    prefix = "/api/rooms/" + quote(room, safe="") + "/peer-questions"
    if args.command == "ask":
        data = dict(request_id=args.request_id or uuid.uuid4().hex, recipient=args.to, question=args.question,
                    context=args.context, evidence=args.evidence, expected_output=args.expected_output)
        record = call(prefix, data)
        deadline = time.monotonic() + max(0, min(args.wait, 120))
        while record["status"] in {"queued", "running"} and time.monotonic() < deadline:
            time.sleep(.5)
            record = call(prefix + "/" + quote(record["id"], safe=""))
    else:
        record = call(prefix + "/" + quote(args.request_id, safe=""))
    print(json.dumps(record, ensure_ascii=False))


if __name__ == "__main__":
    main()
