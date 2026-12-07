"""HTTP JSON-RPC client for the local mcp-agent-mail MCP server."""
from __future__ import annotations

import json
import uuid
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


class AgentMailError(RuntimeError):
    """Raised when an mcp-agent-mail tool call fails."""


class AgentMailClient:
    """Minimal JSON-RPC client for http://127.0.0.1:8765/mcp/."""

    def __init__(self, url: str, bearer_token: str | None = None, timeout: float = 15.0) -> None:
        self.url = url
        self._bearer_token = bearer_token
        self.timeout = timeout

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        rpc = self._request("tools/call", {"name": name, "arguments": arguments or {}})
        if "error" in rpc:
            raise AgentMailError(f"mcp-agent-mail RPC error on {name}: {rpc['error']}")

        result = rpc.get("result", {})
        if isinstance(result, dict) and result.get("isError"):
            raise AgentMailError(f"mcp-agent-mail tool {name} failed: {self._extract_text(result)}")

        if isinstance(result, dict) and "structuredContent" in result and result["structuredContent"] is not None:
            return result["structuredContent"]
        text = self._extract_text(result)
        if not text:
            return result
        try:
            return json.loads(text)
        except ValueError:
            return text

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": method,
            "params": params,
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._bearer_token:
            headers["Authorization"] = f"Bearer {self._bearer_token}"

        req = Request(
            self.url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                raw_text = resp.read().decode("utf-8")
                content_type = resp.headers.get("Content-Type", "")
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            raise AgentMailError(f"mcp-agent-mail HTTP {exc.code}: {detail}") from None
        except (URLError, TimeoutError) as exc:
            raise AgentMailError(f"mcp-agent-mail unreachable: {exc}") from None

        return self._decode_rpc_response(raw_text, content_type)

    def read_message(self, project_key: str, message_id: int) -> dict[str, Any]:
        uri = f"resource://message/{message_id}?project={quote(project_key, safe='')}"
        rpc = self._request("resources/read", {"uri": uri})
        try:
            return json.loads(rpc["result"]["contents"][0]["text"])
        except (KeyError, IndexError, TypeError, ValueError):
            raise AgentMailError("Agent Mail message resource could not be read") from None

    @staticmethod
    def _decode_rpc_response(raw_text: str, content_type: str) -> dict[str, Any]:
        stripped = raw_text.strip()
        if "text/event-stream" in content_type or stripped.startswith("data:") or stripped.startswith("event:"):
            last_data: dict[str, Any] | None = None
            for line in stripped.splitlines():
                if line.startswith("data:"):
                    chunk = line[5:].strip()
                    if not chunk or chunk == "[DONE]":
                        continue
                    parsed = json.loads(chunk)
                    if isinstance(parsed, dict):
                        last_data = parsed
            if last_data is not None:
                return last_data
            raise AgentMailError("empty SSE stream from mcp-agent-mail")
        return json.loads(stripped)

    @staticmethod
    def _extract_text(result: Any) -> str:
        if not isinstance(result, dict):
            return ""
        chunks = []
        for item in result.get("content", []) or []:
            if isinstance(item, dict) and item.get("type") == "text":
                chunks.append(str(item.get("text", "")))
        return "\n".join(chunks).strip()

    def health_check(self) -> dict[str, Any]:
        return self.call_tool("health_check", {})

    def ensure_project(self, human_key: str) -> dict[str, Any]:
        return self.call_tool("ensure_project", {"human_key": human_key})

    def register_agent(
        self,
        *,
        project_key: str,
        program: str,
        model: str,
        name: str | None = None,
        task_description: str | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {
            "project_key": project_key,
            "program": program,
            "model": model,
        }
        if name:
            args["name"] = name
        if task_description:
            args["task_description"] = task_description
        return self.call_tool("register_agent", args)

    def list_agents(self, project_key: str) -> list[dict[str, Any]]:
        res = self.call_tool("list_agents", {"project_key": project_key})
        return res if isinstance(res, list) else []

    def send_message(
        self,
        *,
        project_key: str,
        sender_name: str,
        to: list[str],
        subject: str,
        body_md: str,
        thread_id: str | None = None,
        topic: str | None = None,
        importance: str = "normal",
        idempotency_key: str | None = None,
        sender_token: str | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {
            "project_key": project_key,
            "sender_name": sender_name,
            "to": to,
            "subject": subject,
            "body_md": body_md,
            "importance": importance,
        }
        if thread_id:
            args["thread_id"] = thread_id
        if topic:
            args["topic"] = topic
        if idempotency_key:
            args["idempotency_key"] = idempotency_key
        if sender_token:
            args["sender_token"] = sender_token
        return self.call_tool("send_message", args)

    def fetch_topic(
        self,
        *,
        project_key: str,
        topic_name: str,
        limit: int = 100,
        since_ts: str | None = None,
    ) -> list[dict[str, Any]]:
        args: dict[str, Any] = {
            "project_key": project_key,
            "topic_name": topic_name,
            "limit": limit,
            "include_bodies": True,
        }
        if since_ts:
            args["since_ts"] = since_ts
        res = self.call_tool("fetch_topic", args)
        return res if isinstance(res, list) else []
