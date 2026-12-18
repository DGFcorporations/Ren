"""Streamable-HTTP MCP transport mounted at /mcp (contract: docs/MCP_SERVER.md)."""

import contextvars
import hashlib
import io
import json
import sys
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from wren.core.controller import WrenController
from wren.mcp import server
from wren.mcp.server import TOOLS
from wren.ui.orb_preview import create_app

try:
    import mcp  # noqa: F401

    MCP_AVAILABLE = True
except ImportError:
    MCP_AVAILABLE = False

pytestmark = pytest.mark.skipif(not MCP_AVAILABLE, reason="mcp package not installed")

MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
MASTER_TOKEN = "master-token"
MASTER_AGENT = {
    "principal_id": "a" * 64,
    "name": "master",
    "scopes": ["*"],
    "installation_id": "b" * 32,
}


def principal(name: str, scopes: list[str], seed: str) -> dict:
    return {
        "principal_id": hashlib.sha256(seed.encode("utf-8")).hexdigest(),
        "name": name,
        "scopes": scopes,
        "installation_id": hashlib.sha256(f"installation:{seed}".encode()).hexdigest()[:32],
    }


@pytest.fixture(autouse=True)
def isolated_identity_store(tmp_path, monkeypatch):
    monkeypatch.delenv("WREN_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("WREN_STDIO_TOKEN", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(server, "stdio_credential", None, raising=False)
    monkeypatch.setattr(
        server, "current_agent", contextvars.ContextVar("test_current_agent", default=None)
    )


def auth_headers(**extra: str) -> dict:
    return {**MCP_HEADERS, "authorization": f"Bearer {MASTER_TOKEN}", **extra}


@contextmanager
def local_session(agent: dict | None, controller):
    """Simulates an authenticated in-process call: resolved principal + live controller."""
    agent_token = server.current_agent.set(dict(agent) if agent else None)
    controller_token = server.local_controller.set(controller)
    try:
        yield
    finally:
        server.local_controller.reset(controller_token)
        server.current_agent.reset(agent_token)


@contextmanager
def local_master(controller):
    with local_session(MASTER_AGENT, controller):
        yield


def _initialize(client: TestClient, headers: dict | None = None) -> str:
    request_headers = {**auth_headers(), **(headers or {})}
    res = client.post(
        "/mcp",
        headers=request_headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        },
    )
    assert res.status_code == 200, res.text
    session_id = res.headers.get("mcp-session-id")
    assert session_id
    client.post(
        "/mcp",
        headers={**request_headers, "mcp-session-id": session_id},
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    return session_id


def test_mcp_initialize_and_tools_list():
    controller = WrenController(stt_provider="mock")
    with TestClient(create_app(controller, auth_token=MASTER_TOKEN)) as client:
        session_id = _initialize(client)
        res = client.post(
            "/mcp",
            headers={**auth_headers(), "mcp-session-id": session_id},
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        assert res.status_code == 200, res.text
        body = res.json()
        names = [t["name"] for t in body["result"]["tools"]]
        assert names == [t["name"] for t in TOOLS]
        assert "ren_paste_commit" in names
        assert "ren_browser" in names


def test_mcp_tools_call_dispatches_and_maps_errors():
    controller = WrenController(stt_provider="mock")
    with TestClient(create_app(controller, auth_token=MASTER_TOKEN)) as client:
        session_id = _initialize(client)
        headers = {**auth_headers(), "mcp-session-id": session_id}
        with patch("wren.mcp.server.dispatch", return_value={"ok": True, "state": "IDLE"}) as mocked:
            res = client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "ren_status", "arguments": {}},
                },
            )
            assert res.status_code == 200, res.text
            result = res.json()["result"]
            assert result["isError"] is False
            payload = json.loads(result["content"][0]["text"])
            assert payload == {"ok": True, "state": "IDLE"}
            mocked.assert_called_once_with("ren_status", {})

        res_err = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "ren_nope", "arguments": {}},
            },
        )
        assert res_err.status_code == 200, res_err.text
        err_result = res_err.json()["result"]
        assert err_result["isError"] is True
        assert "Unknown tool" in err_result["content"][0]["text"]


def test_mcp_rejects_invalid_loopback_credential_without_local_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    controller = WrenController(stt_provider="mock")
    with TestClient(create_app(controller, auth_token="master-token")) as client:
        res = client.post(
            "/mcp",
            headers={**MCP_HEADERS, "authorization": "Bearer invalid-token"},
            json={},
        )
        assert res.status_code == 401


def test_mcp_read_and_conversation_do_not_acquire_remote_lease(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    controller = WrenController(stt_provider="mock")
    headers = {**MCP_HEADERS, "authorization": "Bearer master-token"}
    with TestClient(create_app(controller, auth_token="master-token")) as client:
        session_id = _initialize(client, headers)
        assert controller.remote_session_active is False
        with patch("wren.mcp.server.dispatch", return_value={"text": "hello"}) as mocked:
            for msg_id, (name, args) in enumerate(
                (("ren_status", {}), ("ren_converse", {"text": "hi"})), start=10
            ):
                result = _tools_call(client, session_id, msg_id, name, args, headers=headers)
                assert result["isError"] is False
                assert controller.remote_session_active is False
        assert mocked.call_count == 2


def test_mcp_mutation_acquires_remote_lease(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    controller = WrenController(stt_provider="mock")
    headers = {**MCP_HEADERS, "authorization": "Bearer master-token"}
    with TestClient(create_app(controller, auth_token="master-token")) as client:
        session_id = _initialize(client, headers)
        with patch("wren.mcp.server.dispatch", return_value={"status": "ok"}):
            result = _tools_call(
                client, session_id, 12, "ren_dictate", {"text": "hi"}, headers=headers
            )
        assert result["isError"] is False
        assert controller.remote_session_active is True


def test_mcp_requires_auth_for_proxied_requests():
    controller = WrenController(stt_provider="mock")
    app = create_app(controller, auth_token="s3cret")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        # Direct non-loopback host without token -> 401 before MCP handling
        res = client.post("/mcp", headers={**MCP_HEADERS, "host": "203.0.113.10"}, json={})
        assert res.status_code == 401
        # Loopback peer but proxy-forwarded headers -> treated as non-loopback -> 401
        res_fwd = client.post(
            "/mcp",
            headers={**MCP_HEADERS, "x-forwarded-for": "203.0.113.10"},
            json={},
        )
        assert res_fwd.status_code == 401
        # Same forwarded headers with valid bearer -> passes auth (protocol error is fine, not 401)
        res_ok = client.post(
            "/mcp",
            headers={**MCP_HEADERS, "x-forwarded-for": "203.0.113.10", "authorization": "Bearer s3cret"},
            json={},
        )
        assert res_ok.status_code != 401


def test_status_reports_mcp_http_mounted():
    controller = WrenController(stt_provider="mock")
    with TestClient(
        create_app(controller, auth_token=MASTER_TOKEN), base_url="http://127.0.0.1"
    ) as client:
        client.get("/")
        body = client.get("/api/status").json()
        assert body["mcp_http_mounted"] is True


def _tools_call(
    client: TestClient,
    session_id: str,
    msg_id: int,
    name: str,
    arguments: dict,
    headers: dict | None = None,
):
    request_headers = {**auth_headers(), **(headers or {}), "mcp-session-id": session_id}
    res = client.post(
        "/mcp",
        headers=request_headers,
        json={"jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
              "params": {"name": name, "arguments": arguments}},
    )
    assert res.status_code == 200, res.text
    return res.json()["result"]


def test_mcp_tools_call_runs_locally_without_http_self_call(tmp_path, monkeypatch):
    """Local dispatch: MCP tools run against the live controller, never HTTP.

    The deployed failure was Cloudflare 1010 on the MCP tools' HTTP self-call
    to /api/*. With the controller registered by the transport, dispatch()
    must not call _request() at all — patch it to explode if it is reached.
    """
    monkeypatch.setenv("WREN_WORKSPACE", str(tmp_path))
    (tmp_path / "hello.txt").write_text("hi")
    controller = WrenController(stt_provider="mock")
    with TestClient(create_app(controller, auth_token=MASTER_TOKEN)) as client:
        session_id = _initialize(client)
        with patch("wren.mcp.server._request", side_effect=AssertionError("HTTP self-call made")):
            status = _tools_call(client, session_id, 10, "ren_status", {})
            assert status["isError"] is False
            payload = json.loads(status["content"][0]["text"])
            assert payload["mcp_http_mounted"] is True
            assert payload["state"] == "IDLE"

            screen = _tools_call(client, session_id, 11, "ren_screen_read", {"source": "desktop"})
            assert screen["isError"] is False
            desktop = json.loads(screen["content"][0]["text"])["desktop"]
            assert "app_name" in desktop and "window_title" in desktop

            files = _tools_call(client, session_id, 12, "ren_files", {"op": "list", "path": "."})
            assert files["isError"] is False
            listed = json.loads(files["content"][0]["text"])
            assert "hello.txt" in listed["files"]


def test_dispatch_local_status_matches_rest_status_shape(tmp_path, monkeypatch):
    """Local ren_status returns exactly the same keys as GET /api/status."""
    monkeypatch.setenv("WREN_WORKSPACE", str(tmp_path))
    controller = WrenController(stt_provider="mock")
    with TestClient(
        create_app(controller, auth_token=MASTER_TOKEN), base_url="http://127.0.0.1"
    ) as client:
        client.get("/")
        rest = client.get("/api/status").json()
        with (
            patch("wren.mcp.server._request", side_effect=AssertionError("HTTP self-call made")),
            local_master(controller),
        ):
            local = server.dispatch("ren_status", {})
        assert set(local) == set(rest)
        assert local["mcp_http_mounted"] is True


def test_dispatch_without_local_controller_still_uses_http():
    """Stdio bridge (no local controller) still forwards to the loopback API."""
    with patch("wren.mcp.server._request", return_value={"ok": True}) as mocked:
        with local_master(None):
            result = server.dispatch("ren_status", {})
    mocked.assert_called_once_with("GET", "/api/status")
    assert result == {"ok": True}


def test_dispatch_denies_unresolved_identity():
    """No resolved principal means no tool runs on either path."""
    with patch("wren.mcp.server._request", side_effect=AssertionError("dispatch reached")):
        with pytest.raises(server.MCPError, match="denied"):
            server.dispatch("ren_status", {})


def test_local_dispatch_calls_controller_for_llm_tools():
    """ren_converse/ren_dictate reach the controller directly (no HTTP)."""
    controller = MagicMock()
    controller.converse.return_value = "hello back"
    draft = MagicMock()
    draft.revision = 3
    draft.text = "dictated"
    controller.accept_dictation.return_value = draft
    with local_master(controller):
        with patch("wren.mcp.server._request", side_effect=AssertionError("HTTP self-call made")):
            out = server.dispatch("ren_converse", {"text": "hi"})
            assert out == {"type": "assistant_message", "text": "hello back", "requires_confirm": True}
            controller.converse.assert_called_once_with("hi", source="orb")
            out = server.dispatch("ren_dictate", {"text": "take this down"})
            assert out["status"] == "draft_ready"
            assert out["revision"] == 3
            assert out["text"] == "dictated"
            controller.accept_dictation.assert_called_once_with("take this down", source="mcp")


def test_stdio_denies_without_trusted_local_flag(monkeypatch, capsys):
    monkeypatch.setenv("WREN_STDIO_TOKEN", "stdio-token")
    with pytest.raises(server.StdioTrustError) as raised:
        server.establish_stdio_identity(trusted_local=False)
    assert "trusted-local" in str(raised.value)
    assert server.current_agent.get() is None
    assert "stdio-token" not in capsys.readouterr().out


def test_stdio_denies_trusted_local_without_a_credential(monkeypatch):
    monkeypatch.delenv("WREN_STDIO_TOKEN", raising=False)
    with pytest.raises(server.StdioTrustError) as raised:
        server.establish_stdio_identity(trusted_local=True)
    assert "WREN_STDIO_TOKEN" in str(raised.value)


def test_stdio_refuses_credential_the_workstation_does_not_accept(monkeypatch):
    monkeypatch.setenv("WREN_STDIO_TOKEN", "unknown-token")
    with patch("wren.mcp.server._request", side_effect=server.MCPError("GET /api/whoami failed (401)")):
        with pytest.raises(server.StdioTrustError) as raised:
            server.establish_stdio_identity(trusted_local=True)
    assert "authorization" in str(raised.value).lower()
    assert server.current_agent.get() is None


def test_stdio_resolves_principal_and_propagates_bearer(monkeypatch):
    principal = {
        "principal_id": "a" * 64,
        "name": "studio",
        "scopes": ["read"],
        "installation_id": "b" * 32,
    }
    monkeypatch.setenv("WREN_STDIO_TOKEN", "issued-token")
    monkeypatch.delenv("WREN_AUTH_TOKEN", raising=False)
    captured = []

    def fake_request(method, path, payload=None, timeout=30):
        captured.append((method, path))
        if path == "/api/whoami":
            return principal
        return {"ok": True}

    with patch("wren.mcp.server._request", side_effect=fake_request):
        agent = server.establish_stdio_identity(trusted_local=True)
    assert agent == principal
    assert server.current_agent.get() == principal
    with patch("wren.mcp.server._raw_request", side_effect=lambda *a, **k: {"ok": True}) as raw:
        server._request("GET", "/api/status")
    headers = raw.call_args.kwargs["headers"]
    assert headers["authorization"] == "Bearer issued-token"
    assert captured[0] == ("GET", "/api/whoami")


def test_main_requires_trusted_local_before_reading_stdin(monkeypatch, capsys):
    monkeypatch.setenv("WREN_STDIO_TOKEN", "issued-token")
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(sys, "argv", ["ren-mcp"])
    with pytest.raises(SystemExit) as raised:
        server.main()
    assert raised.value.code == 2
    err = capsys.readouterr().err
    assert "--trusted-local" in err
    assert "issued-token" not in err


def test_local_dispatch_keeps_confirm_gates(tmp_path, monkeypatch):
    """Confirm gates and validation survive the local path unchanged."""
    monkeypatch.setenv("WREN_WORKSPACE", str(tmp_path))
    controller = WrenController(stt_provider="mock")
    with local_master(controller):
        with pytest.raises(server.MCPError, match="confirm true"):
            server.dispatch("ren_paste_commit", {})
        with pytest.raises(server.MCPError, match="Invalid mode"):
            server.dispatch("ren_set_mode", {"mode": "nope"})
        preview = server.dispatch(
            "ren_files", {"op": "write", "path": "x.txt", "content": "hi"}
        )
        assert preview["requires_confirm"] is True
        assert preview["committed"] is False
        assert not (tmp_path / "x.txt").exists()
        assert server.dispatch("ren_set_mode", {"mode": "agent"}) == {
            "status": "ok", "mode": "agent",
        }


# ---------------- one engine, no bridge-local providers ----------------

def test_bridge_has_no_local_provider_or_engine_singletons():
    """Contract §0/acceptance 7: the bridge never builds its own providers or engines."""
    for removed in (
        "_LOCAL_CHAT_CONTROLLER",
        "_LOCAL_LIVE_ENGINE",
        "_get_local_chat_controller",
        "_get_local_live_engine",
        "_handle_live_context_http",
        "_handle_live_converse_http",
        "_handle_live_history_http",
    ):
        assert not hasattr(server, removed), removed


def test_local_live_tools_use_the_controllers_single_engine():
    controller = MagicMock()
    controller.live_snapshotter.capture.return_value = {"files": [], "windows": []}
    controller.live_engine.converse.return_value = {"type": "live_reply", "text": "grounded"}
    controller.live_engine.get_history.return_value = []
    with local_master(controller):
        with patch("wren.mcp.server._request", side_effect=AssertionError("HTTP self-call made")):
            assert server.dispatch("ren_live_context", {}) == {"files": [], "windows": []}
            assert server.dispatch("ren_live_converse", {"text": "hi"})["text"] == "grounded"
            assert server.dispatch("ren_live_history", {"op": "get"}) == {"turns": []}
    controller.live_snapshotter.capture.assert_called_once()
    controller.live_engine.converse.assert_called_once()


def test_local_live_tools_refuse_instead_of_building_an_engine():
    controller = WrenController(stt_provider="mock")
    assert controller.live_engine is None and controller.live_snapshotter is None
    with local_master(controller):
        for name, args in (
            ("ren_live_context", {}),
            ("ren_live_converse", {"text": "hi"}),
            ("ren_live_history", {"op": "get"}),
        ):
            with pytest.raises(server.MCPError, match="not ready"):
                server.dispatch(name, args)


def test_stdio_live_tools_propagate_the_http_failure(tmp_path, monkeypatch):
    """No fallback engine on HTTP failure: a denied self-call stays a denial."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    with local_master(None):
        with patch(
            "wren.mcp.server._request",
            side_effect=server.MCPError("GET /api/live/context failed (401): denied"),
        ):
            with pytest.raises(server.MCPError, match="401"):
                server.dispatch("ren_live_context", {})


# ---------------- remote confirm is not authority ----------------

MUTATING_CALLS = {
    "ren_paste_commit": {"confirm": True},
    "ren_browser": {"op": "click", "x": 40, "y": 90, "confirm": True},
    "ren_files": {"op": "write", "path": "x.txt", "content": "hi", "confirm": True},
}


@pytest.mark.parametrize(("tool", "args"), sorted(MUTATING_CALLS.items()))
def test_remote_confirm_only_opens_a_durable_approval(tool, args, tmp_path, monkeypatch):
    monkeypatch.setenv("WREN_WORKSPACE", str(tmp_path))
    controller = WrenController(stt_provider="mock")
    controller.browser._ensure = MagicMock(side_effect=AssertionError("browser must not launch"))
    with local_master(controller):
        out = server.dispatch(tool, args)
    assert out["type"] == "pending_approval", out
    assert out["committed"] is False
    assert out["requires_confirm"] is True
    assert len(out["action_id"]) == 32
    assert out["approval"]["status"] == "pending"
    assert out["approval"]["requester_principal_id"] == MASTER_AGENT["principal_id"]
    controller.browser._ensure.assert_not_called()
    assert not (tmp_path / "x.txt").exists()


def test_approved_continuation_executes_once_for_the_requester(tmp_path, monkeypatch):
    monkeypatch.setenv("WREN_WORKSPACE", str(tmp_path))
    controller = WrenController(stt_provider="mock")
    approver = principal("gatekeeper", ["approve"], "gatekeeper-token")
    args = {"op": "write", "path": "notes/x.txt", "content": "hello ren", "confirm": True}
    with local_master(controller):
        opened = server.dispatch("ren_files", args)
        action_id = opened["action_id"]
        with pytest.raises(server.MCPError, match="self approval"):
            server.dispatch("ren_work_resolve", {"action_id": action_id, "approved": True})
        denied = server.dispatch("ren_files", {**args, "action_id": action_id})
        assert denied["status"] == "awaiting_approval"
        assert denied["error"] == "approval required"
        assert not (tmp_path / "notes" / "x.txt").exists()
    with local_session(approver, controller):
        decided = server.dispatch("ren_work_resolve", {"action_id": action_id, "approved": True})
        assert decided["status"] == "approved"
        assert decided["approver_principal_id"] == approver["principal_id"]
    with local_master(controller):
        done = server.dispatch("ren_files", {**args, "action_id": action_id})
        assert done["status"] == "completed", done
        assert (tmp_path / "notes" / "x.txt").read_text() == "hello ren"
        replay = server.dispatch("ren_files", {**args, "action_id": action_id})
        assert replay["status"] == "completed"
    assert (tmp_path / "notes" / "x.txt").read_text() == "hello ren"


def test_continuation_under_mismatched_arguments_is_denied(tmp_path, monkeypatch):
    monkeypatch.setenv("WREN_WORKSPACE", str(tmp_path))
    controller = WrenController(stt_provider="mock")
    approver = principal("gatekeeper", ["approve"], "gatekeeper-token")
    args = {"op": "write", "path": "x.txt", "content": "first", "confirm": True}
    with local_master(controller):
        action_id = server.dispatch("ren_files", args)["action_id"]
    with local_session(approver, controller):
        server.dispatch("ren_work_resolve", {"action_id": action_id, "approved": True})
    with local_master(controller):
        tampered = server.dispatch(
            "ren_files", {**args, "content": "different", "action_id": action_id}
        )
        assert tampered["error"] == "approval continuation denied"
        assert not (tmp_path / "x.txt").exists()


def test_provider_local_approval_ids_never_execute_remotely(tmp_path, monkeypatch):
    """A workspace preview id is not an AgentWork action id, so it authorizes nothing."""
    monkeypatch.setenv("WREN_WORKSPACE", str(tmp_path))
    controller = WrenController(stt_provider="mock")
    preview = controller.workspace.write("notes/pending.txt", "draft", confirm=False)
    with local_master(controller):
        with pytest.raises(server.MCPError, match="not found"):
            server.dispatch(
                "ren_files",
                {"op": "write", "path": "notes/pending.txt", "content": "draft",
                 "approval_id": preview["approval_id"]},
            )
        with patch("wren.mcp.server._request", side_effect=AssertionError("browser launched")):
            with pytest.raises(server.MCPError, match="not found"):
                server.dispatch("ren_browser", {"op": "click", "x": 1, "y": 2,
                                                "approval_id": preview["approval_id"]})
    assert not (tmp_path / "notes" / "pending.txt").exists()
    assert not (tmp_path / "draft").exists()


# ---------------- ledger reads are owner-scoped ----------------

def test_work_reads_do_not_leak_another_principals_state(tmp_path, monkeypatch):
    monkeypatch.setenv("WREN_WORKSPACE", str(tmp_path))
    controller = WrenController(stt_provider="mock")
    reader = principal("other", ["read"], "other-token")
    writer = principal("other", ["write"], "other-write-token")
    with local_master(controller):
        began = server.dispatch("ren_work_begin", {})
        session_id = began["session_id"]
        opened = server.dispatch(
            "ren_files", {"op": "write", "path": "x.txt", "content": "hi", "confirm": True}
        )
        action_id = opened["action_id"]
        owner_sessions = len(controller.agentwork.ledger.list_sessions(MASTER_AGENT))
    with local_session(reader, controller):
        with pytest.raises(server.MCPError, match="not found"):
            server.dispatch("ren_work_status", {"action_id": action_id})
        for name, args in (
            ("ren_work_actions", {"session_id": session_id}),
            ("ren_work_poll", {"session_id": session_id}),
        ):
            with pytest.raises(server.MCPError, match="not found"):
                server.dispatch(name, args)
        # an untouched principal reads an empty ledger, never the owner's rows
        assert server.dispatch("ren_work_actions", {})["count"] == 0
        assert server.dispatch("ren_work_poll", {})["events"] == []
        assert server.dispatch("ren_work_approvals", {})["count"] == 0
        assert controller.agentwork.ledger.list_sessions(reader) == []
    with local_master(controller):
        assert len(controller.agentwork.ledger.list_sessions(MASTER_AGENT)) == owner_sessions
    with local_session(writer, controller):
        with pytest.raises(server.MCPError, match="not found"):
            server.dispatch("ren_work_cancel", {"action_id": action_id})
        with pytest.raises(server.MCPError, match="not found"):
            server.dispatch("ren_work_begin", {"session_id": session_id})
        with pytest.raises(server.MCPError, match="scope denied"):
            server.dispatch("ren_work_resolve", {"action_id": action_id, "approved": True})


def test_work_sessions_cannot_be_stolen_by_another_principal(tmp_path, monkeypatch):
    monkeypatch.setenv("WREN_WORKSPACE", str(tmp_path))
    controller = WrenController(stt_provider="mock")
    with local_master(controller):
        session_id = server.dispatch("ren_work_begin", {})["session_id"]
    with local_session(principal("other", ["*"], "other-token"), controller):
        with pytest.raises(server.MCPError, match="not found"):
            server.dispatch("ren_work_begin", {"session_id": session_id})


def test_work_policy_is_keyed_by_principal_not_display_name(tmp_path, monkeypatch):
    monkeypatch.setenv("WREN_WORKSPACE", str(tmp_path))
    controller = WrenController(stt_provider="mock")
    twin = principal("twin", ["*"], "token-a")
    other_twin = principal("twin", ["*"], "token-b")
    with local_session(twin, controller):
        mine = server.dispatch("ren_work_policy", {"get": False, "quota_per_min": 1})
        assert mine["principal_id"] == twin["principal_id"]
        assert mine["quota_per_min"] == 1
    with local_session(other_twin, controller):
        theirs = server.dispatch("ren_work_policy", {"get": True})
        assert theirs["principal_id"] == other_twin["principal_id"]
        assert theirs["quota_per_min"] != 1


def test_stdio_propagates_the_installation_binding_from_whoami(monkeypatch):
    """Work tools need the full principal triple, so whoami carries installation_id."""
    issued = {
        "principal_id": "c" * 64,
        "name": "studio",
        "scopes": ["read"],
        "installation_id": "d" * 32,
    }
    monkeypatch.setenv("WREN_STDIO_TOKEN", "issued-token")
    monkeypatch.delenv("WREN_AUTH_TOKEN", raising=False)

    def fake_request(method, path, payload=None, timeout=30):
        return issued if path == "/api/whoami" else {"ok": True}

    with patch("wren.mcp.server._request", side_effect=fake_request):
        agent = server.establish_stdio_identity(trusted_local=True)
    assert agent == issued


# ---------------- tool schemas ----------------

def test_every_tool_schema_is_closed_and_declares_its_arguments():
    for tool in TOOLS:
        schema = tool["inputSchema"]
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False, tool["name"]
        assert "properties" in schema, tool["name"]


@pytest.mark.parametrize(
    "name",
    [
        "ren_paste_commit",
        "ren_browser",
        "ren_files",
        "ren_work_begin",
        "ren_work_actions",
        "ren_work_status",
        "ren_work_cancel",
        "ren_work_poll",
        "ren_work_approvals",
        "ren_work_resolve",
        "ren_work_policy",
    ],
)
def test_durable_lane_tools_declare_continuation_fields(name):
    tool = next(candidate for candidate in TOOLS if candidate["name"] == name)
    properties = tool["inputSchema"]["properties"]
    assert {"work", "action_id", "session_id"} <= set(properties), name
    for field in ("work", "action_id", "session_id"):
        assert properties[field]["type"] in {"boolean", "string", "integer"}, field


def test_stdio_dispatch_reports_a_clear_error_without_a_controller(tmp_path, monkeypatch):
    """Stdio cannot run the durable lane: no controller means no ledger owner."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    with local_master(None):
        with pytest.raises(server.MCPError, match="live HTTP MCP transport"):
            server.dispatch("ren_work_begin", {})

