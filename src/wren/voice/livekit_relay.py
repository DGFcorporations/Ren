"""LiveKit token relay — brokers loopback bridge token mints to phone clients.

The workstation bridge (loopback :8787) mints LiveKit session JWTs with keys
it alone holds. Wren never sees, stores, or logs any credential — the minted
JWT passes through untouched. The only transformation is rewriting the
loopback LiveKit URL to the workstation's Tailnet address so phone browsers
can reach the server (Tailnet-only listener, WireGuard-encrypted transport).
"""
from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit


@dataclass(frozen=True)
class RelayConfig:
    bridge_base: str = "http://127.0.0.1:8787"
    timeout: float = 6.0

    def __post_init__(self) -> None:
        host = urlsplit(self.bridge_base).hostname or ""
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("bridge_base must be loopback — the bridge never leaves the box")


def rewrite_livekit_url(url: str, reachable_host: str) -> str:
    """Swap the loopback host in a LiveKit ws URL for a client-reachable one.

    Port, scheme, and path are preserved exactly. Empty inputs pass through.
    """
    if not url or not reachable_host:
        return url
    try:
        parts = urlsplit(url)
    except Exception:
        return url
    host = parts.hostname or ""
    if host not in ("127.0.0.1", "localhost", "::1"):
        return url
    port = parts.port
    netloc = reachable_host if port is None else f"{reachable_host}:{port}"
    scheme = parts.scheme
    # tailscale serve terminates TLS on the tailnet FQDN (wss -> loopback livekit);
    # HTTPS phone pages block plain ws:// as mixed content, so upgrade the scheme.
    if reachable_host.endswith(".ts.net") and scheme == "ws":
        scheme = "wss"
    return urlunsplit((scheme, netloc, parts.path, parts.query, parts.fragment))


class LivekitRelay:
    """Mints LiveKit session tokens through the loopback bridge."""

    def __init__(self, config: RelayConfig | None = None) -> None:
        self.config = config or RelayConfig()

    def mint(self, *, room: str, client_host: str, identity: str = "") -> dict:
        """Broker one token mint. Never raises — degradation is a reason string."""
        base = self.config.bridge_base.rstrip("/")
        body = json.dumps({"room": room, **({"identity": identity} if identity else {})}).encode()
        req = urllib.request.Request(
            f"{base}/api/voice/livekit-token",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout) as resp:
                payload = json.loads(resp.read().decode() or "{}")
        except Exception as exc:
            return {"ok": False, "available": False, "reason": f"bridge_unreachable:{type(exc).__name__}"}
        out = {
            "ok": bool(payload.get("ok")),
            "available": bool(payload.get("available")),
        }
        for key in ("reason", "room", "identity", "token", "transport"):
            if payload.get(key):
                out[key] = payload[key]
        url = str(payload.get("url") or "")
        if url:
            out["url"] = rewrite_livekit_url(url, client_host)
        return out
