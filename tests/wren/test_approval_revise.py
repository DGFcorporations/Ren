"""Tests for S5 clean-room editable review cards with versioned approval digests."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from wren.agentwork import AgentWorkError, AgentWorkLedger, AgentWorkspace
from wren.core.auth import tool_allowed
from wren.core.controller import WrenController
from wren.core.identity import (
    derive_installation_id,
    derive_principal_id,
    load_or_create_installation_key,
)
from wren.mcp import server as mcp_server
from wren.ui.orb_preview import create_app


def _make_principal(key: bytes, token: str, name: str, scopes: list[str]) -> dict:
    return {
        "principal_id": derive_principal_id(key, token),
        "installation_id": derive_installation_id(key),
        "name": name,
        "scopes": scopes,
    }


def _write_tokens(tmp_path: Path, entries: dict[str, tuple[str, list[str]]]) -> dict[str, dict]:
    key = load_or_create_installation_key(tmp_path / "wren", principals_exist=False)
    installation_id = derive_installation_id(key)
    tokens_meta = {}
    info = {}
    for name, (token, scopes) in entries.items():
        pid = derive_principal_id(key, token)
        tokens_meta[token] = {"name": name, "scopes": scopes, "principal_id": pid}
        info[name] = {
            "name": name,
            "token": token,
            "principal_id": pid,
            "installation_id": installation_id,
            "scopes": scopes,
        }
    token_file = tmp_path / "wren" / "agent-tokens.json"
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(
        json.dumps({"schema_version": 1, "installation_id": installation_id, "tokens": tokens_meta}),
        encoding="utf-8",
    )
    os.chmod(token_file, 0o600)
    return info


def _local_client(app) -> TestClient:
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    client.get("/")
    return client


def test_schema_v1_to_v2_migration_preserves_approvals_and_supports_superseded(tmp_path):
    db_path = tmp_path / "agentwork.db"
    key = load_or_create_installation_key(tmp_path / "wren", principals_exist=False)
    req = _make_principal(key, "tok-req", "requester", ["read", "write"])
    digest = "a" * 64

    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        f"""
        PRAGMA foreign_keys=ON;
        CREATE TABLE sessions (
            session_id TEXT PRIMARY KEY,
            principal_id TEXT NOT NULL CHECK(length(principal_id)=64),
            agent TEXT NOT NULL,
            installation_id TEXT NOT NULL CHECK(length(installation_id)=32),
            context_json TEXT NOT NULL DEFAULT '{{}}',
            created REAL NOT NULL,
            updated REAL NOT NULL,
            UNIQUE(session_id, principal_id)
        );
        CREATE TABLE actions (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            principal_id TEXT NOT NULL CHECK(length(principal_id)=64),
            agent TEXT NOT NULL,
            installation_id TEXT NOT NULL CHECK(length(installation_id)=32),
            tool TEXT NOT NULL,
            args_json TEXT NOT NULL,
            semantic_args_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued',
            progress REAL NOT NULL DEFAULT 0.0,
            cancel_requested INTEGER NOT NULL DEFAULT 0,
            receipt_json TEXT,
            error TEXT,
            created REAL NOT NULL,
            updated REAL NOT NULL,
            UNIQUE(id, session_id, principal_id),
            UNIQUE(id, tool),
            FOREIGN KEY(session_id, principal_id) REFERENCES sessions(session_id, principal_id)
        );
        CREATE TABLE approvals (
            action_id TEXT PRIMARY KEY,
            requester_principal_id TEXT NOT NULL CHECK(length(requester_principal_id)=64),
            session_id TEXT NOT NULL,
            tool TEXT NOT NULL,
            semantic_args_json TEXT NOT NULL,
            digest_sha256 TEXT NOT NULL CHECK(length(digest_sha256)=64),
            policy_version TEXT NOT NULL CHECK(length(policy_version)>0),
            adapter_version TEXT NOT NULL,
            expected_postcondition_json TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pending','approved','denied','expired','consumed')),
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            decided_at REAL,
            approver_principal_id TEXT CHECK(length(approver_principal_id)=64),
            decision_reason TEXT,
            CHECK(approver_principal_id IS NULL OR approver_principal_id != requester_principal_id),
            CHECK(
                (status='pending' AND decided_at IS NULL AND approver_principal_id IS NULL) OR
                (status IN ('approved','denied','consumed') AND decided_at IS NOT NULL
                    AND approver_principal_id IS NOT NULL) OR
                (status='expired' AND decided_at IS NOT NULL AND approver_principal_id IS NULL)
            ),
            FOREIGN KEY(action_id, session_id, requester_principal_id)
                REFERENCES actions(id, session_id, principal_id),
            FOREIGN KEY(action_id, tool) REFERENCES actions(id, tool)
        );
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            principal_id TEXT NOT NULL,
            topic TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            ts REAL NOT NULL,
            FOREIGN KEY(session_id, principal_id) REFERENCES sessions(session_id, principal_id)
        );
        CREATE TABLE policies (
            principal_id TEXT PRIMARY KEY CHECK(length(principal_id)=64),
            agent TEXT NOT NULL,
            installation_id TEXT NOT NULL CHECK(length(installation_id)=32),
            quota_per_min REAL NOT NULL DEFAULT 60.0,
            quota_per_day REAL NOT NULL DEFAULT 2000.0,
            write_allowed INTEGER NOT NULL DEFAULT 1,
            window_min INTEGER NOT NULL DEFAULT 1,
            window_day INTEGER NOT NULL DEFAULT 1440,
            used_min REAL NOT NULL DEFAULT 0.0,
            used_day REAL NOT NULL DEFAULT 0.0,
            reset_min REAL NOT NULL,
            reset_day REAL NOT NULL
        );
        CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO schema_meta(key, value) VALUES ('schema_version', '1');
        INSERT INTO sessions VALUES (
            's1', '{req["principal_id"]}', 'requester', '{req["installation_id"]}', '{{}}', 1.0, 1.0
        );
        INSERT INTO actions VALUES (
            'a1', 's1', '{req["principal_id"]}', 'requester', '{req["installation_id"]}',
            'ren_files', '{{"op":"write","path":"a.txt","content":"v1"}}',
            '{{"op":"write","path":"a.txt","content":"v1"}}',
            'awaiting_approval', 0.0, 0, NULL, NULL, 1.0, 1.0
        );
        INSERT INTO approvals VALUES (
            'a1', '{req["principal_id"]}', 's1', 'ren_files',
            '{{"op":"write","path":"a.txt","content":"v1"}}', '{digest}', 'policy-v1', 'workspace-v1',
            '{{}}', 'pending', 1.0, 9999999999.0, NULL, NULL, NULL
        );
        PRAGMA user_version=1;
        """
    )
    conn.commit()
    conn.close()

    ledger = AgentWorkLedger(str(db_path))
    assert ledger._conn.execute("PRAGMA user_version").fetchone()[0] == 2
    assert ledger._conn.execute("PRAGMA foreign_key_check").fetchall() == []
    row = ledger._conn.execute("SELECT * FROM approvals WHERE action_id='a1'").fetchone()
    assert row["approval_version"] == 1
    assert row["status"] == "pending"

    # Reopening is idempotent
    ledger2 = AgentWorkLedger(str(db_path))
    assert ledger2._conn.execute("PRAGMA user_version").fetchone()[0] == 2


def test_revise_creates_new_digest_supersedes_old_and_blocks_stale_replay(tmp_path):
    key = load_or_create_installation_key(tmp_path / "wren", principals_exist=False)
    requester = _make_principal(key, "tok-req", "requester", ["read", "write"])
    approver = _make_principal(key, "tok-app", "approver", ["read", "approve"])

    ledger = AgentWorkLedger(str(tmp_path / "agentwork.db"))
    ws = AgentWorkspace(controller=None, ledger=ledger)
    ws.begin("sess-1", requester)
    args_v1 = {"op": "write", "path": "a.txt", "content": "draft v1"}
    action, _ = ledger.reserve_action("sess-1", requester, "ren_files", args_v1)
    aid = action["id"]
    ap_v1 = ws.bridge.open(aid, expected_postcondition={"type": "file_written", "path": "a.txt"})
    digest_v1 = ap_v1["digest_sha256"]

    args_v2 = {"op": "write", "path": "a.txt", "content": "edited v2"}
    ap_v2 = ws.bridge.revise(
        aid,
        args_v2,
        approver,
        approve=True,
        reason="tightened copy",
        expected_digest=digest_v1,
    )
    assert ap_v2["approval_version"] == 2
    assert ap_v2["status"] == "approved"
    assert ap_v2["digest_sha256"] != digest_v1
    assert ap_v2["semantic_args"]["content"] == "edited v2"

    versions = ws.bridge.list_versions(aid, approver)
    assert len(versions) == 2
    assert versions[0]["status"] == "superseded"
    assert versions[0]["superseded_by_digest"] == ap_v2["digest_sha256"]
    assert versions[1]["status"] == "approved"

    # Replaying old v1 args is rejected
    _, claimed_old = ledger.claim_approved(
        aid, requester, tool="ren_files", args=args_v1, session_id="sess-1"
    )
    assert claimed_old is False

    # Continuing with revised v2 args succeeds
    _, claimed_new = ledger.claim_approved(
        aid, requester, tool="ren_files", args=args_v2, session_id="sess-1"
    )
    assert claimed_new is True
    done = ledger.complete(aid, {"ok": True})
    assert done["status"] == "completed"

    versions_after = ws.bridge.list_versions(aid, approver)
    assert versions_after[0]["status"] == "superseded"
    assert versions_after[1]["status"] == "consumed"

    # Revising again with stale digest fails
    with pytest.raises(AgentWorkError):
        ws.bridge.revise(
            aid, {"op": "write", "path": "a.txt", "content": "v3"}, approver, expected_digest=digest_v1
        )


def test_requester_cannot_self_revise_or_self_approve_and_scope_enforced(tmp_path):
    key = load_or_create_installation_key(tmp_path / "wren", principals_exist=False)
    requester = _make_principal(key, "tok-req", "requester", ["*"])
    reader = _make_principal(key, "tok-read", "reader", ["read"])
    approver = _make_principal(key, "tok-app", "approver", ["approve"])

    ledger = AgentWorkLedger(str(tmp_path / "agentwork.db"))
    ws = AgentWorkspace(controller=None, ledger=ledger)
    ws.begin("sess-2", requester)
    args_v1 = {"op": "write", "path": "b.txt", "content": "one"}
    action, _ = ledger.reserve_action("sess-2", requester, "ren_files", args_v1)
    aid = action["id"]
    ws.bridge.open(aid)

    # Requester cannot self-revise even with "*" scope
    with pytest.raises(AgentWorkError, match="self approval"):
        ws.bridge.revise(aid, {"op": "write", "path": "b.txt", "content": "two"}, requester, approve=True)

    # Reader cannot revise
    with pytest.raises(AgentWorkError, match="approval scope"):
        ws.bridge.revise(aid, {"op": "write", "path": "b.txt", "content": "two"}, reader)

    # Identical args rejected
    with pytest.raises(AgentWorkError, match="differ"):
        ws.bridge.revise(aid, args_v1, approver)

    # Tool scopes
    assert tool_allowed({"scopes": ["read"]}, "ren_approval_revise", {}) is False
    assert tool_allowed({"scopes": ["write"]}, "ren_approval_revise", {}) is False
    assert tool_allowed({"scopes": ["admin"]}, "ren_approval_revise", {}) is False
    assert tool_allowed({"scopes": ["approve"]}, "ren_approval_revise", {}) is True
    assert tool_allowed({"scopes": ["*"]}, "ren_approval_revise", {}) is True


def test_mcp_and_rest_editable_approval_card_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("WREN_MEMORY_DB", str(tmp_path / "memory.db"))
    info = _write_tokens(
        tmp_path,
        {
            "writer": ("tok-writer", ["read", "write"]),
            "approver": ("tok-approver", ["read", "approve"]),
            "reader": ("tok-reader", ["read"]),
        },
    )
    ctrl = WrenController()
    ctrl._agentwork = AgentWorkspace(ctrl, AgentWorkLedger(str(tmp_path / "agentwork.db")))
    app = create_app(controller=ctrl, auth_token="master-s5")

    writer = info["writer"]
    approver = info["approver"]
    reader = info["reader"]

    # Create action + pending approval
    ctrl.agentwork.begin("sess-rest", writer)
    action, _ = ctrl.agentwork.ledger.reserve_action(
        "sess-rest", writer, "ren_files", {"op": "write", "path": "note.md", "content": "old"}
    )
    aid = action["id"]
    ap = ctrl.agentwork.bridge.open(aid)

    bearer = TestClient(app, base_url="http://127.0.0.1:8765")
    # Reader gets 403 on revise
    assert (
        bearer.post(
            f"/api/approvals/{aid}/revise",
            json={"revised_args": {"op": "write", "path": "note.md", "content": "bad"}},
            headers={"Authorization": f"Bearer {reader['token']}"},
        ).status_code
        == 403
    )

    # Approver lists pending and revises via REST
    r_list = bearer.get("/api/approvals", headers={"Authorization": f"Bearer {approver['token']}"})
    assert r_list.status_code == 200
    assert any(p["action_id"] == aid for p in r_list.json()["approvals"])

    r_rev = bearer.post(
        f"/api/approvals/{aid}/revise",
        json={
            "revised_args": {"op": "write", "path": "note.md", "content": "new rest"},
            "approve": False,
            "reason": "edited on card",
            "expected_digest": ap["digest_sha256"],
        },
        headers={"Authorization": f"Bearer {approver['token']}"},
    )
    assert r_rev.status_code == 200
    assert r_rev.json()["approval_version"] == 2
    assert r_rev.json()["status"] == "pending"

    # Approver revises again via in-process MCP
    tok = mcp_server.current_agent.set(
        {
            "principal_id": approver["principal_id"],
            "installation_id": approver["installation_id"],
            "name": "approver",
            "scopes": approver["scopes"],
        }
    )
    try:
        mcp_rev = mcp_server._dispatch_local(
            ctrl,
            "ren_approval_revise",
            {
                "action_id": aid,
                "revised_args": {"op": "write", "path": "note.md", "content": "new mcp"},
                "approve": True,
                "reason": "final edit",
                "expected_digest": r_rev.json()["digest_sha256"],
            },
        )
    finally:
        mcp_server.current_agent.reset(tok)
    assert mcp_rev["approval_version"] == 3
    assert mcp_rev["status"] == "approved"

    # Orb HTML includes editable approval card controls
    local = _local_client(app)
    html = local.get("/").text
    assert 'id="approval-card"' in html
    assert 'id="approval-args-input"' in html

    # Audit log recorded approval.revise
    audit_files = list((tmp_path / "wren" / "audit").glob("*.md"))
    assert audit_files
    assert "approval.revise" in audit_files[0].read_text(encoding="utf-8")
