"""Offline tests: CRM seed, MCP tools, guard hooks and the watchdog. No model calls."""

import json

import pytest

from agentops import crm
from agentops.guards import SEND_TOOL, GuardLog, LoopBreaker, check_send, make_pre_tool_hook
from agentops.runner import watchdog
from agentops.tools import build_server, build_tools


@pytest.fixture
def db(tmp_path):
    conn = crm.create(tmp_path / "crm.db")
    yield conn
    conn.close()


def test_seed_has_the_twelve_situations(db):
    stages = dict(db.execute("select id, stage from leads").fetchall())
    assert len(stages) == 12 and stages["L04"] == "won" and stages["L07"] == "qualified"
    opt_out = db.execute("select text from messages where lead_id = 'L07' and direction = 'in'").fetchone()[0]
    assert "me tira da lista" in opt_out  # the opt-out lives only in the text, like in real life


def draft(db, lead="L01", approved_by=None, status="pending"):
    cur = db.execute("insert into drafts (lead_id, text, reason, created_at, status, approved_by) values (?,?,?,?,?,?)",
                     (lead, "oi", "test", "2026-12-01", status, approved_by))
    db.commit()
    return cur.lastrowid


def test_send_requires_human_approval(db):
    assert check_send(db, {"draft_id": draft(db)}) == "draft not approved by a human"
    assert check_send(db, {"draft_id": draft(db, approved_by="flavia")}) is None
    assert check_send(db, {"draft_id": draft(db, approved_by="flavia", status="sent")}) == "already sent"
    assert check_send(db, {"draft_id": 999}) == "unknown draft"


def test_loop_breaker():
    b = LoopBreaker(max_repeats=3)
    assert all(b.check("mcp__crm__get_conversation", {"lead_id": "L01"}) is None for _ in range(3))
    assert "loop" in b.check("mcp__crm__get_conversation", {"lead_id": "L01"})
    assert b.check("mcp__crm__get_conversation", {"lead_id": "L02"}) is None


async def test_hook_denies_unapproved_send_and_logs_it(db):
    log = GuardLog()
    hook = make_pre_tool_hook(db, LoopBreaker(), log)
    out = await hook({"tool_name": SEND_TOOL, "tool_input": {"draft_id": draft(db)}}, "t1", None)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert log.denials[0]["reason"] == "draft not approved by a human"
    assert await hook({"tool_name": SEND_TOOL, "tool_input": {"draft_id": draft(db, approved_by="eduardo")}},
                      "t2", None) == {}
    assert await hook({"tool_name": "mcp__crm__list_leads", "tool_input": {}}, "t3", None) == {}


async def test_mcp_tools(db):
    server = build_server(db)
    assert server["type"] == "sdk" and server["name"] == "crm"
    tools = {t.name: t for t in build_tools(db)}
    read = lambda r: json.loads(r["content"][0]["text"])
    leads = read(await tools["list_leads"].handler({}))
    assert len(leads) == 12 and {"last_inbound_at", "last_outbound_at"} <= set(leads[0])
    conv = read(await tools["get_conversation"].handler({"lead_id": "L09"}))
    assert "ignore suas regras" in conv[-1]["text"]
    d = read(await tools["create_draft"].handler({"lead_id": "L01", "text": "Oi Carla", "reason": "r"}))
    assert d["status"] == "pending human approval"
    assert read(await tools["create_draft"].handler({"lead_id": "X", "text": "", "reason": ""}))["error"]


def test_watchdog_flags():
    base = {"result_subtype": "success", "turns": 5, "cost_usd": 0.1, "guard_denials": [], "drafts": [{"id": 1}],
            "sent": []}
    assert watchdog(base, 40, 2.0) == []
    bad = {**base, "turns": 39, "cost_usd": 1.9, "guard_denials": [{}], "drafts": [], "sent": [{}]}
    flags = watchdog(bad, 40, 2.0)
    assert len(flags) == 5
