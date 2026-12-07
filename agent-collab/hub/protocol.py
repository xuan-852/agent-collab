"""Group chat handoff protocol, prompt builder, and stagnation detection."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any


VALID_INTENTS = frozenset({
    "propose",
    "question",
    "challenge",
    "evidence",
    "handoff",
    "park_for_human",
    "conclude",
})

STOP_INTENTS = frozenset({"park_for_human", "conclude"})
VALID_MODES = frozenset({"readonly", "worktree"})

_HANDOFF_BLOCK_RE = re.compile(
    r"<<<HANDOFF\s*(\{.*?\})\s*>>>",
    re.DOTALL | re.IGNORECASE,
)
_JSON_FENCE_RE = re.compile(
    r"```(?:json)?\s*(\{.*?\})\s*```\s*$",
    re.DOTALL | re.IGNORECASE,
)


@dataclass(frozen=True)
class HandoffDirective:
    """Structured routing footer parsed from an agent's group message."""

    intent: str
    next_speaker: list[str]
    claim_summary: str
    new_evidence: bool = False
    needs_human_reason: str | None = None
    raw_found: bool = True

    @property
    def stops_loop(self) -> bool:
        if self.intent in STOP_INTENTS:
            return True
        lowered = [s.lower() for s in self.next_speaker]
        return not lowered or lowered == ["human"] or lowered == ["none"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent": self.intent,
            "next_speaker": list(self.next_speaker),
            "claim_summary": self.claim_summary,
            "new_evidence": self.new_evidence,
            "needs_human_reason": self.needs_human_reason,
            "raw_found": self.raw_found,
        }


def _normalize_speakers(raw: Any, known_peers: list[str], sender: str | None = None) -> list[str]:
    if raw is None:
        return []
    items = [raw] if isinstance(raw, str) else list(raw) if isinstance(raw, list) else []
    known_map = {p.lower(): p for p in known_peers}
    resolved: list[str] = []
    for item in items:
        token = str(item).strip().lstrip("@")
        if not token:
            continue
        low = token.lower()
        if low in {"none", "stop", "halt"}:
            return []
        if low == "human":
            return ["human"]
        if low == "all":
            return [p for p in known_peers if p != sender]
        canonical = known_map.get(low)
        if canonical and canonical != sender and canonical not in resolved:
            resolved.append(canonical)
    return resolved


def strip_handoff_block(text: str) -> str:
    """Return display-friendly message body without the trailing machine footer."""
    cleaned = _HANDOFF_BLOCK_RE.sub("", text).strip()
    return cleaned


def parse_handoff(
    text: str,
    known_peers: list[str],
    sender: str,
    fallback_peer: str | None = None,
) -> HandoffDirective:
    """Parse <<<HANDOFF {...} >>> from agent output with safe fallback."""
    match = None
    for candidate in _HANDOFF_BLOCK_RE.finditer(text):
        match = candidate
    if match is None:
        match = _JSON_FENCE_RE.search(text)

    if match is not None:
        try:
            payload = json.loads(match.group(1))
            if isinstance(payload, dict):
                raw_intent = str(payload.get("intent", "handoff")).strip().lower()
                intent = raw_intent if raw_intent in VALID_INTENTS else "handoff"
                next_speaker = _normalize_speakers(
                    payload.get("next_speaker"),
                    known_peers=known_peers,
                    sender=sender,
                )
                if intent in STOP_INTENTS:
                    next_speaker = ["human"] if intent == "park_for_human" else []
                claim = str(payload.get("claim_summary", "")).strip()
                if not claim:
                    claim = _first_nonempty_line(strip_handoff_block(text))
                new_evidence = bool(payload.get("new_evidence", intent == "evidence"))
                reason = payload.get("needs_human_reason")
                return HandoffDirective(
                    intent=intent,
                    next_speaker=next_speaker,
                    claim_summary=claim[:240],
                    new_evidence=new_evidence,
                    needs_human_reason=str(reason).strip() if reason else None,
                    raw_found=True,
                )
        except (ValueError, TypeError):
            pass

    fallback = [fallback_peer] if (fallback_peer and fallback_peer != sender) else []
    return HandoffDirective(
        intent="handoff",
        next_speaker=fallback,
        claim_summary=_first_nonempty_line(text)[:240],
        new_evidence=False,
        needs_human_reason=None,
        raw_found=False,
    )


def _first_nonempty_line(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def message_fingerprint(directive: HandoffDirective, body: str) -> str:
    """Compact content fingerprint used to detect zero-progress ping-pong."""
    basis = f"{directive.intent}|{' '.join(directive.claim_summary.lower().split())}"
    if not directive.claim_summary:
        basis = f"{directive.intent}|{' '.join(body.lower().split())[:200]}"
    return hashlib.sha1(basis.encode("utf-8")).hexdigest()[:12]


@dataclass
class StagnationTracker:
    """Detect repeated non-evidence turns so peers cannot spin infinitely."""

    limit: int = 2
    recent_fingerprints: list[str] = field(default_factory=list)
    consecutive_no_evidence_or_missing: int = 0

    def record(self, directive: HandoffDirective, body: str) -> tuple[bool, str | None]:
        fp = message_fingerprint(directive, body)
        repeated = fp in self.recent_fingerprints[-2:]
        self.recent_fingerprints.append(fp)

        if directive.new_evidence or directive.intent in {"propose", "challenge", "evidence", "question"} and not repeated and directive.raw_found:
            self.consecutive_no_evidence_or_missing = 0
            return False, None

        if repeated or not directive.raw_found or (directive.intent == "handoff" and not directive.new_evidence):
            self.consecutive_no_evidence_or_missing += 1
        else:
            self.consecutive_no_evidence_or_missing = 0

        if self.consecutive_no_evidence_or_missing >= self.limit:
            reason = (
                "连续多轮未产生新的证据/有效分歧或未按协议交接，已自动暂停等待人类确认。"
            )
            return True, reason
        return False, None


def build_turn_prompt(
    *,
    room_title: str,
    topic: str,
    recipient: str,
    peers: list[str],
    mode: str,
    workdir: str,
    repo_root: str,
    turn_number: int,
    max_turns: int,
    summary_headline: str | None,
    summary_markdown: str | None,
    recent_messages: list[dict[str, Any]],
) -> str:
    """Build a crisp, peer-to-peer group chat prompt for the waking node."""
    other_peers = [p for p in peers if p != recipient]
    if mode == "readonly":
        permission_rule = (
            f"当前权限档位：ONLY READONLY（只读讨论）。你可以读取仓库 `{repo_root}` 的文件与日志，"
            "严禁修改、创建、删除仓库代码或执行写操作实验；如确实需要运行实证实验，请向人类建议切换为 worktree 实验档。"
        )
    else:
        permission_rule = (
            f"当前权限档位：WORKTREE（隔离实验）。你独占的隔离工作区为 `{workdir}`（源自 `{repo_root}`）。"
            "仅允许在此隔离目录内修改代码和运行测试；严禁直接改动主工作区。"
        )

    lines = [
        f"你正在参与多 Agent 对等群聊房间【{room_title}】（topic: `{topic}`，轮次 {turn_number}/{max_turns}）。",
        f"你的节点身份是 `{recipient}`；同群对等节点有：{', '.join(other_peers) or '无'}；人类观察者可通过控制室随时插话。",
        "协作原则：",
        "1. 你与同群节点地位完全对等（无主从关系），可自由提出方案、追问、质疑或给出实证；双方赞同不能代替实际代码/测试/日志证据。",
        f"2. {permission_rule}",
        "3. Hub 已托管 `mcp-agent-mail` 与 `memory` 同步，本回合严禁调用 `mcp-agent-mail` / `memory` 等同步 MCP 工具（也不要读取名册/收件箱），避免被无头策略拒绝。",
        "4. 回复保持高信噪比（优先给关键结论、依据路径/行号、分歧点与建议动作），不要客套寒暄。",
        "",
    ]

    if summary_markdown:
        lines.extend([
            "## 当前战况简报（由旁观速记员 deepseek-v4.1-flash 维护）",
            summary_markdown.strip(),
            "",
        ])
    elif summary_headline:
        lines.extend([f"## 当前战况：{summary_headline}", ""])

    lines.append("## 最近群聊记录")
    if not recent_messages:
        lines.append("（暂无历史消息，请直接围绕议题展开首轮分析。）")
    else:
        for msg in recent_messages:
            sender = msg.get("sender", "unknown")
            intent = msg.get("intent", "message")
            seq = msg.get("seq", "?")
            body = strip_handoff_block(str(msg.get("body", ""))).strip()
            lines.append(f"### [#{seq}] {sender} ({intent})")
            lines.append(body)
            lines.append("")

    lines.extend([
        "## 发言结束格式要求（必须严格附在回答最末尾）",
        "请用中文清晰发表本轮观点后，在回复最末尾附上如下单块标记，供机械路由器决定下一棒：",
        "<<<HANDOFF",
        "{",
        '  "intent": "propose | question | challenge | evidence | handoff | park_for_human | conclude",',
        f'  "next_speaker": ["{other_peers[0] if other_peers else "human"}"]  // 可选节点名、"all"、"human" 或 []',
        '  "claim_summary": "一句话概括本轮核心结论或问题（20~60字）",',
        '  "new_evidence": true,',
        '  "needs_human_reason": null',
        "}",
        ">>>",
    ])
    return "\n".join(lines)


def build_execution_prompt(
    *,
    room_title: str,
    topic: str,
    recipient: str,
    role_in_exec: str,  # "builder" | "reviewer"
    builder: str,
    reviewer: str,
    workspace_dir: str,
    repo_root: str,
    turn_number: int,
    max_turns: int,
    work_order: dict[str, Any],
    diff_info: dict[str, Any] | None,
    recent_messages: list[dict[str, Any]],
) -> str:
    """Build role-specific prompt for Builder (code edits) or Reviewer (diff/test inspection)."""
    goal = str(work_order.get("goal") or "").strip()
    verify_cmd = str(work_order.get("verify_cmd") or "").strip()
    allowed_paths = str(work_order.get("allowed_paths") or "").strip()
    is_direct = str(work_order.get("workspace_mode") or "") == "direct_repo"

    if role_in_exec == "builder":
        direct_guard = (
            "\n5. **重要安全边界（原工作区直改模式）**：当前目录就是人类批准直接修改的工作区，无需再询问是否切 worktree。"
            "里面可能存在已有的未提交草稿，严禁执行 `git checkout` / `git reset` / `git clean` 或改动与本工单无关的文件；仅修改完成任务所需的最小范围文件。"
            if is_direct
            else ""
        )
        role_block = (
            f"你的施工角色是 **Builder（主修改者）**；评审者是 `{reviewer}`。\n"
            f"工作目录：`{workspace_dir}`（源仓库 `{repo_root}`）。\n"
            "硬性要求：\n"
            "1. 你拥有写入权限，请在当前工作目录内直接实施代码改动，不要只给口头建议。\n"
            "2. Hub 已托管 `mcp-agent-mail` 与 `memory` 同步，本回合**严禁调用任何 MCP 工具**（特别是 `mcp-agent-mail`/`memory`），只用本地文件读写和终端命令即可。\n"
            "3. 改动后务必实际运行验收命令（若配置了验收命令），只陈述你真实观察到的文件、行号与实测输出。\n"
            "4. 如遇阻塞或需要人类拍板，不要强行跳过，直接用 `park_for_human` 说明卡点；改完并自测后，将 `intent` 设为 `evidence`，`next_speaker` 设为 `[\"" + reviewer + "\"]` 交由评审。"
            "\n5. 工单内可主动向同事提问；施工/评审是临时职责，不是上下级。未经人类明确授权，不提交、推送、合并或回退Git；保留Hub已记录的基线与已有草稿。"
            + direct_guard
        )
        next_hint = reviewer
    else:
        role_block = (
            f"你的施工角色是 **Reviewer（只读评审者）**；主修改者是 `{builder}`。\n"
            f"工作目录（只读查看）：`{workspace_dir}`。\n"
            "硬性要求：\n"
            "1. 严禁修改任何文件，也不要调用 `mcp-agent-mail`/`memory` MCP 工具；只负责核查 Builder 的真实改动、边界条件与机械验证日志。\n"
            "2. 必须逐项对照工单目标、下方真实 `git diff` 及验证退出码给出明确结论；不得仅凭对方自述放行。\n"
            f"3. 若发现问题，设为 `intent: \"challenge\"`、`next_speaker: [\"{builder}\"]` 打回修改；\n"
            "   若代码与实测全部达标可交人类验收，设为 `intent: \"conclude\"`、`next_speaker: []`。"
        )
        next_hint = builder

    lines = [
        f"你正在【{room_title}】施工验收阶段（topic: `{topic}`，总轮次 {turn_number}/{max_turns}），节点身份 `{recipient}`。",
        role_block,
        "",
        "## 已批准施工工单",
        f"- **目标与修改要求**：{goal}",
    ]
    if allowed_paths:
        lines.append(f"- **允许/聚焦路径**：{allowed_paths}")
    if verify_cmd:
        lines.append(f"- **机械验收命令**：`{verify_cmd}`")

    last_verify = work_order.get("last_verify_result")
    if isinstance(last_verify, dict):
        status_label = "PASS (rc=0)" if last_verify.get("passed") else f"FAIL (rc={last_verify.get('returncode')})"
        lines.extend([
            "",
            f"## Hub 机械验证最新实测：{status_label}",
            f"命令：`{last_verify.get('command', '')}`（耗时 {last_verify.get('duration_seconds', 0)}s）",
        ])
        out_tail = (last_verify.get("stdout") or "").strip()[-1800:]
        err_tail = (last_verify.get("stderr") or "").strip()[-1000:]
        if out_tail:
            lines.append("```text\n" + out_tail + "\n```")
        if err_tail:
            lines.append("stderr:\n```text\n" + err_tail + "\n```")

    if diff_info and diff_info.get("stat"):
        lines.extend([
            "",
            "## 当前工作区相对基线的真实 Git Diff",
            "```text\n" + str(diff_info.get("stat", "")) + "\n```",
        ])
        if role_in_exec == "reviewer" and diff_info.get("diff"):
            lines.append("```diff\n" + str(diff_info["diff"])[:8000] + "\n```")

    lines.append("")
    lines.append("## 最近施工/评审对话")
    for msg in recent_messages:
        sender = msg.get("sender", "unknown")
        intent = msg.get("intent", "message")
        seq = msg.get("seq", "?")
        body = strip_handoff_block(str(msg.get("body", ""))).strip()
        lines.append(f"### [#{seq}] {sender} ({intent})\n{body}\n")

    lines.extend([
        "## 发言结束格式要求（必须附在末尾）",
        "<<<HANDOFF",
        "{",
        '  "intent": "question | evidence | challenge | conclude | park_for_human",',
        f'  "next_speaker": ["{next_hint}"],',
        '  "claim_summary": "一句话概括本轮修改或评审结论",',
        '  "new_evidence": true,',
        '  "needs_human_reason": null',
        "}",
        ">>>",
    ])
    return "\n".join(lines)
