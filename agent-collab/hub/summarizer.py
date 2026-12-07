"""Cheap read-only observer summarizer using OpenCode's deepseek-v4.1-flash."""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .protocol import strip_handoff_block


SUMMARIZER_SYSTEM_PROMPT = """你是一个只读旁观速记员，负责把多位 AI 工程节点与人类之间的群聊讨论，浓缩成一眼看懂的中文战况简报。
你不参与争论、不替双方做技术裁决、不夸大未验证的猜想；若存在未验证项或分歧，必须如实并列写明。
只返回一个合法 JSON 对象，不要 markdown 代码块外文字或额外字段，结构严格如下：
{
  "headline": "一句话概括此刻讨论推进到哪里、卡在什么问题（<=45字）",
  "status_badge": "讨论中 | 待拍板 | 已收敛 | 分歧胶着",
  "consensus": ["已对齐的共识1（尽量带证据文件/依据）"],
  "divergences": ["尚未解决的分歧（格式：节点A认为... vs 节点B认为...）"],
  "next_actions": ["接下来谁做什么或待验证的实验"],
  "human_decisions": ["需要人类现在拍板或补充授权的问题；若暂无则为空数组"]
}"""


def _parse_json_object(content: str) -> dict[str, Any]:
    s = content.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    obj = json.loads(s)
    if not isinstance(obj, dict):
        raise ValueError("summarizer output must be a JSON object")
    return obj


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class RoomSummary:
    headline: str = "等待首轮讨论开始"
    status_badge: str = "待启动"
    consensus: list[str] = field(default_factory=list)
    divergences: list[str] = field(default_factory=list)
    next_actions: list[str] = field(default_factory=list)
    human_decisions: list[str] = field(default_factory=list)
    covered_message_seq: int = 0
    updated_at: str | None = None
    model: str = "deepseek-v4.1-flash"
    wall_seconds: float | None = None
    error: str | None = None

    def to_markdown(self) -> str:
        parts = [f"**一句话现状**：{self.headline}（{self.status_badge}）"]
        if self.consensus:
            parts.append("**已达成共识**：\n" + "\n".join(f"- {x}" for x in self.consensus))
        if self.divergences:
            parts.append("**当前分歧**：\n" + "\n".join(f"- {x}" for x in self.divergences))
        if self.next_actions:
            parts.append("**待验证 / 下一步**：\n" + "\n".join(f"- {x}" for x in self.next_actions))
        if self.human_decisions:
            parts.append("**需要人类决策**：\n" + "\n".join(f"- {x}" for x in self.human_decisions))
        return "\n\n".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "headline": self.headline,
            "status_badge": self.status_badge,
            "consensus": list(self.consensus),
            "divergences": list(self.divergences),
            "next_actions": list(self.next_actions),
            "human_decisions": list(self.human_decisions),
            "covered_message_seq": self.covered_message_seq,
            "updated_at": self.updated_at,
            "model": self.model,
            "wall_seconds": self.wall_seconds,
            "error": self.error,
            "markdown": self.to_markdown(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RoomSummary":
        return cls(
            headline=str(data.get("headline") or "等待首轮讨论开始"),
            status_badge=str(data.get("status_badge") or "待启动"),
            consensus=list(data.get("consensus") or []),
            divergences=list(data.get("divergences") or []),
            next_actions=list(data.get("next_actions") or []),
            human_decisions=list(data.get("human_decisions") or []),
            covered_message_seq=int(data.get("covered_message_seq") or 0),
            updated_at=data.get("updated_at"),
            model=str(data.get("model") or "deepseek-v4.1-flash"),
            wall_seconds=data.get("wall_seconds"),
            error=data.get("error"),
        )


class DeepSeekFlashSummarizer:
    """Isolated OpenAI-compatible summarizer client reading OpenCode config in memory only."""

    def __init__(
        self,
        config_path: Path,
        provider: str = "a6api2",
        model: str = "deepseek-v4.1-flash",
    ) -> None:
        self.config_path = Path(config_path)
        self.provider = provider
        self.model = model
        self._base_url: str | None = None
        self._api_key: str = ""

    def _load_transport(self) -> tuple[str, str]:
        if self._base_url is not None:
            return self._base_url, self._api_key
        raw = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
        selected = raw["provider"][self.provider]
        if selected.get("npm") != "@ai-sdk/openai-compatible":
            raise ValueError(f"provider {self.provider} is not OpenAI-compatible")
        if self.model not in selected.get("models", {}):
            raise ValueError(f"model {self.model} missing under provider {self.provider}")
        opts = selected["options"]
        base_url = str(opts["baseURL"]).rstrip("/")
        key = str(opts.get("apiKey", ""))
        env_match = re.fullmatch(r"\{env:([^}]+)\}", key)
        if env_match:
            key = os.environ[env_match.group(1)]
        self._base_url = base_url
        self._api_key = key
        return base_url, key

    def summarize(
        self,
        *,
        room_title: str,
        topic: str,
        room_state: str,
        previous_summary: RoomSummary | None,
        messages: list[dict[str, Any]],
        max_messages: int = 16,
    ) -> RoomSummary:
        """Generate an updated live briefing without persisting credentials or reasoning_content."""
        if not messages:
            return previous_summary or RoomSummary(model=self.model)

        base_url, api_key = self._load_transport()
        latest_seq = max(int(m.get("seq", 0)) for m in messages)
        sliced = messages[-max_messages:]
        compact_messages = [
            {
                "seq": m.get("seq"),
                "sender": m.get("sender"),
                "intent": m.get("intent"),
                "next_speaker": m.get("next_speaker"),
                "body": strip_handoff_block(str(m.get("body", "")))[:1600],
            }
            for m in sliced
        ]
        user_payload = {
            "roomTitle": room_title,
            "topic": topic,
            "roomState": room_state,
            "previousSummary": previous_summary.to_dict() if previous_summary and previous_summary.updated_at else None,
            "recentMessages": compact_messages,
        }
        body = {
            "model": self.model,
            "stream": False,
            "max_tokens": 1200,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": SUMMARIZER_SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
            ],
        }
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        req = Request(
            f"{base_url}/chat/completions",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        start = time.monotonic()
        try:
            with urlopen(req, timeout=90) as resp:
                data = json.load(resp)
        except HTTPError as exc:
            raise RuntimeError(f"summarizer HTTP {exc.code}") from None
        except (URLError, TimeoutError):
            raise RuntimeError("summarizer transport failed or timed out") from None

        choice = data["choices"][0]
        content = choice["message"].get("content", "")
        parsed = _parse_json_object(content)
        return RoomSummary(
            headline=str(parsed.get("headline") or "已更新讨论进度")[:120],
            status_badge=str(parsed.get("status_badge") or "讨论中")[:24],
            consensus=[str(x) for x in (parsed.get("consensus") or [])][:6],
            divergences=[str(x) for x in (parsed.get("divergences") or [])][:6],
            next_actions=[str(x) for x in (parsed.get("next_actions") or [])][:6],
            human_decisions=[str(x) for x in (parsed.get("human_decisions") or [])][:6],
            covered_message_seq=latest_seq,
            updated_at=_utc_now_iso(),
            model=str(data.get("model") or self.model),
            wall_seconds=round(time.monotonic() - start, 2),
            error=None,
        )
