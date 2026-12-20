"""Tests for S1 trace wiring across HTTP middleware and MCP server dispatch."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from wren.core.auth import tool_allowed
from wren.core.controller import WrenController
from wren.core.identity import derive_installation_id, derive_principal_id, load_or_create_installation_key
from wren.mcp import server as mcp_server
from wren.ui.orb_preview import create_app


def _write_agent_tokens(tmp_path: Path, entries: dict[str, tuple[str, list[str]]]) -> dict[str, str]:
    key = load_or_create_installation_key(tmp_path / "wren", principals_exist=False)
    installation_id = derive_installation_id(key)
    tokens_meta = {}
    raw_by_name = {}
    for name, (token, scopes) in entries.items():
        tokens_meta[token] = {
            "name": name,
            "scopes": scopes,
            "principal_id": derive_principal_id(key, token),
        }
        raw_by_name[name] = token
    payload = {
        "schema_version": 1,
        "installation_id": installation_id,
        "tokens": tokens_meta,
    }
    token_file = tmp_path / "wren" / "agent-tokens.json"
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(token_file, 0o600)
    return raw_by_name


def _local_client(app) -> TestClient:
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    client.get("/")
    return client


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_http_route_emits_single_span_without_args_or_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    ctrl = WrenController()
    app = create_app(controller=ctrl, auth_token="master-tok-s1")
    client = _local_client(app)

    res = client.post(
        "/api/memory/remember?q=SECRET_QUERY_888",
        json={"key": "secret_k", "value": "SUPER_SECRET_BODY_VALUE_999"},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert res.status_code == 200

    traces_path = tmp_path / "wren" / "traces.jsonl"
    raw = traces_path.read_text(encoding="utf-8")
    assert "SUPER_SECRET_BODY_VALUE_999" not in raw
    assert "SECRET_QUERY_888" not in raw

    spans = _read_jsonl(traces_path)
    http_spans = [
        s for s in spans
        if s["name"] == "http.request" and s["attributes"]["route"] == "/api/memory/remember"
    ]
    assert len(http_spans) == 1
    attrs = http_spans[0]["attributes"]
    assert attrs["method"] == "POST"
    assert attrs["http.status_code"] == 200
    assert attrs["principal_id"]
    assert http_spans[0]["status"] == "ok"
    assert http_spans[0]["duration_ms"] >= 0


def test_mcp_local_dispatch_emits_single_span_without_args(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    ctrl = WrenController()
    agent = {"principal_id": "p-test-mcp-1", "name": "writer", "scopes": ["write"]}
    tok_agent = mcp_server.current_agent.set(agent)
    tok_ctrl = mcp_server.local_controller.set(ctrl)
    try:
        out = mcp_server.dispatch("ren_memory_remember", {"key": "k", "value": "SECRET_MCP_ARG_777"})
    finally:
        mcp_server.current_agent.reset(tok_agent)
        mcp_server.local_controller.reset(tok_ctrl)

    assert out["key"] == "k"
    traces_path = tmp_path / "wren" / "traces.jsonl"
    raw = traces_path.read_text(encoding="utf-8")
    assert "SECRET_MCP_ARG_777" not in raw

    spans = _read_jsonl(traces_path)
    assert len(spans) == 1
    assert spans[0]["name"] == "mcp.tool"
    assert spans[0]["attributes"]["tool"] == "ren_memory_remember"
    assert spans[0]["attributes"]["principal_id"] == "p-test-mcp-1"
    assert spans[0]["status"] == "ok"
    assert spans[0]["duration_ms"] >= 0


def test_mcp_http_no_double_counting(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    ctrl = WrenController()
    app = create_app(controller=ctrl, auth_token="master-tok-s1")
    client = TestClient(app, base_url="http://127.0.0.1:8765")

    # Middleware must NOT emit an http.request span for /mcp or /mcp/
    client.post("/mcp", headers={"Authorization": "Bearer wrong-token"})
    traces_path = tmp_path / "wren" / "traces.jsonl"
    spans = _read_jsonl(traces_path)
    mcp_http = [
        s for s in spans
        if s["name"] == "http.request" and s["attributes"]["route"].startswith("/mcp")
    ]
    assert mcp_http == []

    # Stdio proxy path (local_controller is None) must emit 0 client-side spans
    agent = {"principal_id": "p-stdio", "name": "reader", "scopes": ["read"]}
    tok_agent = mcp_server.current_agent.set(agent)
    tok_ctrl = mcp_server.local_controller.set(None)
    try:
        with patch.object(mcp_server, "_request", return_value={"status": "ready"}):
            mcp_server.dispatch("ren_status", {})
    finally:
        mcp_server.current_agent.reset(tok_agent)
        mcp_server.local_controller.reset(tok_ctrl)

    assert _read_jsonl(traces_path) == []


def test_traces_endpoint_and_tool_auth_enforcement(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    tokens = _write_agent_tokens(
        tmp_path,
        {
            "reader": ("tok-read-1", ["read"]),
            "writer": ("tok-write-1", ["write"]),
            "approver": ("tok-approve-1", ["approve"]),
            "adminbot": ("tok-admin-1", ["admin"]),
        },
    )
    ctrl = WrenController()
    app = create_app(controller=ctrl, auth_token="master-tok-s1")

    anon = TestClient(app, base_url="http://127.0.0.1:8765")
    assert anon.get("/api/traces").status_code == 401
    hdr_read = {"Authorization": f"Bearer {tokens['reader']}"}
    hdr_write = {"Authorization": f"Bearer {tokens['writer']}"}
    hdr_approve = {"Authorization": f"Bearer {tokens['approver']}"}
    assert anon.get("/api/traces", headers=hdr_read).status_code == 403
    assert anon.get("/api/traces", headers=hdr_write).status_code == 403
    assert anon.get("/api/traces", headers=hdr_approve).status_code == 403

    r_admin = anon.get("/api/traces", headers={"Authorization": f"Bearer {tokens['adminbot']}"})
    assert r_admin.status_code == 200
    assert isinstance(r_admin.json()["traces"], list)

    r_master = anon.get("/api/traces", headers={"Authorization": "Bearer master-tok-s1"})
    assert r_master.status_code == 200

    local = _local_client(app)
    r_local = local.get("/api/traces?limit=5")
    assert r_local.status_code == 200
    assert isinstance(r_local.json()["traces"], list)

    assert tool_allowed({"scopes": ["read"]}, "ren_trace_list", {}) is False
    assert tool_allowed({"scopes": ["write"]}, "ren_trace_list", {}) is False
    assert tool_allowed({"scopes": ["approve"]}, "ren_trace_list", {}) is False
    assert tool_allowed({"scopes": ["admin"]}, "ren_trace_list", {}) is True
    assert tool_allowed({"scopes": ["read", "admin"]}, "ren_trace_list", {}) is True
    assert tool_allowed({"scopes": ["*"]}, "ren_trace_list", {}) is True


def test_trace_log_rotates_at_max_bytes(tmp_path):
    from wren.wave3.telemetry import TaskTelemetry

    log_path = tmp_path / "traces.jsonl"
    tel = TaskTelemetry(audit_log_path=log_path, max_log_bytes=256)
    for i in range(6):
        tel.record_span("mcp.tool", {"tool": f"t{i}", "principal_id": "p1"}, duration_ms=1.0)

    rotated = tmp_path / "traces.jsonl.1"
    assert rotated.exists()
    assert log_path.exists()
    assert log_path.stat().st_size < 1024


def test_telemetry_write_failure_drops_span_never_blocks(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    ctrl = WrenController()
    app = create_app(controller=ctrl, auth_token="master-tok-s1")
    # Point traces log at a directory so opening it raises OSError
    bad_dir = tmp_path / "unwritable_dir"
    bad_dir.mkdir()
    ctrl.telemetry.audit_log_path = bad_dir

    client = _local_client(app)
    res = client.get("/api/status")
    assert res.status_code == 200

    out = mcp_server._dispatch_local(ctrl, "ren_status", {})
    assert "state" in out
