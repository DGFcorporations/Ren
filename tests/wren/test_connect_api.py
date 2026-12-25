"""Tests for Wren Mobile-to-Workstation Connective Bridge & Mode APIs."""
from unittest.mock import MagicMock, patch

import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient

from wren.core.controller import WrenController
from wren.ui.orb_preview import create_app

LOOPBACK_ORIGIN = "http://127.0.0.1"


@pytest.fixture(autouse=True)
def isolated_identity_store(tmp_path, monkeypatch):
    monkeypatch.delenv("WREN_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))


def local_client(app):
    """Loopback client holding the local-operator cookie the Orb page installs."""
    client = TestClient(app, base_url=LOOPBACK_ORIGIN, headers={"origin": LOOPBACK_ORIGIN})
    client.get("/")
    return client


def local_ws_headers(client):
    return {
        "origin": LOOPBACK_ORIGIN,
        "host": "127.0.0.1",
        "cookie": f"wren_local={client.cookies['wren_local']}",
    }


@pytest.fixture
def test_controller():
    controller = WrenController(stt_provider="mock", model="auto")
    return controller


def test_loopback_websocket_requires_local_cookie_and_origin(test_controller):
    app = create_app(test_controller)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        with pytest.raises(WebSocketDisconnect) as missing:
            with client.websocket_connect(
                "/ws/connect", headers={"origin": "http://127.0.0.1", "host": "127.0.0.1"}
            ):
                pass
        assert missing.value.code == 1008

        capability = client.get("/").cookies["wren_local"]
        with pytest.raises(WebSocketDisconnect) as no_origin:
            with client.websocket_connect("/ws/connect", headers={"host": "127.0.0.1"}):
                pass
        assert no_origin.value.code == 1008

        with client.websocket_connect(
            "/ws/connect",
            headers={
                "origin": "http://127.0.0.1",
                "host": "127.0.0.1",
                "cookie": f"wren_local={capability}",
            },
        ) as ws:
            assert ws.receive_json()["type"] == "handshake"


def test_get_connect_api(test_controller):
    app = create_app(test_controller)
    client = local_client(app)

    res = client.get("/api/connect")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "ready"
    assert "lan_ip" in data
    assert "tailscale_ip" in data
    assert data["port"] == 8765
    assert data["mode"] == "elevate"
    assert "/ws/connect" in data["endpoints"]["ws_connect"]


def test_post_mode_api(test_controller):
    app = create_app(test_controller)
    client = local_client(app)

    # Switch to agent mode
    res = client.post("/api/mode", json={"mode": "agent"})
    assert res.status_code == 200
    assert res.json()["mode"] == "agent"
    assert test_controller.mode == "agent"

    # Switch to brainstorm mode
    res = client.post("/api/mode", json={"mode": "brainstorm"})
    assert res.status_code == 200
    assert res.json()["mode"] == "brainstorm"
    assert test_controller.mode == "brainstorm"

    # Invalid mode returns 400
    res_bad = client.post("/api/mode", json={"mode": "invalid_mode"})
    assert res_bad.status_code == 400


def test_websocket_connect_lifecycle(test_controller):
    app = create_app(test_controller)
    client = local_client(app)

    with client.websocket_connect("/ws/connect", headers=local_ws_headers(client)) as websocket:
        # Handshake
        handshake = websocket.receive_json()
        assert handshake["type"] == "handshake"
        assert handshake["mode"] == "elevate"

        # Ping-pong
        websocket.send_json({"action": "ping"})
        pong = websocket.receive_json()
        assert pong["type"] == "pong"

        # Mode switch via WS
        websocket.send_json({"action": "set_mode", "mode": "agent"})
        mode_msg = websocket.receive_json()
        assert mode_msg["type"] == "mode_updated"
        assert mode_msg["mode"] == "agent"
        assert test_controller.mode == "agent"

        # Elevate text directly via WS
        with patch.object(test_controller.elevator, "elevate") as mock_elev:
            mock_elev.return_value = MagicMock(
                raw_text="build the app",
                elevated_text="# Directive: Build App",
                diff="[+directive]",
            )
            websocket.send_json({"action": "elevate_text", "text": "build the app"})
            elev_msg = websocket.receive_json()
            assert elev_msg["type"] == "elevated"
            assert elev_msg["elevated_text"] == "# Directive: Build App"


def test_nonloopback_auth_protection(test_controller):
    """Verify non-loopback requests without valid token are rejected with 401."""
    app = create_app(test_controller, auth_token="test-secret-token")
    client = TestClient(app)

    # 1. Loopback page session (local operator cookie) succeeds
    res_loopback = local_client(app).get("/api/connect")
    assert res_loopback.status_code == 200

    # 2. Non-loopback host without token returns 401
    res_unauth = client.get("/api/screen/capture", headers={"host": "203.0.113.10"})
    assert res_unauth.status_code == 401
    assert "Unauthorized" in res_unauth.json()["detail"]
    assert res_unauth.headers.get("www-authenticate") == "Bearer"

    # 3. Non-loopback read_file without token returns 401
    res_read_unauth = client.post(
        "/api/files/read",
        json={"file_path": "/tmp/ren-outside-workspace.md"},
        headers={"host": "203.0.113.10"},
    )
    assert res_read_unauth.status_code == 401

    # 4. Non-loopback with valid Bearer token succeeds
    res_bearer = client.get(
        "/api/screen/capture",
        headers={"host": "203.0.113.10", "authorization": "Bearer test-secret-token"},
    )
    assert res_bearer.status_code == 200

    # 5. Non-loopback with valid X-Wren-Token succeeds
    res_custom = client.get(
        "/api/screen/capture",
        headers={"host": "203.0.113.10", "x-wren-token": "test-secret-token"},
    )
    assert res_custom.status_code == 200

    # 6. Non-loopback with valid query param token succeeds
    res_query = client.get(
        "/api/screen/capture?token=test-secret-token",
        headers={"host": "203.0.113.10"},
    )
    assert res_query.status_code == 200

    # 7. Non-loopback with invalid token returns 401
    res_bad_token = client.get(
        "/api/screen/capture",
        headers={"host": "203.0.113.10", "authorization": "Bearer wrong-token"},
    )
    assert res_bad_token.status_code == 401


def test_nonloopback_websocket_auth(test_controller):
    """Verify non-loopback WebSockets require token."""
    app = create_app(test_controller, auth_token="test-secret-token")
    client = TestClient(app)

    # 1. Loopback page session connects cleanly
    loopback = local_client(app)
    with loopback.websocket_connect("/ws/connect", headers=local_ws_headers(loopback)) as ws:
        msg = ws.receive_json()
        assert msg["type"] == "handshake"

    # 2. Non-loopback WebSocket without token closes with 1008
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/connect", headers={"host": "203.0.113.10"}):
            pass
    assert exc_info.value.code == 1008

    # 3. Non-loopback WebSocket with query token succeeds
    with client.websocket_connect(
        "/ws/connect?token=test-secret-token",
        headers={"host": "203.0.113.10"},
    ) as ws:
        msg = ws.receive_json()
        assert msg["type"] == "handshake"


@pytest.mark.parametrize(
    "origin",
    [
        "http://evil.example",
        "https://testserver",
        "http://testserver:8000",
        "null",
    ],
)
def test_websocket_rejects_untrusted_origin(test_controller, origin):
    app = create_app(test_controller, auth_token="test-secret-token")
    client = TestClient(app)

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/connect", headers={"origin": origin}):
            pass
    assert exc_info.value.code == 1008


def test_whoami_reports_resolved_principal(test_controller):
    app = create_app(test_controller, auth_token="master-token")
    bearer = TestClient(app)
    res = bearer.get("/api/whoami", headers={"authorization": "Bearer master-token"})
    assert res.status_code == 200
    body = res.json()
    assert body["name"] == "master"
    assert body["scopes"] == ["*"]
    assert body["local_operator"] is False
    assert len(body["principal_id"]) == 64

    page = local_client(app)
    local = page.get("/api/whoami").json()
    assert local["local_operator"] is True
    assert local["principal_id"] != body["principal_id"]

    anonymous = TestClient(app, base_url="http://127.0.0.1")
    assert anonymous.get("/api/whoami").status_code == 401


def test_native_token_websocket_may_omit_origin_but_not_spoof_it(test_controller):
    app = create_app(test_controller, auth_token="test-secret-token")
    client = TestClient(app)

    with client.websocket_connect(
        "/ws/connect?token=test-secret-token", headers={"host": "203.0.113.10"}
    ) as ws:
        assert ws.receive_json()["type"] == "handshake"

    with pytest.raises(WebSocketDisconnect) as foreign:
        with client.websocket_connect(
            "/ws/connect?token=test-secret-token",
            headers={"host": "203.0.113.10", "origin": "https://evil.example"},
        ):
            pass
    assert foreign.value.code == 1008


def test_websocket_accepts_same_origin(test_controller):
    app = create_app(test_controller, auth_token="test-secret-token")
    client = TestClient(app)

    with client.websocket_connect(
        "/ws/connect",
        headers={
            "origin": "http://testserver",
            "authorization": "Bearer test-secret-token",
        },
    ) as ws:
        assert ws.receive_json()["type"] == "handshake"
