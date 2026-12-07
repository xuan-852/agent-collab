"""MCP Events endpoint and durable webhook delivery for ChatGPT dots."""
from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
from aiohttp.abc import AbstractResolver

from .config import CollabConfig, load_bearer_token
from .mail_bridge import AgentMailClient, AgentMailError


EVENT_NAME = "work.completed"
MAIL_SUBJECT = "[DOT COMPLETED]"
DEFAULT_PORT = 8791
COMPLETION_STATUSES = ("completed", "failed", "cancelled", "turn_finished")
LOG = logging.getLogger(__name__)
MAX_EVENT_BYTES = 256 * 1024
MAX_SUMMARY_CHARS = 4000
MAX_RETRIES = 5
DEFAULT_TTL_MS = 30 * 24 * 60 * 60 * 1000
MAX_TTL_MS = DEFAULT_TTL_MS
MIN_TTL_MS = 5 * 60 * 1000
SUPPORTED_PROTOCOLS = {"2025-03-26", "2025-06-18", "2025-11-25"}
PROXY_DNS_RANGE = ipaddress.ip_network("198.18.0.0/15")
OPENAI_CALLBACK_DOMAINS = ("chatgpt.com", "openai.com")


class DotEventsError(ValueError):
    pass


class CallbackError(DotEventsError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utc_now().isoformat()


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def normalize_project_path(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 1000 or "\0" in value:
        raise DotEventsError("project_path must be an absolute path")
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise DotEventsError("project_path must be an absolute path")
    try:
        return os.path.normcase(str(path.resolve(strict=False)))
    except (OSError, RuntimeError, ValueError):
        raise DotEventsError("project_path could not be resolved") from None


def normalize_completion(payload: Any) -> dict[str, str]:
    if not isinstance(payload, dict) or set(payload) != {"task_id", "status", "summary"}:
        raise DotEventsError("completion must contain task_id, status and summary")
    task_id, status, summary = (payload[key] for key in ("task_id", "status", "summary"))
    if not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 220:
        raise DotEventsError("task_id must be nonempty text of at most 220 characters")
    if not isinstance(status, str) or status not in COMPLETION_STATUSES:
        raise DotEventsError("unsupported completion status")
    if not isinstance(summary, str) or len(summary) > MAX_SUMMARY_CHARS:
        raise DotEventsError(f"summary must be text of at most {MAX_SUMMARY_CHARS} characters")
    try:
        task_id.encode("utf-8")
        summary.encode("utf-8")
    except UnicodeError:
        raise DotEventsError("completion contains invalid Unicode") from None
    return {"task_id": task_id.strip(), "status": status, "summary": summary.strip()}


def validate_secret(value: Any) -> str:
    if not isinstance(value, str) or not value.startswith("whsec_"):
        raise DotEventsError("delivery.secret must be a whsec_ signing key")
    try:
        key = base64.b64decode(value[6:], validate=True)
    except (ValueError, binascii.Error):
        raise DotEventsError("delivery.secret must contain a base64 signing key") from None
    if not 24 <= len(key) <= 64:
        raise DotEventsError("delivery.secret must decode to 24–64 bytes")
    return value


def validate_callback_url(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 2048 or any(ord(char) <= 32 or ord(char) >= 127 for char in value) or "\\" in value:
        raise DotEventsError("delivery.url must be an absolute HTTPS URL")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise DotEventsError("delivery.url is invalid") from None
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.fragment or port == 0):
        raise DotEventsError("delivery.url must be an HTTPS URL without credentials or a fragment")
    try:
        ipaddress.ip_address(parsed.hostname)
    except ValueError:
        if ":" not in parsed.hostname and "%" not in parsed.hostname:
            return value
    raise DotEventsError("delivery.url must use a public DNS hostname")


def standard_webhook_headers(subscription: dict[str, Any], event: dict[str, Any], *, timestamp: int | None = None, webhook_id: str | None = None) -> tuple[bytes, dict[str, str]]:
    body = json.dumps(event, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(body) > MAX_EVENT_BYTES:
        raise DotEventsError("event payload exceeds 256 KiB")
    event_id = webhook_id or event.get("eventId")
    if not isinstance(event_id, str) or not event_id:
        raise DotEventsError("eventId must be a nonempty string")
    signed_at = int(time.time()) if timestamp is None else timestamp
    signed = f"{event_id}.{signed_at}.".encode("ascii") + body
    secrets_to_sign = [subscription["secret"]]
    if webhook_id is None and subscription.get("previous_secret") and int(subscription.get("rotation_until") or 0) > signed_at:
        secrets_to_sign.append(subscription["previous_secret"])
    signatures = []
    for secret in secrets_to_sign:
        key = base64.b64decode(secret[6:], validate=True)
        signature = base64.b64encode(hmac.digest(key, signed, hashlib.sha256)).decode("ascii")
        signatures.append(f"v1,{signature}")
    return body, {
        "Content-Type": "application/json",
        "webhook-id": event_id,
        "webhook-timestamp": str(signed_at),
        "webhook-signature": " ".join(signatures),
        "X-MCP-Subscription-Id": subscription["subscription_id"],
    }


class PublicResolver(AbstractResolver):
    """Resolve callback hosts and reject private, local, or non-global addresses."""

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[dict[str, Any]]:
        try:
            literal = ipaddress.ip_address(host)
            addresses = [literal]
        except ValueError:
            loop = asyncio.get_running_loop()
            records = await loop.getaddrinfo(host, port, family=family, type=socket.SOCK_STREAM)
            addresses = list(dict.fromkeys(ipaddress.ip_address(record[4][0]) for record in records))
            name = host.lower().rstrip(".")
            if (family != socket.AF_INET6 and addresses and all(address in PROXY_DNS_RANGE for address in addresses)
                    and any(name == domain or name.endswith("." + domain) for domain in OPENAI_CALLBACK_DOMAINS)):
                addresses = await self.resolve_public_ipv4(name)
        if not addresses or any(not address.is_global or address.is_multicast or address.is_reserved
                                or (address.version == 6 and address not in ipaddress.ip_network("2000::/3"))
                                for address in addresses):
            raise OSError("webhook destination is not a public address")
        return [{
            "hostname": host,
            "host": str(address),
            "port": port,
            "family": socket.AF_INET6 if address.version == 6 else socket.AF_INET,
            "proto": 0,
            "flags": socket.AI_NUMERICHOST,
        } for address in addresses]

    @staticmethod
    async def resolve_public_ipv4(host):
        # The local proxy supplies synthetic DNS addresses. Ask a fixed DoH
        # resolver for the real address; the callback connection still validates
        # the resulting IP above and verifies TLS for the original hostname.
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3), trust_env=False) as session:
                async with session.get("https://dns.google/resolve", params={"name": host, "type": "A"},
                                       allow_redirects=False) as response:
                    if response.status != 200:
                        raise OSError("public DNS lookup failed")
                    payload = await response.json(content_type=None)
                    return list(dict.fromkeys(ipaddress.IPv4Address(item["data"])
                                              for item in payload.get("Answer", []) if item["type"] == 1))
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError) as exc:
            raise OSError("public DNS lookup failed") from exc

    async def close(self) -> None:
        return None


class DotEventsStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS subscriptions (
                    id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    event_name TEXT NOT NULL,
                    arguments TEXT NOT NULL,
                    project_path TEXT NOT NULL,
                    callback_url TEXT NOT NULL,
                    secret TEXT NOT NULL,
                    previous_secret TEXT,
                    rotation_until INTEGER NOT NULL DEFAULT 0,
                    expires_at TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS callback_verifications (
                    owner TEXT NOT NULL,
                    callback_url TEXT NOT NULL,
                    verified_at TEXT NOT NULL,
                    PRIMARY KEY(owner, callback_url)
                );
                CREATE TABLE IF NOT EXISTS events (
                    event_id TEXT PRIMARY KEY,
                    source_key TEXT NOT NULL UNIQUE,
                    event_name TEXT NOT NULL,
                    project_path TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS deliveries (
                    event_id TEXT NOT NULL,
                    subscription_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt REAL NOT NULL DEFAULT 0,
                    last_error TEXT,
                    PRIMARY KEY(event_id, subscription_id),
                    FOREIGN KEY(event_id) REFERENCES events(event_id),
                    FOREIGN KEY(subscription_id) REFERENCES subscriptions(id)
                );
                CREATE INDEX IF NOT EXISTS deliveries_due ON deliveries(status, next_attempt);
                CREATE INDEX IF NOT EXISTS subscriptions_filter ON subscriptions(event_name, project_path, active);
                CREATE TABLE IF NOT EXISTS inbox_cursors (
                    mailbox TEXT PRIMARY KEY, cursor INTEGER NOT NULL
                );
            """)
            db.execute("UPDATE deliveries SET status='pending',attempts=attempts-1 WHERE status='sending'")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def db_health(self) -> None:
        with self.connect() as db:
            db.execute("SELECT 1").fetchone()

    def callback_was_verified(self, owner: str, url: str) -> bool:
        with self.connect() as db:
            row = db.execute("SELECT verified_at FROM callback_verifications WHERE owner=? AND callback_url=?", (owner, url)).fetchone()
        if not row:
            return False
        try:
            return utc_now() - datetime.fromisoformat(row["verified_at"]) < timedelta(hours=24)
        except ValueError:
            return False

    def get_subscription(self, subscription_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM subscriptions WHERE id=?", (subscription_id,)).fetchone()
        return dict(row) if row is not None else None


    def cache_callback_verification(self, owner: str, url: str) -> None:
        with self.connect() as db:
            db.execute("INSERT INTO callback_verifications VALUES (?,?,?) ON CONFLICT(owner,callback_url) DO UPDATE SET verified_at=excluded.verified_at", (owner, url, iso_now()))

    def save_subscription(self, subscription: dict[str, Any]) -> None:
        with self.connect() as db:
            db.execute("""
                INSERT INTO subscriptions(id,owner,event_name,arguments,project_path,callback_url,secret,previous_secret,rotation_until,expires_at,active,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,1,?,?)
                ON CONFLICT(id) DO UPDATE SET secret=excluded.secret,
                    previous_secret=excluded.previous_secret, rotation_until=excluded.rotation_until,
                    expires_at=excluded.expires_at, active=1, updated_at=excluded.updated_at
            """, (
                subscription["id"], subscription["owner"], subscription["event_name"], subscription["arguments"],
                subscription["project_path"], subscription["callback_url"], subscription["secret"],
                subscription.get("previous_secret"), subscription.get("rotation_until", 0),
                subscription["expires_at"], iso_now(), iso_now(),
            ))

    def unsubscribe(self, owner: str, event_name: str, arguments: str, callback_url: str) -> None:
        with self.connect() as db:
            db.execute("UPDATE subscriptions SET active=0,updated_at=? WHERE owner=? AND event_name=? AND arguments=? AND callback_url=?", (iso_now(), owner, event_name, arguments, callback_url))
            db.execute("""
                UPDATE deliveries SET status='cancelled' WHERE status='pending' AND subscription_id IN (
                    SELECT id FROM subscriptions WHERE owner=? AND event_name=? AND arguments=? AND callback_url=?
                )
            """, (owner, event_name, arguments, callback_url))

    def cursor(self, mailbox: str) -> int | None:
        with self.connect() as db:
            row = db.execute("SELECT cursor FROM inbox_cursors WHERE mailbox=?", (mailbox,)).fetchone()
        return row[0] if row is not None else None

    def set_cursor(self, mailbox: str, cursor: int) -> None:
        with self.connect() as db:
            db.execute("INSERT INTO inbox_cursors VALUES (?,?) ON CONFLICT(mailbox) DO UPDATE SET cursor=excluded.cursor", (mailbox, cursor))

    def enqueue_completion(self, *, source_key: str, project_path: str, task_id: str, status: str, summary: str, owner: str) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            event_id = "evt_" + uuid.uuid4().hex
            stamp = iso_now()
            created = db.execute("INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?,?,?)", (event_id, source_key, EVENT_NAME, project_path, task_id, status, summary, stamp)).rowcount
            if created:
                db.execute("""
                    INSERT INTO deliveries(event_id,subscription_id,status)
                    SELECT ?,id,'pending' FROM subscriptions
                    WHERE owner=? AND event_name=? AND project_path=? AND active=1 AND expires_at>?
                """, (event_id, owner, EVENT_NAME, project_path, stamp))

    def claim_due(self, owner: str, project_path: str) -> dict[str, Any] | None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                SELECT d.event_id,d.subscription_id,d.attempts,e.event_name,e.project_path,e.task_id,e.status,e.summary,e.created_at,
                       s.callback_url,s.secret,s.previous_secret,s.rotation_until,s.expires_at,s.active
                FROM deliveries d JOIN events e ON e.event_id=d.event_id
                JOIN subscriptions s ON s.id=d.subscription_id
                WHERE d.status='pending' AND d.next_attempt<=? AND s.active=1 AND s.expires_at>?
                    AND s.owner=? AND s.project_path=?
                ORDER BY d.next_attempt,d.event_id LIMIT 1
            """, (time.time(), iso_now(), owner, project_path)).fetchone()
            if row is None:
                return None
            item = dict(row)
            db.execute("UPDATE deliveries SET status='sending',attempts=attempts+1 WHERE event_id=? AND subscription_id=?", (item["event_id"], item["subscription_id"]))
            item["attempts"] += 1
            return item

    def finish_delivery(self, item: dict[str, Any], *, status: int | None = None, error: str | None = None) -> None:
        attempts = int(item["attempts"])
        delivered = status is not None and 200 <= status < 300
        permanent_status = status is not None and (300 <= status < 400 or (400 <= status < 500 and status not in {408, 409, 425, 429}))
        retryable = error is not None or (status is not None and (status in {408, 409, 425, 429} or status >= 500))
        exhausted = attempts >= MAX_RETRIES
        if delivered:
            state, retry_at, reason = "delivered", 0, None
        elif permanent_status or exhausted or not retryable:
            state, retry_at, reason = "failed", 0, error or f"HTTP {status}"
        else:
            delay = min(900, 2 ** min(attempts, 9))
            state, retry_at, reason = "pending", time.time() + delay, error or f"HTTP {status}"
        with self.connect() as db:
            db.execute("UPDATE deliveries SET status=?,next_attempt=?,last_error=? WHERE event_id=? AND subscription_id=?", (state, retry_at, (reason or "")[:500] or None, item["event_id"], item["subscription_id"]))
            if status == 410:
                db.execute("UPDATE subscriptions SET active=0 WHERE id=? AND secret=?", (item["subscription_id"], item["secret"]))

class DotEventsService:
    def __init__(self, database_path: Path, *, mcp_token: str, project: str, sender: str, recipient: str, mail: AgentMailClient):
        self.store = DotEventsStore(database_path)
        self.mcp_token = mcp_token
        self.owner = hashlib.sha256(mcp_token.encode()).hexdigest()
        self.project = project
        self.project_path = normalize_project_path(project)
        self.sender = sender
        self.recipient = recipient
        self.mail = mail
        self.mailbox = canonical_json([self.project_path, recipient.casefold(), sender.casefold()])
        self._mail_project_slug: str | None = None

    def authenticate_mcp(self, authorization: str) -> bool:
        scheme, _, token = authorization.partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(token.encode(), self.mcp_token.encode())

    def poll_mail(self) -> None:
        cursor = self.store.cursor(self.mailbox)
        arguments = {"project_key": self.project, "agent_name": self.recipient}
        if cursor is None:
            arguments["position_now"] = True
        else:
            arguments.update(after=cursor, limit=50)
        page = self.mail.call_tool("fetch_inbox_events", arguments)
        for event in page["events"]:
            if (event.get("kind") == "to" and event.get("subject") == MAIL_SUBJECT
                    and event.get("from", "").casefold() == self.sender.casefold()):
                if self._mail_project_slug is None:
                    self._mail_project_slug = self.mail.ensure_project(self.project)["slug"]
                message = self.mail.read_message(self._mail_project_slug, event["message_id"])
                try:
                    payload = normalize_completion(json.loads(message["body_md"]))
                except (KeyError, ValueError, TypeError):
                    LOG.warning("Ignoring malformed dot completion mail #%s", event["message_id"])
                else:
                    self.store.enqueue_completion(
                        source_key=f'{self.project_path}:{event["message_id"]}',
                        project_path=self.project_path, owner=self.owner, **payload,
                    )
            self.store.set_cursor(self.mailbox, event["cursor"])
        self.store.set_cursor(self.mailbox, page["next_cursor"])

    async def watch_mail(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.poll_mail)
            except (AgentMailError, KeyError, ValueError, TypeError, sqlite3.Error) as exc:
                LOG.warning("Dot mailbox poll failed (%s); cursor preserved", type(exc).__name__)
            await asyncio.sleep(5)

    async def handle_mcp(self, body: Any, owner: str) -> tuple[dict[str, Any] | None, int]:
        if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or not isinstance(body.get("method"), str):
            return self._error(body.get("id") if isinstance(body, dict) else None, -32600, "Invalid Request"), 200
        method = body["method"]
        request_id = body.get("id")
        params = body.get("params", {})
        if not isinstance(params, dict):
            return self._error(request_id, -32602, "Invalid params"), 200
        if method.startswith("notifications/"):
            if request_id is not None:
                return self._error(request_id, -32600, "Notifications must not include an id"), 200
            return None, 202
        if "id" not in body:
            return None, 202
        try:
            if method == "initialize":
                requested = params.get("protocolVersion")
                protocol = requested if isinstance(requested, str) and requested in SUPPORTED_PROTOCOLS else "2025-03-26"
                result = {"protocolVersion": protocol, "capabilities": {"events": {}}, "serverInfo": {"name": "agent-collab-dot-events", "version": "1.0.0"}}
            elif method == "server/discover":
                result = {"resultType": "complete", "supportedVersions": ["2026-07-28"], "capabilities": {"events": {}}}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": []}
            elif method == "events/list":
                result = {"events": [{
                    "name": EVENT_NAME,
                    "description": "An explicitly published local task result or opt-in Codex turn notification.",
                    "delivery": ["webhook"],
                    "inputSchema": {"type": "object", "properties": {"project_path": {"type": "string", "enum": [self.project_path]}}, "required": ["project_path"], "additionalProperties": False},
                    "payloadSchema": {"type": "object", "properties": {"task_id": {"type": "string"}, "status": {"type": "string", "enum": list(COMPLETION_STATUSES)}, "summary": {"type": "string"}}, "required": ["task_id", "status", "summary"], "additionalProperties": False},
                }]}
            elif method == "events/subscribe":
                result = await self._subscribe(owner, params)
            elif method == "events/unsubscribe":
                result = self._unsubscribe(owner, params)
            else:
                return self._error(request_id, -32601, "Method not found"), 200
        except CallbackError as exc:
            LOG.warning("Dot MCP %s rejected callback: %s", method, exc.reason)
            return self._error(request_id, -32015, "Callback endpoint verification failed", {"reason": exc.reason}), 200
        except DotEventsError as exc:
            LOG.warning("Dot MCP %s rejected parameters: %s", method, exc)
            return self._error(request_id, -32602, str(exc)), 200
        except sqlite3.Error:
            LOG.error("Dot MCP database operation failed")
            return self._error(request_id, -32603, "Internal error"), 200
        return {"jsonrpc": "2.0", "id": request_id, "result": result}, 200

    async def _subscribe(self, owner: str, params: dict[str, Any]) -> dict[str, Any]:
        if params.get("name") != EVENT_NAME:
            raise DotEventsError("unsupported event name")
        arguments = params.get("arguments")
        if not isinstance(arguments, dict) or set(arguments) != {"project_path"}:
            raise DotEventsError("arguments must contain only project_path")
        project_path = normalize_project_path(arguments["project_path"])
        if project_path != self.project_path:
            raise DotEventsError("project_path is outside this bridge's configured project")
        delivery = params.get("delivery")
        if not isinstance(delivery, dict) or delivery.get("mode") != "webhook":
            raise DotEventsError("delivery.mode must be webhook")
        callback_url = validate_callback_url(delivery.get("url"))
        secret = validate_secret(delivery.get("secret"))
        ttl_ms = params.get("ttlMs", DEFAULT_TTL_MS)
        if ttl_ms is not None and (type(ttl_ms) is not int or ttl_ms <= 0):
            raise DotEventsError("ttlMs must be a positive integer or null")
        lifetime = min(ttl_ms or MAX_TTL_MS, MAX_TTL_MS)
        lifetime = max(lifetime, MIN_TTL_MS)
        canonical_arguments = canonical_json({"project_path": project_path})
        subscription_id = "sub_" + hashlib.sha256(canonical_json([owner, callback_url, EVENT_NAME, canonical_arguments]).encode()).hexdigest()[:32]
        existing = self.store.get_subscription(subscription_id)
        if not existing or existing["secret"] != secret or not self.store.callback_was_verified(owner, callback_url):
            await self._verify_callback({"subscription_id": subscription_id, "url": callback_url, "secret": secret})
            self.store.cache_callback_verification(owner, callback_url)
        previous_secret = existing["previous_secret"] if existing else None
        rotation_until = existing["rotation_until"] if existing else 0
        if existing and existing["secret"] != secret:
            previous_secret = existing["secret"]
            rotation_until = int(time.time()) + 300
        expires_at = (utc_now() + timedelta(milliseconds=lifetime)).isoformat()
        self.store.save_subscription({
            "id": subscription_id, "owner": owner, "event_name": EVENT_NAME,
            "arguments": canonical_arguments, "project_path": project_path,
            "callback_url": callback_url, "secret": secret,
            "previous_secret": previous_secret, "rotation_until": rotation_until,
            "expires_at": expires_at,
        })
        return {"id": subscription_id, "refreshBefore": expires_at, "cursor": None, "truncated": False}

    def _unsubscribe(self, owner: str, params: dict[str, Any]) -> dict[str, Any]:
        if params.get("name") != EVENT_NAME:
            raise DotEventsError("unsupported event name")
        arguments = params.get("arguments")
        delivery = params.get("delivery")
        if not isinstance(arguments, dict) or set(arguments) != {"project_path"} or not isinstance(delivery, dict) or delivery.get("mode") != "webhook":
            raise DotEventsError("invalid unsubscribe parameters")
        project_path = normalize_project_path(arguments["project_path"])
        callback_url = validate_callback_url(delivery.get("url"))
        if project_path != self.project_path:
            raise DotEventsError("project_path is outside this bridge's configured project")
        canonical_arguments = canonical_json({"project_path": project_path})
        self.store.unsubscribe(owner, EVENT_NAME, canonical_arguments, callback_url)
        return {}

    async def _verify_callback(self, subscription: dict[str, str]) -> None:
        challenge = secrets.token_urlsafe(32)
        event_id = "msg_verification_" + uuid.uuid4().hex
        body, headers = standard_webhook_headers(subscription, {"type": "verification", "challenge": challenge}, webhook_id=event_id)
        try:
            async with self._session() as session:
                async with session.post(subscription["url"], data=body, headers=headers, allow_redirects=False) as response:
                    if 300 <= response.status < 400:
                        raise CallbackError("redirect_not_allowed")
                    if not 200 <= response.status < 300:
                        raise CallbackError("non_2xx_response")
                    response_body = bytearray()
                    async for chunk in response.content.iter_chunked(4096):
                        response_body.extend(chunk)
                        if len(response_body) > 8192:
                            raise CallbackError("response_too_large")
                    try:
                        echoed = json.loads(response_body).get("challenge")
                    except (ValueError, AttributeError):
                        LOG.warning("Dot verification returned invalid JSON (HTTP %s, type=%s, encoding=%s, bytes=%s)",
                                    response.status, response.content_type,
                                    response.headers.get("Content-Encoding", "identity"), len(response_body))
                        raise CallbackError("invalid_challenge_response") from None
                    if not isinstance(echoed, str) or not hmac.compare_digest(echoed.encode(), challenge.encode()):
                        raise CallbackError("challenge_failed")
        except CallbackError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            host = urlsplit(subscription["url"]).hostname
            LOG.warning("Dot verification could not connect to %s (%s)", host, type(exc).__name__)
            raise CallbackError("timeout_or_connection_error") from None

    def _session(self) -> aiohttp.ClientSession:
        connector = aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False, ssl=True)
        timeout = aiohttp.ClientTimeout(total=10, connect=5, sock_read=5)
        return aiohttp.ClientSession(connector=connector, timeout=timeout, trust_env=False,
                                     headers={"Accept-Encoding": "identity"})

    async def _send_event(self, item: dict[str, Any]) -> int:
        event = {
            "eventId": item["event_id"], "name": item["event_name"], "timestamp": item["created_at"],
            "data": {"task_id": item["task_id"], "status": item["status"], "summary": item["summary"]},
            "cursor": None,
        }
        body, headers = standard_webhook_headers(item, event)
        async with self._session() as session:
            async with session.post(item["callback_url"], data=body, headers=headers, allow_redirects=False) as response:
                return response.status

    async def deliver(self) -> None:
        while True:
            try:
                item = self.store.claim_due(self.owner, self.project_path)
            except sqlite3.Error:
                LOG.error("Dot delivery storage unavailable")
                await asyncio.sleep(5)
                continue
            if item is None:
                await asyncio.sleep(2)
                continue
            try:
                status = await self._send_event(item)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError, DotEventsError) as exc:
                self.store.finish_delivery(item, error=type(exc).__name__)
                LOG.warning("Dot webhook %s attempt failed (%s)", item["event_id"], type(exc).__name__)
            else:
                self.store.finish_delivery(item, status=status)
                LOG.info("Dot webhook %s returned HTTP %s", item["event_id"], status)

    @staticmethod
    def _error(request_id: Any, code: int, message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        error: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        return {"jsonrpc": "2.0", "id": request_id, "error": error}


def load_dot_env(path: Path) -> dict[str, str]:
    values = {}
    if path.exists():
        for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip().strip("\"'")
    return {**values, **{key: value for key, value in os.environ.items() if key.startswith("DOT_EVENTS_")}}


def create_dot_app(service: DotEventsService) -> web.Application:
    async def mcp(request: web.Request) -> web.StreamResponse:
        if request.method != "POST":
            raise web.HTTPMethodNotAllowed(request.method, ["POST"])
        if request.headers.get("Origin"):
            raise web.HTTPForbidden()
        if not service.authenticate_mcp(request.headers.get("Authorization", "")):
            raise web.HTTPUnauthorized(headers={"WWW-Authenticate": "Bearer"})
        try:
            body = await request.json()
        except ValueError:
            return web.json_response(service._error(None, -32700, "Parse error"))
        result, status = await service.handle_mcp(body, service.owner)
        if result is None:
            return web.Response(status=status)
        headers = {}
        if isinstance(body, dict) and body.get("method") == "initialize" and "result" in result:
            headers["MCP-Protocol-Version"] = result["result"]["protocolVersion"]
        return web.json_response(result, status=status, headers=headers)

    async def health(request):
        if not service.authenticate_mcp(request.headers.get("Authorization", "")):
            raise web.HTTPUnauthorized()
        try:
            await asyncio.to_thread(service.store.db_health)
            return web.json_response({"ok": True, "mail_cursor_ready": service.store.cursor(service.mailbox) is not None})
        except sqlite3.Error:
            return web.json_response({"ok": False, "error": "storage unavailable"}, status=503)

    async def workers(_app):
        tasks = [asyncio.create_task(service.watch_mail()), asyncio.create_task(service.deliver())]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    app = web.Application(client_max_size=64 * 1024)
    app.router.add_post("/mcp", mcp)
    app.router.add_post("/mcp/", mcp)
    app.router.add_get("/healthz", health)
    app.cleanup_ctx.append(workers)
    return app


def init_local_config(config: CollabConfig, project: str, sender: str, recipient: str) -> None:
    path = config.dot_events_env_path
    normalize_project_path(project)
    project = str(Path(project).expanduser().resolve())
    if any(not value or not value.isalnum() for value in (sender, recipient)) or sender.casefold() == recipient.casefold():
        raise DotEventsError("sender and recipient must be distinct Agent Mail names")
    if path.exists():
        raise DotEventsError(f"configuration already exists at {path}")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "nt":
        user = subprocess.check_output(["whoami"], text=True).strip()
        subprocess.run(["icacls", str(path.parent), "/inheritance:r", "/grant:r", f"{user}:(OI)(CI)F",
                        "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F"], check=True, capture_output=True)
    mail = AgentMailClient(config.agent_mail_url, load_bearer_token(config.agent_mail_env_path))
    mail.ensure_project(project)
    if sender.casefold() not in {agent["name"].casefold() for agent in mail.list_agents(project)}:
        raise DotEventsError("register the publishing agent in the target Agent Mail project first")
    mail.register_agent(project_key=project, program="agent-collab", model="dot-events", name=recipient,
                        task_description="Dedicated mailbox for opt-in ChatGPT dot completion events")
    payload = {
        "DOT_EVENTS_MCP_TOKEN": secrets.token_urlsafe(48), "DOT_EVENTS_PROJECT": project,
        "DOT_EVENTS_SENDER": sender, "DOT_EVENTS_RECIPIENT": recipient,
    }
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        for key, value in payload.items():
            file.write(f"{key}={value}\n")
    print(f"Configured the dot bridge in {path} (credential not displayed).")


def publish_local(mail: AgentMailClient, settings: dict[str, str], payload: dict[str, str]) -> dict[str, Any]:
    payload = normalize_completion(payload)
    key = hashlib.sha256(payload["task_id"].encode()).hexdigest()
    response = mail.send_message(project_key=settings["DOT_EVENTS_PROJECT"], sender_name=settings["DOT_EVENTS_SENDER"],
                                 to=[settings["DOT_EVENTS_RECIPIENT"]], subject=MAIL_SUBJECT, body_md=canonical_json(payload),
                                 topic="dot-completion", idempotency_key=f"dot-{key}")
    return {"message_id": response["deliveries"][0]["payload"]["id"]}


def run_codex_hook(mail: AgentMailClient, settings: dict[str, str]) -> None:
    result: dict[str, Any] = {"continue": True}
    try:
        payload = json.loads(sys.stdin.buffer.read(1024 * 1024))
        if (payload.get("hook_event_name") == "Stop"
                and normalize_project_path(payload.get("cwd")) == normalize_project_path(settings["DOT_EVENTS_PROJECT"])):
            ids = [payload.get(key) for key in ("session_id", "turn_id")]
            if not all(isinstance(value, str) and 0 < len(value) <= 100 for value in ids):
                raise DotEventsError("Codex did not supply stable session and turn IDs")
            publish_local(mail, settings, {"task_id": "codex:" + ":".join(ids), "status": "turn_finished", "summary": "Codex turn ended."})
    except (AgentMailError, AttributeError, KeyError, ValueError, TypeError) as exc:
        result["systemMessage"] = f"Dot completion notification was not sent ({type(exc).__name__})."
    print(json.dumps(result))


def main() -> None:
    config = CollabConfig()
    parser = argparse.ArgumentParser(description="Agent Collab ChatGPT dot MCP Events helper")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="Create a private bridge configuration and dedicated mailbox")
    init.add_argument("--project", required=True)
    init.add_argument("--sender", required=True)
    init.add_argument("--recipient", default="SilverPine")
    serve = commands.add_parser("serve", help="Run the standalone loopback MCP endpoint")
    serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    publish = commands.add_parser("publish", help="Publish a task completion from a local script")
    publish.add_argument("--task-id", required=True)
    publish.add_argument("--status", choices=["completed", "failed", "cancelled"], default="completed")
    publish.add_argument("--summary", default="")
    commands.add_parser("codex-hook", help="Handle a Codex Stop hook payload from stdin")
    args = parser.parse_args()
    try:
        if args.command == "init":
            init_local_config(config, args.project, args.sender, args.recipient)
            return
        values = load_dot_env(config.dot_events_env_path)
        if any(not values.get(f"DOT_EVENTS_{key}") for key in ("MCP_TOKEN", "PROJECT", "SENDER", "RECIPIENT")):
            raise DotEventsError("run `python -m hub.dot_events init` first")
        mail = AgentMailClient(config.agent_mail_url, load_bearer_token(config.agent_mail_env_path), timeout=5)
        if args.command == "codex-hook":
            run_codex_hook(mail, values)
        elif args.command == "publish":
            print(json.dumps(publish_local(mail, values, {"task_id": args.task_id, "status": args.status, "summary": args.summary})))
        else:
            logging.basicConfig(level=logging.INFO)
            service = DotEventsService(config.dot_events_dir / "events.sqlite3", mcp_token=values["DOT_EVENTS_MCP_TOKEN"],
                                       project=values["DOT_EVENTS_PROJECT"], sender=values["DOT_EVENTS_SENDER"],
                                       recipient=values["DOT_EVENTS_RECIPIENT"], mail=mail)
            web.run_app(create_dot_app(service), host="127.0.0.1", port=args.port, access_log=None)
    except DotEventsError as exc:
        parser.exit(1, f"Dot Events: {exc}\n")
    except (AgentMailError, OSError, subprocess.SubprocessError, KeyError) as exc:
        parser.exit(1, f"Dot Events: operation failed ({type(exc).__name__})\n")


if __name__ == "__main__":
    main()
