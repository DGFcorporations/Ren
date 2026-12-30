"""Hermetic tests for the Tailnet HTTPS mirror wiring (owner 1A 2026-12-29)."""
from __future__ import annotations

import datetime
import os
import ssl

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from wren.cli import resolve_tls_material


def _mint_self_signed_pair(tmp_path, hostname: str = "mirror.tail6abee7.ts.net") -> tuple[str, str]:
    """Generate a throwaway self-signed cert + key pair in tmp_path.

    This is fully hermetic: no live Tailscale material, no ~/.secrets access.
    """
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, hostname),
    ])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(seconds=60))
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(hostname)]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / f"{hostname}.crt"
    key_path = tmp_path / f"{hostname}.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    # Sanity: prove they pair up (self-signed cert + matching key loads in ssl).
    loader = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    loader.load_cert_chain(str(cert_path), str(key_path))
    return str(cert_path), str(key_path)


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


def test_real_cert_material_detected(tmp_path):
    """Hermetic: mint a throwaway self-signed pair, point the resolver at it.

    Previously this read this workstation's live Tailscale keypair under
    ``~/Dev/.secrets/wren-tls`` (via the no-arg ``resolve_tls_material()``),
    so it failed on any clean CI runner / ``HOME=/tmp`` box. Now the pair is
    generated in ``tmp_path`` with ``cryptography`` and the resolver is pointed
    at that directory explicitly — no external material is required.
    """
    hostname = "mirror.tail6abee7.ts.net"
    cert_path, key_path = _mint_self_signed_pair(tmp_path, hostname)
    out = resolve_tls_material(str(tmp_path), hostname)
    assert out is not None, "generated self-signed pair must resolve from tmp_path"
    assert out[0] == cert_path and out[1] == key_path
    assert os.access(out[1], os.R_OK)
