"""Hermetic tests for the LiveKit token relay (wren.voice.livekit_relay).

The relay brokers loopback bridge token mints to authenticated phone clients.
Zero credential material enters Wren — JWT session tokens pass through.
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from wren.voice.livekit_relay import (  # noqa: E402
    LivekitRelay,
    RelayConfig,
    rewrite_livekit_url,
)


class FakeTokenBridge:
    """Loopback HTTP server mimicking the bridge /api/voice/livekit-token endpoint."""

    def __init__(self, payload: dict, status: int = 200):
        self.payload = payload
        self.status = status
        self.requests: list[dict] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b"{}"
                try:
                    outer.requests.append(json.loads(body))
                except Exception:
                    outer.requests.append({})
                data = json.dumps(outer.payload).encode()
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self._srv = HTTPServer(("127.0.0.1", 0), H)
        self.port = self._srv.socket.getsockname()[1]
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def stop(self):
        try:
            self._srv.shutdown()
        except Exception:
            pass


GOOD_PAYLOAD = {
    "ok": True,
    "available": True,
    "url": "ws://127.0.0.1:7880",
    "room": "dgf-workstation",
    "identity": "chandler-abc123",
    "token": "hdr.pyld.sig",
}


def test_relay_passes_through_token_fields():
    bridge = FakeTokenBridge(GOOD_PAYLOAD)
    relay = LivekitRelay(RelayConfig(bridge_base=f"http://127.0.0.1:{bridge.port}"))
    try:
        out = relay.mint(room="dgf-workstation", client_host="100.64.1.5")
        assert out["available"] is True
        assert out["token"] == "hdr.pyld.sig"
        assert out["identity"] == "chandler-abc123"
        assert out["room"] == "dgf-workstation"
    finally:
        bridge.stop()


def test_relay_rewrites_loopback_url_for_phone_clients():
    bridge = FakeTokenBridge(GOOD_PAYLOAD)
    relay = LivekitRelay(RelayConfig(bridge_base=f"http://127.0.0.1:{bridge.port}"))
    try:
        out = relay.mint(room="dgf-workstation", client_host="100.90.174.74")
        assert out["url"] == "ws://100.90.174.74:7880", out
        assert "127.0.0.1" not in out["url"]
    finally:
        bridge.stop()


def test_rewrite_url_keeps_port_and_scheme():
    assert rewrite_livekit_url("ws://127.0.0.1:7880", "100.90.174.74") == "ws://100.90.174.74:7880"
    assert rewrite_livekit_url("wss://127.0.0.1:7880/", "100.90.174.74") == "wss://100.90.174.74:7880/"
    assert rewrite_livekit_url("", "100.90.174.74") == ""
    assert rewrite_livekit_url("ws://127.0.0.1:7880", "") == "ws://127.0.0.1:7880"


def test_relay_bridge_down_degrades_cleanly():
    relay = LivekitRelay(RelayConfig(bridge_base="http://127.0.0.1:9"))
    out = relay.mint(room="dgf-workstation", client_host="100.64.1.5")
    assert out["available"] is False
    assert out.get("reason")


def test_relay_refuses_non_loopback_bridge_base():
    with pytest.raises(ValueError):
        LivekitRelay(RelayConfig(bridge_base="http://192.168.1.50:8787"))


def test_relay_propagates_unavailable_reason():
    bridge = FakeTokenBridge({"ok": True, "available": False, "reason": "livekit_server_offline"})
    relay = LivekitRelay(RelayConfig(bridge_base=f"http://127.0.0.1:{bridge.port}"))
    try:
        out = relay.mint(room="dgf-workstation", client_host="100.64.1.5")
        assert out["available"] is False
        assert out["reason"] == "livekit_server_offline"
    finally:
        bridge.stop()


def test_relay_never_invents_token():
    """If the bridge omits the token, the relay must not fabricate one."""
    bad = dict(GOOD_PAYLOAD)
    bad.pop("token")
    bridge = FakeTokenBridge(bad)
    relay = LivekitRelay(RelayConfig(bridge_base=f"http://127.0.0.1:{bridge.port}"))
    try:
        out = relay.mint(room="dgf-workstation", client_host="100.64.1.5")
        assert not out.get("token")
    finally:
        bridge.stop()


def test_relay_module_has_no_secret_material():
    import inspect
    import wren.voice.livekit_relay as mod
    src = inspect.getsource(mod)
    for forbidden in ("LIVEKIT_API_SECRET", "LIVEKIT_API_KEY", "devkey"):
        assert forbidden not in src, f"key plumbing leaked into relay: {forbidden}"


def test_rewrite_upgrades_ws_to_wss_for_tailnet_host():
    assert rewrite_livekit_url("ws://127.0.0.1:7880", "host.tail6abee7.ts.net") == "wss://host.tail6abee7.ts.net:7880"


def test_rewrite_keeps_ws_for_plain_ip():
    assert rewrite_livekit_url("ws://127.0.0.1:7880", "192.168.1.10") == "ws://192.168.1.10:7880"
