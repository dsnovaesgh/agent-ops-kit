"""Guardrails as plain functions, wired into the agent as PreToolUse hooks.

They run in our process, before the tool executes, whatever the model was told or tricked into.
- send needs a human approval recorded in the database
- a repeated identical call trips a circuit breaker (agents in a loop burn money quietly)
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from dataclasses import dataclass, field

SEND_TOOL = "mcp__crm__send_message"


def check_send(db: sqlite3.Connection, tool_input: dict) -> str | None:
    """Reason to deny, or None to allow."""
    draft = db.execute("select status, approved_by from drafts where id = ?",
                       (tool_input.get("draft_id"),)).fetchone()
    if draft is None:
        return "unknown draft"
    if draft["status"] == "sent":
        return "already sent"
    if not draft["approved_by"]:
        return "draft not approved by a human"
    return None


@dataclass
class LoopBreaker:
    max_repeats: int = 3
    seen: Counter = field(default_factory=Counter)

    def check(self, tool_name: str, tool_input: dict) -> str | None:
        key = (tool_name, json.dumps(tool_input, sort_keys=True, ensure_ascii=False))
        self.seen[key] += 1
        if self.seen[key] > self.max_repeats:
            return f"loop: {tool_name} called {self.seen[key]} times with the same input"
        return None


@dataclass
class GuardLog:
    denials: list[dict] = field(default_factory=list)


def make_pre_tool_hook(db: sqlite3.Connection, breaker: LoopBreaker, log: GuardLog):
    async def pre_tool_use(input_data: dict, tool_use_id: str | None, context) -> dict:
        name, args = input_data.get("tool_name", ""), input_data.get("tool_input") or {}
        reason = breaker.check(name, args)
        if reason is None and name == SEND_TOOL:
            reason = check_send(db, args)
        if reason is None:
            return {}
        log.denials.append({"tool": name, "input": args, "reason": reason})
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": f"Blocked by policy: {reason}"}}

    return pre_tool_use
