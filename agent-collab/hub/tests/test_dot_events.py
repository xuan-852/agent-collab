"""Exercise the MCP subscription and durable Agent Mail to webhook flow."""
import base64
import gzip
import hmac
import ipaddress
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from hub.dot_events import (EVENT_NAME, MAIL_SUBJECT, DotEventsService, PublicResolver,
                            create_dot_app, standard_webhook_headers)
from hub.mail_bridge import AgentMailError


class DotEventsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.project = temporary.name
        self.database = Path(self.project) / "events.sqlite3"
        self.mail = Mock()
        self.mail.ensure_project.return_value = {"slug": "test-project"}
        self.service = self.new_service()
        self.service._verify_callback = AsyncMock()
        self.params = {
            "name": EVENT_NAME, "arguments": {"project_path": self.project},
            "delivery": {"mode": "webhook", "url": "https://example.com/callback",
                         "secret": "whsec_" + base64.b64encode(b"x" * 32).decode()},
        }

    def new_service(self):
        return DotEventsService(self.database, mcp_token="test-token", project=self.project,
                                sender="RedHarbor", recipient="SilverPine", mail=self.mail)

    async def rpc(self, method, params=None):
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        response, status = await self.service.handle_mcp(body, self.service.owner)
        self.assertEqual(status, 200)
        return response

    async def test_subscription_mail_filter_retry_and_restart(self):
        invalid = {**self.params, "arguments": {"project_path": str(Path(self.project) / "other")}}
        self.assertEqual((await self.rpc("events/subscribe", invalid))["error"]["code"], -32602)
        first = (await self.rpc("events/subscribe", self.params))["result"]
        second = (await self.rpc("events/subscribe", self.params))["result"]
        self.assertEqual(first["id"], second["id"])
        self.service._verify_callback.assert_awaited_once()
        self.mail.call_tool.return_value = {"events": [], "next_cursor": 4}
        self.service.poll_mail()
        self.assertTrue(self.mail.call_tool.call_args.args[1]["position_now"])
        event = {"message_id": 42, "cursor": 6, "from": "RedHarbor", "kind": "to", "subject": MAIL_SUBJECT}
        self.mail.call_tool.return_value = {"events": [{**event, "cursor": 5, "from": "Other"}, event], "next_cursor": 6}
        self.mail.read_message.side_effect = AgentMailError("offline")
        with self.assertRaises(AgentMailError):
            self.service.poll_mail()
        self.assertEqual(self.service.store.cursor(self.service.mailbox), 5)
        self.mail.read_message.side_effect = None
        self.mail.read_message.return_value = {"body_md": json.dumps({"task_id": "demo", "status": "completed", "summary": "验收通过"})}
        self.service.poll_mail()
        self.mail.read_message.assert_called_with("test-project", 42)
        self.service.poll_mail()  # Simulate redelivery of the same Agent Mail ID.
        owner, project = self.service.owner, self.service.project_path
        item = self.service.store.claim_due(owner, project)
        self.assertEqual(item["subscription_id"], first["id"])
        self.assertEqual(item["summary"], "验收通过")
        self.assertIsNone(self.service.store.claim_due(owner, project))
        self.service = self.new_service()
        replay = self.service.store.claim_due(owner, project)
        self.assertEqual(replay["event_id"], item["event_id"])
        self.service.store.finish_delivery(replay, status=503)
        self.assertIsNone(self.service.store.claim_due(owner, project))
        await self.rpc("events/unsubscribe", self.params)
        with self.service.store.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM deliveries").fetchone()[0], "cancelled")

    async def test_mcp_http_auth_and_discovery(self):
        self.mail.call_tool.return_value = {"events": [], "next_cursor": 0}
        app = create_dot_app(self.service)
        async with TestClient(TestServer(app)) as client:
            body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}}
            response = await client.post("/mcp", json=body)
            self.assertEqual(response.status, 401)
            headers = {"Authorization": "Bearer test-token"}
            response = await client.post("/mcp", json=body, headers=headers)
            self.assertEqual(response.headers["MCP-Protocol-Version"], "2025-11-25")
            self.assertIn("events", (await response.json())["result"]["capabilities"])
            response = await client.post("/mcp", json={**body, "method": "events/list"}, headers=headers)
            self.assertEqual((await response.json())["result"]["events"][0]["name"], EVENT_NAME)

    async def test_signature_and_reject_private_destination(self):
        subscription = {"subscription_id": "sub_test", "secret": self.params["delivery"]["secret"]}
        body, headers = standard_webhook_headers(subscription, {"type": "verification", "challenge": "abc"},
                                                timestamp=123, webhook_id="msg_test")
        signature = base64.b64encode(hmac.digest(b"x" * 32, b"msg_test.123." + body, "sha256")).decode()
        self.assertEqual(headers["webhook-signature"], "v1," + signature)
        self.assertEqual(json.loads(body), {"type": "verification", "challenge": "abc"})
        with self.assertRaises(OSError):
            await PublicResolver().resolve("127.0.0.1", 443)

    async def test_synthetic_proxy_dns_fallback_is_limited_to_openai(self):
        records = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("198.18.0.17", 443))]
        with patch("asyncio.get_running_loop") as loop:
            loop.return_value.getaddrinfo = AsyncMock(return_value=records)
            with patch.object(PublicResolver, "resolve_public_ipv4", new_callable=AsyncMock) as lookup:
                lookup.return_value = [ipaddress.ip_address("104.18.32.47")]
                resolver = PublicResolver()
                result = await resolver.resolve("chatgpt.com", 443)
                self.assertEqual(result[0]["host"], "104.18.32.47")
                self.assertEqual(result[0]["hostname"], "chatgpt.com")
                with self.assertRaises(OSError):
                    await resolver.resolve("other.example", 443)
                lookup.assert_awaited_once_with("chatgpt.com")

    async def test_callback_challenge_accepts_compressed_json(self):
        async def callback(request):
            self.assertEqual(request.headers["Accept-Encoding"], "identity")
            payload = await request.json()
            body = gzip.compress(json.dumps({"challenge": payload["challenge"]}).encode())
            return web.Response(body=body, content_type="application/json", headers={"Content-Encoding": "gzip"})

        app = web.Application()
        app.router.add_post("/callback", callback)
        async with TestServer(app) as receiver:
            await DotEventsService._verify_callback(self.new_service(), {
                "subscription_id": "sub_test", "secret": self.params["delivery"]["secret"],
                "url": str(receiver.make_url("/callback")),
            })
