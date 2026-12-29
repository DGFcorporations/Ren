"""Hermetic tests for the Tailnet HTTPS mirror wiring (owner 1A 2026-12-29)."""
from __future__ import annotations

import os

from wren.cli import resolve_tls_material


def test_resolve_material_present(tmp_path):
    host = "x.tail6abee7.ts.net"
    (tmp_path / f"{host}.crt").write_text("cert")
    key = tmp_path / f"{host}.key"
    key.write_text("key")
    out = resolve_tls_material(str(tmp_path), host)
    assert out is not None
    assert out[0].endswith(".crt") and out[1].endswith(".key")


def test_resolve_material_missing_key(tmp_path):
    host = "x.tail6abee7.ts.net"
    (tmp_path / f"{host}.crt").write_text("cert")
    assert resolve_tls_material(str(tmp_path), host) is None


def test_resolve_material_missing_dir(tmp_path):
    assert resolve_tls_material(str(tmp_path / "nope"), "x") is None


def test_mirror_disabled_by_zero_port(monkeypatch):
    from wren.cli import start_tls_mirror
    monkeypatch.setenv("WREN_TLS_PORT", "0")
    assert start_tls_mirror(object()) == 0


def test_real_cert_material_detected():
    """Live-material check: the minted tailscale pair exists on this box."""
    out = resolve_tls_material()
    assert out is not None, "tailscale cert pair must exist after 1A install"
    assert os.access(out[1], os.R_OK)
