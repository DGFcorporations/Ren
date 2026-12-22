"""Tests for S6 skill proposal loop (Hermes MIT pattern)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from wren.agentwork import AgentWorkError, AgentWorkLedger, AgentWorkspace
from wren.core.auth import tool_allowed
from wren.core.controller import WrenController
from wren.core.identity import (
    derive_installation_id,
    derive_principal_id,
    load_or_create_installation_key,
)
from wren.llm.elevate import SYSTEM_SKILL_DRAFT_PROMPT, PromptElevator
from wren.mcp import server as mcp_server


def _principal(key: bytes, token: str, name: str, scopes: list[str]) -> dict:
    return {
        "principal_id": derive_principal_id(key, token),
        "installation_id": derive_installation_id(key),
        "name": name,
        "scopes": scopes,
    }


def _steps(n: int) -> list[dict]:
    return [
        {"tool": "ren_files", "summary": f"step {i} deploy check", "receipt": {"ok": True, "step": i}}
        for i in range(1, n + 1)
    ]


def test_draft_requires_at_least_three_receipted_steps_and_stays_draft(tmp_path, monkeypatch):
    from wren.skills.proposals import SkillProposalStore

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    store = SkillProposalStore()

    # Fewer than 3 receipted steps -> no draft created
    assert store.propose_from_action("act-short", "Short Task", _steps(2)) is None
    # Steps without receipts do not count
    unreceipted = [{"tool": "ren_files", "summary": f"s{i}"} for i in range(4)]
    assert store.propose_from_action("act-noreceipt", "No Receipt", unreceipted) is None
    assert store.list_skills() == []

    # 3+ receipted steps -> DRAFT written inside Wren data dir only
    draft = store.propose_from_action(
        "act-deploy",
        "Deploy Static Site",
        [
            {"tool": "ren_files", "summary": "read config Bearer SECRET_TOKEN_999", "receipt": {"ok": True}},
            {"tool": "ren_browser", "summary": "open preview page", "receipt": {"ok": True}},
            {"tool": "ren_files", "summary": "write release notes", "receipt": {"ok": True}},
        ],
    )
    assert draft is not None
    assert draft["status"] == "draft"
    assert draft["slug"] == "deploy-static-site"
    proposal_file = tmp_path / "wren" / "skill-proposals" / "deploy-static-site" / "SKILL.md"
    active_file = tmp_path / "wren" / "skills" / "deploy-static-site" / "SKILL.md"
    assert proposal_file.is_file()
    assert not active_file.exists()

    body = proposal_file.read_text(encoding="utf-8")
    assert "SECRET_TOKEN_999" not in body
    assert "[REDACTED]" in body
    assert "status: draft" in body.lower()

    # Draft is NOT recalled into active FTS context before owner approval
    assert store.recall_active("deploy static site") == []


def test_slug_validation_blocks_path_traversal(tmp_path, monkeypatch):
    from wren.skills.proposals import SkillProposalError, SkillProposalStore

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    store = SkillProposalStore()
    for bad in ("../escape", "../../etc/passwd", "a/b", "", "..."):
        with pytest.raises(SkillProposalError):
            store.read_skill(bad, kind="draft")
        with pytest.raises(SkillProposalError):
            store.read_skill(bad, kind="active")


def test_promote_requires_independent_approve_scope_and_enables_fts_recall(tmp_path, monkeypatch):
    from wren.skills.proposals import SkillProposalStore

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    key = load_or_create_installation_key(tmp_path / "wren", principals_exist=False)
    requester = _principal(key, "tok-req", "writer", ["read", "write", "approve"])
    reader = _principal(key, "tok-read", "reader", ["read"])
    approver = _principal(key, "tok-app", "owner", ["read", "approve"])

    ledger = AgentWorkLedger(str(tmp_path / "agentwork.db"))
    ws = AgentWorkspace(controller=None, ledger=ledger)
    store = SkillProposalStore()

    draft = store.propose_from_action("act-1", "Rotate TLS Cert", _steps(3))
    assert draft is not None
    slug = draft["slug"]

    # Open approval card bound to promotion
    card = store.request_promotion(slug, requester, ws)
    aid = card["action_id"]

    # Requester cannot self-promote
    with pytest.raises(AgentWorkError, match="self approval"):
        store.promote_with_approval(slug, aid, requester, ws)

    # Read-only principal cannot promote
    with pytest.raises(AgentWorkError, match="approval scope"):
        store.promote_with_approval(slug, aid, reader, ws)

    # Still NOT active after rejected attempts
    assert store.recall_active("tls cert") == []

    # Independent approver promotes via approval card
    promoted = store.promote_with_approval(slug, aid, approver, ws, reason="verified procedure")
    assert promoted["status"] == "active"
    assert (tmp_path / "wren" / "skills" / slug / "SKILL.md").is_file()
    assert not (tmp_path / "wren" / "skill-proposals" / slug / "SKILL.md").exists()

    # FTS recall now returns the active skill
    hits = store.recall_active("rotate tls")
    assert len(hits) == 1
    assert hits[0]["slug"] == slug

    # Agent prompt helper injects active skills while leaving empty case clean
    assert "SKILL_DRAFT" in SYSTEM_SKILL_DRAFT_PROMPT or "SKILL.md" in SYSTEM_SKILL_DRAFT_PROMPT
    elevator = PromptElevator()
    assert elevator.format_active_skills_context(hits).startswith("ACTIVE SKILLS:")
    assert elevator.format_active_skills_context([]) == ""


def test_mcp_skill_tools_scopes_and_zero_shared_store_writes(tmp_path, monkeypatch):
    from wren.skills.proposals import SkillProposalStore

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("WREN_MEMORY_DB", str(tmp_path / "memory.db"))

    # Scopes
    assert tool_allowed({"scopes": ["read"]}, "ren_skill_list", {}) is True
    assert tool_allowed({"scopes": ["read"]}, "ren_skill_read", {"slug": "x"}) is True
    assert tool_allowed({"scopes": ["read"]}, "ren_skill_promote", {"slug": "x"}) is False
    assert tool_allowed({"scopes": ["write"]}, "ren_skill_promote", {"slug": "x"}) is False
    assert tool_allowed({"scopes": ["approve"]}, "ren_skill_promote", {"slug": "x"}) is True
    assert tool_allowed({"scopes": ["*"]}, "ren_skill_promote", {"slug": "x"}) is True

    key = load_or_create_installation_key(tmp_path / "wren", principals_exist=False)
    writer = _principal(key, "tok-w", "writer", ["read", "write"])
    approver = _principal(key, "tok-a", "approver", ["read", "approve"])

    ctrl = WrenController()
    ctrl._agentwork = AgentWorkspace(ctrl, AgentWorkLedger(str(tmp_path / "agentwork.db")))
    store = SkillProposalStore()
    draft = store.propose_from_action("act-mcp", "Audit DNS Zone", _steps(3))
    assert draft is not None
    slug = draft["slug"]
    card = store.request_promotion(slug, writer, ctrl.agentwork)

    tok = mcp_server.current_agent.set(writer)
    try:
        listed = mcp_server._dispatch_local(ctrl, "ren_skill_list", {})
        assert any(s["slug"] == slug and s["status"] == "draft" for s in listed["skills"])
        read_res = mcp_server._dispatch_local(ctrl, "ren_skill_read", {"slug": slug, "kind": "draft"})
        assert "Audit DNS Zone" in read_res["content"]
    finally:
        mcp_server.current_agent.reset(tok)

    tok = mcp_server.current_agent.set(approver)
    try:
        promoted = mcp_server._dispatch_local(
            ctrl,
            "ren_skill_promote",
            {"slug": slug, "action_id": card["action_id"], "reason": "approved"},
        )
        assert promoted["status"] == "active"
    finally:
        mcp_server.current_agent.reset(tok)

    # Confirm skill lives strictly inside tmp_path/wren/skills, never in fleet shared store
    shared_path = Path("/home/chandler/Dev/agents/shared/skills") / slug
    assert not shared_path.exists()
    assert json.dumps(promoted)
