"""Tests for S3 clean-room sealed secrets and origin-bound browser injection."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from wren.browser.session import BrowserController, BrowserError
from wren.core.auth import tool_allowed
from wren.core.controller import WrenController
from wren.core.identity import (
    derive_installation_id,
    derive_principal_id,
    load_or_create_installation_key,
)
from wren.mcp import server as mcp_server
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


def _local_client(app) -> TestClient:
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    client.get("/")
    return client


def test_secret_store_permissions_atomic_and_fail_closed(tmp_path):
    from wren.core.secrets import SealedSecretStore, SecretStoreError

    store_path = tmp_path / "wren" / "secrets.json"
    store = SealedSecretStore(store_path)

    meta = store.set_secret(
        "portal_pass",
        "ULTRA_SECRET_VAL_42",
        "https://Portal.Example.com:443/login",
        note="billing portal",
    )
    assert meta["name"] == "portal_pass"
    assert meta["origin"] == "https://portal.example.com"
    assert "value" not in meta
    assert "ULTRA_SECRET_VAL_42" not in json.dumps(meta)
    assert stat.S_IMODE(store_path.stat().st_mode) == 0o600

    listed = store.list_secrets()
    assert len(listed) == 1
    assert listed[0]["name"] == "portal_pass"
    assert "value" not in listed[0]
    assert "ULTRA_SECRET_VAL_42" not in json.dumps(listed)

    # Wrong permissions fail closed
    os.chmod(store_path, 0o644)
    with pytest.raises(SecretStoreError):
        store.list_secrets()
    with pytest.raises(SecretStoreError):
        store.resolve_for_origin("portal_pass", "https://portal.example.com/app")
    os.chmod(store_path, 0o600)

    # Symlink store fails closed on both read and write
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    link_path = tmp_path / "wren" / "link-secrets.json"
    os.symlink(outside, link_path)
    link_store = SealedSecretStore(link_path)
    with pytest.raises(SecretStoreError):
        link_store.list_secrets()
    with pytest.raises(SecretStoreError):
        link_store.set_secret("k", "v", "https://example.com")

    # Invalid names and origins rejected
    for bad_name in ("", "../etc", "bad name", "-lead"):
        with pytest.raises(SecretStoreError):
            store.set_secret(bad_name, "v", "https://example.com")
    for bad_origin in ("file:///etc/passwd", "https://user:pw@example.com", "not-a-url"):
        with pytest.raises(SecretStoreError):
            store.set_secret("good", "v", bad_origin)


def test_browser_type_resolves_secret_only_on_bound_origin_and_never_echoes(tmp_path, monkeypatch):
    from wren.core.secrets import SealedSecretStore

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    SealedSecretStore().set_secret(
        "portal_pass", "TOP_SECRET_BROWSER_999", "https://app.example.com"
    )

    class FakeKeyboard:
        def __init__(self):
            self.typed: list[str] = []

        def type(self, text: str) -> None:
            self.typed.append(text)

    class FakePage:
        def __init__(self, url: str):
            self.url = url
            self.fills: list[tuple[str, str]] = []
            self.keyboard = FakeKeyboard()

        def title(self) -> str:
            return "Sign In"

        def fill(self, selector: str, text: str, timeout: int = 8000) -> None:
            self.fills.append((selector, text))

    bc = BrowserController()

    # 1. Bound origin succeeds; preview and result never echo secret value
    good_page = FakePage("https://app.example.com/signin")
    with patch.object(bc, "_ensure", return_value=good_page):
        prop = bc.propose("type", {"selector": "#pw", "text": "{{secret:portal_pass}}"})
        assert "TOP_SECRET_BROWSER_999" not in json.dumps(prop)
        assert prop["text_preview"] == "{{secret:portal_pass}}"
        res = bc.commit(prop["approval_id"])
    assert good_page.fills == [("#pw", "TOP_SECRET_BROWSER_999")]
    assert "TOP_SECRET_BROWSER_999" not in json.dumps(res)

    # 2. Wrong origin fails closed; page.fill never called
    evil_page = FakePage("https://evil.example.com/signin")
    with patch.object(bc, "_ensure", return_value=evil_page):
        prop2 = bc.propose("type", {"selector": "#pw", "text": "{{secret:portal_pass}}"})
        with pytest.raises(BrowserError) as exc_info:
            bc.commit(prop2["approval_id"])
    assert "TOP_SECRET_BROWSER_999" not in str(exc_info.value)
    assert evil_page.fills == []

    # 3. Missing secret fails closed; page.fill never called
    with patch.object(bc, "_ensure", return_value=good_page):
        prop3 = bc.propose("type", {"selector": "#pw", "text": "{{secret:does_not_exist}}"})
        with pytest.raises(BrowserError):
            bc.commit(prop3["approval_id"])
    assert len(good_page.fills) == 1


def test_orb_secret_entry_is_local_cookie_lane_only_and_never_leaks(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("WREN_MEMORY_DB", str(tmp_path / "memory.db"))
    ctrl = WrenController()
    app = create_app(controller=ctrl, auth_token="master-s3")
    bearer = TestClient(app, base_url="http://127.0.0.1:8765")
    hdr = {"Authorization": "Bearer master-s3"}

    # Bearer token (even master) CANNOT write or delete secrets
    assert (
        bearer.post(
            "/api/secrets",
            json={"name": "portal_pass", "value": "ULTRA_SECRET_HTTP_888", "origin": "https://a.example"},
            headers=hdr,
        ).status_code
        == 403
    )
    assert bearer.delete("/api/secrets/portal_pass", headers=hdr).status_code == 403

    # Trusted-local Orb cookie session CAN store, list, and delete
    local = _local_client(app)
    r_set = local.post(
        "/api/secrets",
        json={"name": "portal_pass", "value": "ULTRA_SECRET_HTTP_888", "origin": "https://a.example"},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_set.status_code == 200
    assert "ULTRA_SECRET_HTTP_888" not in r_set.text

    r_list = local.get("/api/secrets")
    assert r_list.status_code == 200
    assert "ULTRA_SECRET_HTTP_888" not in r_list.text
    assert r_list.json()["secrets"][0]["name"] == "portal_pass"

    r_del = local.delete(
        "/api/secrets/portal_pass",
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_del.status_code == 200

    # Zero leakage in traces or daily audit Markdown
    traces = tmp_path / "wren" / "traces.jsonl"
    if traces.exists():
        assert "ULTRA_SECRET_HTTP_888" not in traces.read_text(encoding="utf-8")
    for md in (tmp_path / "wren" / "audit").glob("*.md"):
        assert "ULTRA_SECRET_HTTP_888" not in md.read_text(encoding="utf-8")


def test_mcp_secret_list_and_request_scopes_and_approval_card(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("WREN_MEMORY_DB", str(tmp_path / "memory.db"))
    assert tool_allowed({"scopes": ["read"]}, "ren_secret_list", {}) is True
    assert tool_allowed({"scopes": ["read"]}, "ren_secret_request", {}) is False
    assert tool_allowed({"scopes": ["write"]}, "ren_secret_request", {}) is True
    assert tool_allowed({"scopes": ["*"]}, "ren_secret_request", {}) is True

    ctrl = WrenController()
    key = load_or_create_installation_key(tmp_path / "wren", principals_exist=False)
    agent = {
        "principal_id": derive_principal_id(key, "tok-writer-s3"),
        "installation_id": derive_installation_id(key),
        "name": "writer",
        "scopes": ["read", "write"],
    }
    tok = mcp_server.current_agent.set(agent)
    try:
        req = mcp_server._dispatch_local(
            ctrl,
            "ren_secret_request",
            {"name": "crm_key", "origin": "https://crm.example.com", "reason": "login"},
        )
        assert req["type"] == "secret_request_pending"
        assert req["name"] == "crm_key"
        assert req["origin"] == "https://crm.example.com"
        assert req["requires_local_orb_entry"] is True
        pending = ctrl.agentwork.bridge.list_pending(agent)
        assert any(p["action_id"] == req["action_id"] for p in pending)

        listed = mcp_server._dispatch_local(ctrl, "ren_secret_list", {})
        assert listed == {"secrets": []}
    finally:
        mcp_server.current_agent.reset(tok)
