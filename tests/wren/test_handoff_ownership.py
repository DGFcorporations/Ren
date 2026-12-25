"""Tests for S2 accountable principal-bound handoffs and daily redacted Markdown audit."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from wren.core.controller import WrenController
from wren.core.identity import (
    derive_installation_id,
    derive_principal_id,
    load_or_create_installation_key,
)
from wren.mcp import server as mcp_server
from wren.memory.store import MemoryStore
from wren.ui.orb_preview import create_app


def _write_tokens(tmp_path: Path, entries: dict[str, tuple[str, list[str]]]) -> dict[str, dict]:
    key = load_or_create_installation_key(tmp_path / "wren", principals_exist=False)
    installation_id = derive_installation_id(key)
    tokens_meta = {}
    info = {}
    for name, (token, scopes) in entries.items():
        pid = derive_principal_id(key, token)
        tokens_meta[token] = {"name": name, "scopes": scopes, "principal_id": pid}
        info[name] = {"token": token, "principal_id": pid, "scopes": scopes}
    token_file = tmp_path / "wren" / "agent-tokens.json"
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(
        json.dumps({"schema_version": 1, "installation_id": installation_id, "tokens": tokens_meta}),
        encoding="utf-8",
    )
    os.chmod(token_file, 0o600)
    return info


def test_legacy_migration_marks_rows_and_blocks_remote_access(tmp_path):
    db_path = tmp_path / "memory.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE facts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT NOT NULL, value TEXT NOT NULL, tags TEXT NOT NULL DEFAULT '',
            created REAL NOT NULL, updated REAL NOT NULL, UNIQUE(key)
        );
        CREATE VIRTUAL TABLE facts_fts USING fts5(key, value, tags);
        CREATE TABLE agents (
            name TEXT PRIMARY KEY, capabilities TEXT NOT NULL DEFAULT '[]', last_seen REAL NOT NULL
        );
        CREATE TABLE handoffs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task TEXT NOT NULL, requires TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'open',
            created_by TEXT NOT NULL DEFAULT 'ren', claimed_by TEXT,
            result TEXT, created REAL NOT NULL, updated REAL NOT NULL
        );
        INSERT INTO handoffs(task, requires, status, created_by, claimed_by, created, updated)
        VALUES ('legacy open', '[]', 'open', 'oldbot', NULL, 1.0, 1.0);
        INSERT INTO handoffs(task, requires, status, created_by, claimed_by, created, updated)
        VALUES ('legacy claimed', '[]', 'claimed', 'oldbot', 'oldworker', 1.0, 1.0);
        """
    )
    conn.commit()
    conn.close()

    store = MemoryStore(str(db_path))
    ver = store._conn.execute("PRAGMA user_version").fetchone()[0]
    assert ver == 2

    # Master/local sees legacy rows with legacy: prefixes
    all_rows = store.list_handoffs(principal={"scopes": ["*"]})
    assert len(all_rows) == 2
    by_task = {r["task"]: r for r in all_rows}
    assert by_task["legacy open"]["creator_principal"] == "legacy:oldbot"
    assert by_task["legacy claimed"]["creator_principal"] == "legacy:oldbot"
    assert by_task["legacy claimed"]["claimant_principal"] == "legacy:oldworker"

    # Remote non-master cannot see legacy rows
    remote = {"principal_id": "p-remote-1", "scopes": ["read", "write"]}
    assert store.list_handoffs(principal=remote) == []

    # Remote non-master cannot claim legacy open row
    assert store.claim_handoff("remote", [], claimant_principal="p-remote-1") is None

    # Remote non-master cannot complete legacy claimed row
    with pytest.raises(PermissionError):
        store.complete_handoff(
            by_task["legacy claimed"]["id"], "hijack", claimant_principal="p-remote-1"
        )

    # Reopening is idempotent
    store2 = MemoryStore(str(db_path))
    assert store2._conn.execute("PRAGMA user_version").fetchone()[0] == 2


def test_handoff_create_claim_complete_binds_principal_across_mcp_and_rest(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("WREN_MEMORY_DB", str(tmp_path / "memory.db"))
    info = _write_tokens(
        tmp_path,
        {
            "alpha": ("tok-alpha", ["read", "write"]),
            "beta": ("tok-beta", ["read", "write"]),
        },
    )
    ctrl = WrenController()
    app = create_app(controller=ctrl, auth_token="master-s2")
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    hdr_a = {"Authorization": f"Bearer {info['alpha']['token']}"}
    hdr_b = {"Authorization": f"Bearer {info['beta']['token']}"}

    # --- REST path ---
    r_create = client.post("/api/handoffs", json={"task": "rest task", "requires": ["shell"]}, headers=hdr_a)
    assert r_create.status_code == 200
    hid = r_create.json()["id"]
    assert r_create.json()["creator_principal"] == info["alpha"]["principal_id"]

    # Caller-supplied agent name & capabilities MUST NOT be trusted
    r_spoof = client.post(
        "/api/handoffs/claim",
        json={"agent": "spoofed_bart", "capabilities": ["shell"]},
        headers=hdr_b,
    )
    assert r_spoof.status_code == 200
    assert r_spoof.json() == {"status": "no_open_handoffs"}

    # Register beta's capability under beta's authenticated principal
    r_hello = client.post(
        "/api/agents/hello",
        json={"name": "beta", "capabilities": ["shell"]},
        headers=hdr_b,
    )
    assert r_hello.status_code == 200

    r_claim = client.post(
        "/api/handoffs/claim",
        json={"agent": "spoofed_bart", "capabilities": []},
        headers=hdr_b,
    )
    assert r_claim.status_code == 200
    assert r_claim.json()["id"] == hid
    assert r_claim.json()["claimed_by"] == "beta"
    assert r_claim.json()["claimant_principal"] == info["beta"]["principal_id"]

    # Cross-principal complete denied (alpha != beta)
    r_bad = client.post(f"/api/handoffs/{hid}/complete", json={"result": "steal"}, headers=hdr_a)
    assert r_bad.status_code == 403

    # Claimant completes successfully
    r_ok = client.post(f"/api/handoffs/{hid}/complete", json={"result": "done"}, headers=hdr_b)
    assert r_ok.status_code == 200
    assert r_ok.json()["status"] == "done"

    # --- In-process MCP path ---
    agent_a = {"principal_id": info["alpha"]["principal_id"], "name": "alpha", "scopes": ["read", "write"]}
    agent_b = {"principal_id": info["beta"]["principal_id"], "name": "beta", "scopes": ["read", "write"]}

    t = mcp_server.current_agent.set(agent_a)
    try:
        created = mcp_server._dispatch_local(
            ctrl, "ren_handoff_create", {"task": "mcp task", "requires": ["shell"]}
        )
    finally:
        mcp_server.current_agent.reset(t)
    hid2 = created["id"]
    assert created["creator_principal"] == info["alpha"]["principal_id"]

    t = mcp_server.current_agent.set(agent_b)
    try:
        claimed = mcp_server._dispatch_local(
            ctrl, "ren_handoff_claim", {"agent": "fake", "capabilities": []}
        )
    finally:
        mcp_server.current_agent.reset(t)
    assert claimed["id"] == hid2
    assert claimed["claimant_principal"] == info["beta"]["principal_id"]

    t = mcp_server.current_agent.set(agent_a)
    try:
        with pytest.raises(mcp_server.MCPError):
            mcp_server._dispatch_local(
                ctrl, "ren_handoff_complete", {"id": hid2, "result": "hijack"}
            )
    finally:
        mcp_server.current_agent.reset(t)

    t = mcp_server.current_agent.set(agent_b)
    try:
        done = mcp_server._dispatch_local(
            ctrl, "ren_handoff_complete", {"id": hid2, "result": "verified"}
        )
    finally:
        mcp_server.current_agent.reset(t)
    assert done["status"] == "done"


def test_token_metadata_capabilities_supported_for_claim(tmp_path):
    store = MemoryStore(str(tmp_path / "memory.db"))
    store.create_handoff("gpu task", requires=["gpu"], created_by="alpha", creator_principal="p-a")
    caps = mcp_server._trusted_capabilities(
        {"principal_id": "p-gpu", "name": "worker", "capabilities": ["gpu"]},
        store,
    )
    assert "gpu" in caps
    claimed = store.claim_handoff("worker", caps, claimant_principal="p-gpu")
    assert claimed is not None
    assert claimed["claimant_principal"] == "p-gpu"


def test_daily_markdown_audit_logs_and_redacts_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("WREN_MEMORY_DB", str(tmp_path / "memory.db"))
    info = _write_tokens(
        tmp_path,
        {"alpha": ("tok-alpha", ["read", "write"])},
    )
    ctrl = WrenController()
    app = create_app(controller=ctrl, auth_token="master-s2")
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    hdr = {"Authorization": f"Bearer {info['alpha']['token']}"}

    task = "use Bearer super_secret_token_value_12345 and api_key=sk-proj-secret999\n| fake | row |"
    r1 = client.post("/api/handoffs", json={"task": task, "requires": []}, headers=hdr)
    assert r1.status_code == 200
    hid = r1.json()["id"]
    r2 = client.post("/api/handoffs/claim", json={"agent": "alpha", "capabilities": []}, headers=hdr)
    assert r2.status_code == 200
    r3 = client.post(
        f"/api/handoffs/{hid}/complete",
        json={"result": "done api_key=sk-proj-secret999"},
        headers=hdr,
    )
    assert r3.status_code == 200

    audit_dir = tmp_path / "wren" / "audit"
    md_files = list(audit_dir.glob("*.md"))
    assert len(md_files) == 1
    audit_file = md_files[0]
    assert stat.S_IMODE(audit_file.stat().st_mode) == 0o600
    content = audit_file.read_text(encoding="utf-8")
    assert "handoff.create" in content
    assert "handoff.claim" in content
    assert "handoff.complete" in content
    assert "[REDACTED]" in content
    assert "super_secret_token_value_12345" not in content
    assert "sk-proj-secret999" not in content
    assert "\n| fake | row |" not in content
