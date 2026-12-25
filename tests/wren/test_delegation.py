"""Delegation layer: persistent memory store, agent registry, handoff queue,
per-agent scoped tokens, voice remember/delegate intents, converse injection."""

import json
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from wren.core.auth import ADMIN_TOOLS, resolve_agent, tool_allowed
from wren.core.controller import WrenController
from wren.core.identity import derive_installation_id, derive_principal_id, load_or_create_installation_key
from wren.mcp.server import TOOLS
from wren.memory.store import MemoryStore
from wren.ui.orb_preview import create_app

MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}
MASTER = "delegation-master-token"


def master_headers() -> dict:
    return {**MCP_HEADERS, "authorization": f"Bearer {MASTER}"}

READ_TOOL_CASES = {
    "ren_status": {},
    "ren_screen_read": {},
    "ren_paste_preview": {},
    "ren_memory_recall": {},
    "ren_handoff_list": {},
    "ren_secret_list": {},
    "ren_skill_list": {},
    "ren_skill_read": {"slug": "example", "kind": "active"},
    "ren_live_context": {},
    "ren_work_actions": {},
    "ren_work_status": {},
    "ren_work_poll": {},
    "ren_work_approvals": {},
    "ren_work_route": {},
    "ren_visual_query": {},
    "ren_converse": {},
    "ren_live_converse": {},
    "ren_files": {"op": "read"},
    "ren_live_history": {"op": "get"},
    "ren_work_policy": {"get": True},
}
WRITE_TOOLS = {
    "ren_dictate",
    "ren_paste_commit",
    "ren_browser",
    "ren_set_mode",
    "ren_agent_hello",
    "ren_memory_remember",
    "ren_memory_forget",
    "ren_handoff_create",
    "ren_handoff_claim",
    "ren_handoff_complete",
    "ren_speak",
    "ren_work_begin",
    "ren_work_cancel",
    "ren_work_resolve",
    "ren_approval_revise",
    "ren_skill_promote",
    "ren_secret_request",
}


@pytest.fixture(autouse=True)
def isolated_identity_store(tmp_path, monkeypatch):
    monkeypatch.delenv("WREN_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("WREN_MEMORY_DB", str(tmp_path / "mem.db"))
    return MemoryStore()


@pytest.fixture
def controller(tmp_path, monkeypatch):
    monkeypatch.setenv("WREN_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("WREN_MEMORY_DB", str(tmp_path / "mem.db"))
    return WrenController(stt_provider="mock")


def _initialize(client: TestClient, headers: dict | None = None) -> str:
    res = client.post(
        "/mcp",
        headers=headers or MCP_HEADERS,
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                         "clientInfo": {"name": "t", "version": "1"}}},
    )
    assert res.status_code == 200, res.text
    return res.headers["mcp-session-id"]


def _tools_call(client, session_id, msg_id, name, arguments, headers=None):
    res = client.post(
        "/mcp",
        headers={**(headers or MCP_HEADERS), "mcp-session-id": session_id},
        json={"jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
              "params": {"name": name, "arguments": arguments}},
    )
    assert res.status_code == 200, res.text
    return res.json()["result"]


# ---------------- MemoryStore ----------------

def test_facts_remember_recall_forget(store):
    store.remember("dana email", "dana@example.com", tags="contact")
    store.remember("deploy branch", "pilot/voice-memory-browser")
    hits = store.recall("dana")
    assert hits and hits[0]["value"] == "dana@example.com"
    assert store.recall("nonexistent gibberish") == []
    assert store.forget("dana email") is True
    assert store.recall("dana") == []
    assert store.forget("dana email") is False


def test_facts_upsert_updates(store):
    store.remember("k", "v1")
    store.remember("k", "v2")
    hits = store.recall("k")
    assert len(hits) == 1 and hits[0]["value"] == "v2"


def test_glossary_facts_feed_corrections(store):
    store.remember("spell:deering", "Dearing", tags="correction")
    assert store.glossary() == {"deering": "Dearing"}


# ---------------- agents registry + handoffs ----------------

def test_agent_registry_and_freshness(store):
    store.upsert_agent("bart", ["browser", "files"])
    online = store.agents(fresh_s=600)
    assert online[0]["name"] == "bart"
    assert online[0]["capabilities"] == ["browser", "files"]
    assert store.agents(fresh_s=0) == []


def test_handoff_lifecycle_capability_match(store):
    store.create_handoff("check the tunnel", requires=["shell"])
    # Agent without 'shell' can't claim it.
    assert store.claim_handoff("q", ["files"]) is None
    # Agent with 'shell' can.
    claimed = store.claim_handoff("bart", ["shell", "files"])
    assert claimed["task"] == "check the tunnel"
    assert store.complete_handoff(claimed["id"], "tunnel healthy")["status"] == "done"
    hist = store.list_handoffs()
    assert hist[0]["status"] == "done" and hist[0]["result"] == "tunnel healthy"


def test_handoff_no_requires_claimable_by_anyone(store):
    store.create_handoff("summarize the log")
    assert store.claim_handoff("q", [])["task"] == "summarize the log"
    with pytest.raises(ValueError):
        store.complete_handoff(999, "x")  # not claimed


# ---------------- controller intents ----------------

def test_voice_remember_and_spelling_glossary(controller):
    reply = controller.remember("dana's email is dana@example.com")
    assert "Remembered" in reply
    assert controller.memory.recall("dana email")[0]["value"] == "dana@example.com"

    reply = controller.remember("deering is spelled D-E-E-R-I-N-G")
    assert "Deering" in reply
    assert controller.memory.glossary()["deering"] == "Deering"


def test_voice_delegate_queues_handoff(controller):
    reply = controller.delegate("bart", "check the tunnel")
    assert "not connected" in reply  # honest: bart hasn't said hello
    assert controller.memory.list_handoffs("open")[0]["task"] == "check the tunnel"

    controller.memory.upsert_agent("bart", ["shell"])
    reply = controller.delegate("bart", "check it again")
    assert "picks it up" in reply


def test_converse_intents_short_circuit_llm(controller, monkeypatch):
    spy = MagicMock()
    monkeypatch.setattr(controller.elevator, "converse", spy)
    reply = controller.converse("remember that the deploy key is in the vault", source="voice")
    assert "Remembered" in reply
    spy.assert_not_called()
    reply = controller.converse("ask bart to run the checks", source="voice")
    assert "Queued for bart" in reply
    spy.assert_not_called()
    assert controller.memory.list_handoffs("open")


def test_converse_injects_memory_and_agents(controller, monkeypatch):
    controller.memory.remember("project codename", "Plasma Orb")
    controller.memory.upsert_agent("bart", ["browser"])
    captured = {}

    def fake_converse(text, screen_note="", history=None):
        captured["note"] = screen_note
        r = MagicMock()
        r.elevated_text = "ok"
        return r

    monkeypatch.setattr(controller.elevator, "converse", fake_converse)
    controller.converse("what is the project codename?", source="voice")
    assert "MEMORY" in captured["note"]
    assert "Plasma Orb" in captured["note"]
    assert "bart" in captured["note"]


def test_brainstorm_path_has_no_memory_injection(controller, monkeypatch):
    """Elevate (brainstorm/dictate) never sees MEMORY context — unanchored."""
    controller.memory.remember("project codename", "Plasma Orb")
    spy = MagicMock(return_value=MagicMock(elevated_text="out", diff="", intent_preserved=True, model="m"))
    monkeypatch.setattr(controller.elevator, "elevate", spy)
    controller.stt = type("S", (), {"transcribe": lambda self, b: "brainstorm the codename"})()
    controller.audio = MagicMock()
    controller.audio.stop.return_value = b"RIFF" + b"\x00" * 100
    controller.stop_listening(intent="dictate")
    args, kwargs = spy.call_args
    sent = args[0] if args else kwargs.get("prompt_text", "")
    assert "MEMORY" not in sent and "Plasma Orb" not in sent


# ---------------- MCP tools end-to-end ----------------

def test_mcp_memory_handoff_speak_tools(controller):
    headers = master_headers()
    with TestClient(create_app(controller, auth_token=MASTER)) as client:
        sid = _initialize(client, headers)
        r = _tools_call(client, sid, 2, "ren_agent_hello",
                        {"name": "bart", "capabilities": ["shell"]}, headers=headers)
        assert r["isError"] is False
        assert "bart" in controller.memory.agents(fresh_s=600)[0]["name"]

        r = _tools_call(client, sid, 3, "ren_memory_remember",
                        {"key": "tunnel", "value": "ren.corporations.group"}, headers=headers)
        assert r["isError"] is False
        r = _tools_call(client, sid, 4, "ren_memory_recall", {"query": "tunnel"}, headers=headers)
        assert "ren.corporations.group" in r["content"][0]["text"]

        r = _tools_call(client, sid, 5, "ren_handoff_create",
                        {"task": "ssd check", "requires": ["shell"]}, headers=headers)
        hid = json.loads(r["content"][0]["text"])["id"]
        r = _tools_call(client, sid, 6, "ren_handoff_claim",
                        {"agent": "bart", "capabilities": ["shell"]}, headers=headers)
        assert json.loads(r["content"][0]["text"])["id"] == hid
        r = _tools_call(client, sid, 7, "ren_handoff_complete",
                        {"id": hid, "result": "all clear"}, headers=headers)
        assert json.loads(r["content"][0]["text"])["status"] == "done"


def test_mcp_speak_calls_tts(controller, monkeypatch):
    spoken = []
    monkeypatch.setattr(controller, "speak_async", lambda t, provider=None: spoken.append(t))
    headers = master_headers()
    with TestClient(create_app(controller, auth_token=MASTER)) as client:
        sid = _initialize(client, headers)
        r = _tools_call(client, sid, 2, "ren_speak", {"text": "bart here — done"}, headers=headers)
        assert r["isError"] is False
        assert spoken == ["bart here — done"]


# ---------------- per-agent scoped tokens ----------------

def test_resolve_agent_and_scopes(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    key = load_or_create_installation_key(tmp_path / "wren", principals_exist=False)
    installation_id = derive_installation_id(key)
    tok_file = tmp_path / "wren" / "agent-tokens.json"
    tok_file.write_text(json.dumps({
        "schema_version": 1,
        "installation_id": installation_id,
        "tokens": {
            "btok": {
                "name": "bart",
                "scopes": ["*"],
                "principal_id": derive_principal_id(key, "btok"),
            },
            "qtok": {
                "name": "q",
                "scopes": ["read"],
                "principal_id": derive_principal_id(key, "qtok"),
            },
        },
    }))
    assert resolve_agent("btok", "master") == {
        "principal_id": derive_principal_id(key, "btok"),
        "name": "bart",
        "scopes": ["*"],
        "installation_id": installation_id,
    }
    assert resolve_agent("qtok", "master")["principal_id"] == derive_principal_id(key, "qtok")
    assert resolve_agent("master", "master")["scopes"] == ["*"]
    assert resolve_agent("nope", "master") is None

    read_q = {"name": "q", "scopes": ["read"]}
    assert tool_allowed(read_q, "ren_status")
    assert tool_allowed(read_q, "ren_memory_recall")
    assert tool_allowed(read_q, "ren_files", {"op": "read"})
    assert not tool_allowed(read_q, "ren_files", {"op": "write"})
    assert not tool_allowed(read_q, "ren_dictate")
    assert not tool_allowed(read_q, "ren_speak")
    assert tool_allowed({"name": "b", "scopes": ["*"]}, "ren_speak")


def test_every_registered_mcp_tool_is_classified():
    assert {tool["name"] for tool in TOOLS} == set(READ_TOOL_CASES) | WRITE_TOOLS | ADMIN_TOOLS


@pytest.mark.parametrize("tool,args", READ_TOOL_CASES.items())
def test_read_scope_allows_explicit_read_tools(tool, args):
    assert tool_allowed({"name": "q", "scopes": ["read"]}, tool, args)


@pytest.mark.parametrize("tool", sorted(WRITE_TOOLS))
def test_read_scope_denies_write_tools(tool):
    assert not tool_allowed({"name": "q", "scopes": ["read"]}, tool, {})


@pytest.mark.parametrize(
    "tool,args",
    [
        ("ren_files", {"op": "write"}),
        ("ren_files", {}),
        ("ren_live_history", {"op": "clear"}),
        ("ren_live_history", {"op": "unknown"}),
        ("ren_work_policy", {"get": False}),
        ("ren_work_policy", {}),
        ("ren_trace_list", {}),
    ],
)
def test_read_scope_denies_mutating_or_unknown_operations(tool, args):
    assert not tool_allowed({"name": "q", "scopes": ["read"]}, tool, args)


def test_read_scope_denies_unknown_tools_and_write_scope_is_not_admin():
    read_agent = {"name": "q", "scopes": ["read"]}
    assert not tool_allowed(read_agent, "ren_future_tool", {})
    writer = {"name": "writer", "scopes": ["write"]}
    assert not tool_allowed(writer, "ren_future_tool", {})
    assert not tool_allowed(writer, "ren_work_resolve", {})
    assert not tool_allowed(writer, "ren_work_policy", {"get": False})


def test_scoped_agent_token_end_to_end(tmp_path, monkeypatch, controller):
    """A 'read' agent token: read tools pass, mutating tools and REST 403."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    key = load_or_create_installation_key(tmp_path / "wren", principals_exist=False)
    tok_file = tmp_path / "wren" / "agent-tokens.json"
    tok_file.write_text(json.dumps({
        "schema_version": 1,
        "installation_id": derive_installation_id(key),
        "tokens": {
            "qtok": {
                "name": "q",
                "scopes": ["read"],
                "principal_id": derive_principal_id(key, "qtok"),
            },
        },
    }))
    # cf-connecting-ip forces the non-loopback auth path in the middleware.
    q_headers = {**MCP_HEADERS, "cf-connecting-ip": "203.0.113.9",
                 "authorization": "Bearer qtok"}
    with TestClient(create_app(controller)) as client:
        sid = _initialize(client, headers=q_headers)
        r = _tools_call(client, sid, 2, "ren_status", {}, headers=q_headers)
        assert r["isError"] is False
        r = _tools_call(client, sid, 3, "ren_memory_remember",
                        {"key": "k", "value": "v"}, headers=q_headers)
        assert r["isError"] is True
        assert "scope denied" in r["content"][0]["text"]
        # REST mutations blocked for read-scoped agents.
        res = client.post("/api/dictate", json={"text": "x"},
                          headers={"cf-connecting-ip": "203.0.113.9",
                                   "authorization": "Bearer qtok"})
        assert res.status_code == 403
        # Reads still fine.
        res = client.get("/api/memory/recall?query=x",
                         headers={"cf-connecting-ip": "203.0.113.9",
                                  "authorization": "Bearer qtok"})
        assert res.status_code == 200


def test_status_exposes_delegation_counts(controller):
    controller.memory.remember("k", "v")
    controller.memory.create_handoff("t")
    controller.memory.upsert_agent("bart", [])
    status = controller.status_dict(True)
    assert status["memory_facts"] == 1
    assert status["handoffs_open"] == 1
    assert status["agents_online"] == 1
