"""Tests for S4 clean-room E2EE device pairing (workstation side)."""

from __future__ import annotations

import base64
import json
import os
import secrets
import stat
import time

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from wren.core.controller import WrenController
from wren.core.pairing import (
    PairingError,
    PairingManager,
    code_proof,
    derive_envelope_key,
    load_public_key_spki_b64,
    open_envelope,
    pairing_transcript,
    public_key_spki_b64,
    seal_envelope,
    verify_workstation_confirmation,
)
from wren.ui.orb_preview import create_app

ORIGIN = "http://127.0.0.1:8765"


def _device_keys():
    private = ec.generate_private_key(ec.SECP256R1())
    return private, public_key_spki_b64(private.public_key())


def _sign(private, code: str, device_id: str, device_public_key: str) -> str:
    sig = private.sign(
        pairing_transcript(code, device_id, device_public_key),
        ec.ECDSA(hashes.SHA256()),
    )
    return base64.b64encode(sig).decode("ascii")


def _client_key(private, workstation_public_key: str, device_id: str, generation: int) -> bytes:
    workstation_pub = load_public_key_spki_b64(workstation_public_key)
    return derive_envelope_key(private, workstation_pub, device_id, generation)


def _local_client(app) -> TestClient:
    client = TestClient(app, base_url=ORIGIN)
    client.get("/")
    return client


def _pair_device(
    manager: PairingManager, *, device_id: str = "phone-1", device_name: str = "Pixel"
):
    private, public_b64 = _device_keys()
    challenge = manager.create_challenge()
    nonce = secrets.token_hex(16)
    proof = code_proof(challenge["code"], device_id, public_b64, nonce)
    signature = _sign(private, challenge["code"], device_id, public_b64)
    result = manager.complete_pairing(
        code_proof=proof,
        client_nonce=nonce,
        device_id=device_id,
        device_public_key=public_b64,
        signature=signature,
        device_name=device_name,
    )
    return private, public_b64, result


def test_pairing_identity_permissions_round_trip_and_envelope(tmp_path):
    now = [1_000.0]
    manager = PairingManager(tmp_path / "pairing", clock=lambda: now[0])
    identity_path = tmp_path / "pairing" / "identity-private.pem"
    assert stat.S_IMODE(identity_path.stat().st_mode) == 0o600
    assert "PRIVATE KEY" not in json.dumps(manager.list_devices())

    private, public_b64, result = _pair_device(manager)
    assert result["status"] == "paired"
    assert result["key_generation"] == 1
    assert result["principal_id"]
    assert result["workstation_public_key"] == manager.workstation_public_key_b64()
    assert "PRIVATE" not in json.dumps(result)

    devices_path = tmp_path / "pairing" / "devices.json"
    assert stat.S_IMODE(devices_path.stat().st_mode) == 0o600
    listed = manager.list_devices()
    assert len(listed) == 1
    assert listed[0]["device_id"] == "phone-1"
    assert listed[0]["active"] is True
    assert "PRIVATE" not in json.dumps(listed)

    key = _client_key(
        private, result["workstation_public_key"], "phone-1", result["key_generation"]
    )
    envelope = seal_envelope(
        key,
        {"op": "whoami", "args": {}},
        device_id="phone-1",
        key_generation=1,
        counter=1,
    )
    payload, device = manager.open_from_device(envelope)
    assert payload == {"op": "whoami", "args": {}}
    assert device["principal_id"] == result["principal_id"]

    response = manager.seal_for_device("phone-1", {"ok": True, "op": "whoami"}, counter=1)
    opened = open_envelope(key, response, expected_context="response")
    assert opened == {"ok": True, "op": "whoami"}

    # Deterministic principal survives a manager restart on the same data dir.
    restarted = PairingManager(tmp_path / "pairing", clock=lambda: now[0])
    assert restarted.principal_id_for("phone-1") == result["principal_id"]


def test_pairing_identity_permission_fail_closed(tmp_path):
    manager = PairingManager(tmp_path / "pairing")
    identity_path = tmp_path / "pairing" / "identity-private.pem"
    os.chmod(identity_path, 0o644)
    with pytest.raises(PairingError):
        PairingManager(tmp_path / "pairing", clock=lambda: manager._clock())


def test_challenge_single_use_expiry_and_clock_skew(tmp_path):
    now = [2_000.0]
    manager = PairingManager(tmp_path / "pairing", clock=lambda: now[0])
    private, public_b64 = _device_keys()

    challenge = manager.create_challenge()
    assert len(challenge["code"]) == 12
    signature = _sign(private, challenge["code"], "phone-exp", public_b64)
    nonce = secrets.token_hex(16)
    proof = code_proof(challenge["code"], "phone-exp", public_b64, nonce)

    # Client clock skew > 60s is rejected.
    with pytest.raises(PairingError, match="clock skew"):
        manager.complete_pairing(
            code_proof=proof,
            client_nonce=nonce,
            device_id="phone-exp",
            device_public_key=public_b64,
            signature=signature,
            client_time=now[0] + 120,
        )

    # The rejected attempt did not consume the challenge; valid completion works.
    ok = manager.complete_pairing(
        code_proof=proof,
        client_nonce=nonce,
        device_id="phone-exp",
        device_public_key=public_b64,
        signature=signature,
        client_time=now[0] + 5,
    )
    assert ok["status"] == "paired"

    # Replay of the same proof is rejected (single-use).
    with pytest.raises(PairingError, match="invalid or expired"):
        manager.complete_pairing(
            code_proof=proof,
            client_nonce=nonce,
            device_id="phone-exp",
            device_public_key=public_b64,
            signature=signature,
        )

    # A raw code is not accepted in place of the code proof.
    raw = manager.create_challenge()
    with pytest.raises(PairingError, match="invalid or expired"):
        manager.complete_pairing(
            code_proof=raw["code"],
            client_nonce=secrets.token_hex(16),
            device_id="phone-raw",
            device_public_key=public_b64,
            signature=_sign(private, raw["code"], "phone-raw", public_b64),
        )

    # Expired challenge is rejected.
    expired = manager.create_challenge()
    late_nonce = secrets.token_hex(16)
    late_proof = code_proof(expired["code"], "phone-late", public_b64, late_nonce)
    now[0] += 121.0
    with pytest.raises(PairingError, match="expired"):
        manager.complete_pairing(
            code_proof=late_proof,
            client_nonce=late_nonce,
            device_id="phone-late",
            device_public_key=public_b64,
            signature=_sign(private, expired["code"], "phone-late", public_b64),
        )


def test_bad_signature_and_tampered_or_replayed_envelope_rejected(tmp_path):
    manager = PairingManager(tmp_path / "pairing")
    private, public_b64 = _device_keys()
    challenge = manager.create_challenge()
    bad_nonce = secrets.token_hex(16)
    with pytest.raises(PairingError, match="invalid device signature"):
        manager.complete_pairing(
            code_proof=code_proof(challenge["code"], "phone-bad", public_b64, bad_nonce),
            client_nonce=bad_nonce,
            device_id="phone-bad",
            device_public_key=public_b64,
            signature=_sign(private, "WRONGCODE12", "phone-bad", public_b64),
        )

    private, public_b64, result = _pair_device(manager, device_id="phone-ok")
    key = _client_key(
        private, result["workstation_public_key"], "phone-ok", result["key_generation"]
    )
    envelope = seal_envelope(
        key,
        {"op": "status"},
        device_id="phone-ok",
        key_generation=result["key_generation"],
        counter=1,
    )
    payload, _ = manager.open_from_device(envelope)
    assert payload == {"op": "status"}

    # Replay of the same counter is rejected.
    with pytest.raises(PairingError, match="replayed"):
        manager.open_from_device(envelope)

    # Tampering ciphertext with a fresh counter is rejected and does not advance.
    tampered = dict(envelope)
    tampered["counter"] = 2
    raw = bytearray(base64.b64decode(tampered["ciphertext"]))
    raw[0] ^= 0x01
    tampered["ciphertext"] = base64.b64encode(bytes(raw)).decode("ascii")
    with pytest.raises(PairingError, match="authentication failed"):
        manager.open_from_device(tampered)

    # Counter 2 still works after the rejected tampered attempt.
    fresh = seal_envelope(
        key,
        {"op": "whoami"},
        device_id="phone-ok",
        key_generation=result["key_generation"],
        counter=2,
    )
    assert manager.open_from_device(fresh)[0] == {"op": "whoami"}

    # Wrong device id with a valid ciphertext fails closed.
    wrong = seal_envelope(
        key,
        {"op": "whoami"},
        device_id="phone-other",
        key_generation=result["key_generation"],
        counter=3,
    )
    with pytest.raises(PairingError):
        manager.open_from_device(wrong)


def test_unpair_revokes_generation_and_rejects_old_key(tmp_path):
    manager = PairingManager(tmp_path / "pairing")
    private, public_b64, result = _pair_device(manager, device_id="phone-rev")
    key = _client_key(
        private, result["workstation_public_key"], "phone-rev", result["key_generation"]
    )
    revoked = manager.revoke_device("phone-rev")
    assert revoked["status"] == "revoked"
    assert revoked["key_generation"] == result["key_generation"] + 1
    assert revoked["revoked_at"] is not None

    old_envelope = seal_envelope(
        key,
        {"op": "status"},
        device_id="phone-rev",
        key_generation=result["key_generation"],
        counter=1,
    )
    with pytest.raises(PairingError) as exc_info:
        manager.open_from_device(old_envelope)
    assert exc_info.value.status_code == 403
    with pytest.raises(PairingError):
        manager.seal_for_device("phone-rev", {"ok": True}, counter=1)

    # A revoked device may re-pair and receives a strictly newer generation.
    new_private, new_public = _device_keys()
    challenge = manager.create_challenge()
    new_nonce = secrets.token_hex(16)
    repaire = manager.complete_pairing(
        code_proof=code_proof(challenge["code"], "phone-rev", new_public, new_nonce),
        client_nonce=new_nonce,
        device_id="phone-rev",
        device_public_key=new_public,
        signature=_sign(new_private, challenge["code"], "phone-rev", new_public),
    )
    assert repaire["key_generation"] > revoked["key_generation"]


def test_orb_pairing_endpoints_are_local_cookie_lane_only(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("WREN_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("WREN_WORKSPACE", str(tmp_path / "workspace"))
    ctrl = WrenController(stt_provider="mock", model="auto")
    app = create_app(controller=ctrl, auth_token="master-s4")
    local = _local_client(app)
    origin = {"Origin": ORIGIN}

    # Bearer token, even master, cannot manage pairing.
    bearer = TestClient(app, base_url=ORIGIN, headers={"Authorization": "Bearer master-s4"})
    assert bearer.post("/api/pair/challenge").status_code == 403
    assert bearer.get("/api/pair/devices").status_code == 403
    assert bearer.post("/api/pair/revoke", json={"device_id": "x"}).status_code == 403

    # Anonymous non-loopback clients cannot reach pairing management.
    remote = TestClient(app, base_url="http://203.0.113.10:8765")
    assert remote.post("/api/pair/challenge").status_code == 401
    assert remote.get("/api/pair/devices").status_code == 401

    # Trusted-local Orb cookie lane can create challenges and list devices.
    r_challenge = local.post("/api/pair/challenge", headers=origin)
    assert r_challenge.status_code == 200
    challenge = r_challenge.json()
    assert len(challenge["code"]) == 12
    assert challenge["workstation_public_key"]

    private, public_b64 = _device_keys()
    nonce = secrets.token_hex(16)
    signature = _sign(private, challenge["code"], "phone-ui", public_b64)
    r_complete = TestClient(app, base_url=ORIGIN).post(
        "/api/pair/complete",
        json={
            "code_proof": code_proof(challenge["code"], "phone-ui", public_b64, nonce),
            "client_nonce": nonce,
            "device_id": "phone-ui",
            "device_public_key": public_b64,
            "signature": signature,
            "device_name": "Pixel 9",
            "client_time": time.time(),
        },
    )
    assert r_complete.status_code == 200, r_complete.text
    paired = r_complete.json()
    assert paired["status"] == "paired"
    assert "PRIVATE" not in r_complete.text
    assert challenge["code"] not in r_complete.text
    verify_workstation_confirmation(
        code=challenge["code"],
        device_id="phone-ui",
        device_public_key_b64=public_b64,
        workstation_public_key_b64=paired["workstation_public_key"],
        key_generation=paired["key_generation"],
        client_nonce=nonce,
        workstation_signature=paired["workstation_signature"],
        key_confirmation=paired["key_confirmation"],
    )

    r_devices = local.get("/api/pair/devices")
    assert r_devices.status_code == 200
    devices = r_devices.json()["devices"]
    assert [d["device_id"] for d in devices] == ["phone-ui"]
    assert "PRIVATE" not in r_devices.text

    r_revoke = local.post("/api/pair/revoke", json={"device_id": "phone-ui"}, headers=origin)
    assert r_revoke.status_code == 200
    assert r_revoke.json()["status"] == "revoked"

    # Audit log records pairing events without leaking key material.
    audit_dir = tmp_path / "wren" / "audit"
    audit_text = "\n".join(p.read_text(encoding="utf-8") for p in audit_dir.glob("*.md"))
    assert "pairing.challenge" in audit_text
    assert "pairing.complete" in audit_text
    assert "pairing.revoke" in audit_text
    assert "PRIVATE KEY" not in audit_text
    assert private is not None


def test_public_pair_complete_and_envelope_route_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("WREN_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("WREN_WORKSPACE", str(tmp_path / "workspace"))
    ctrl = WrenController(stt_provider="mock", model="auto")
    app = create_app(controller=ctrl, auth_token="master-s4")
    local = _local_client(app)
    origin = {"Origin": ORIGIN}
    public = TestClient(app, base_url=ORIGIN)

    challenge = local.post("/api/pair/challenge", headers=origin).json()
    private, public_b64 = _device_keys()
    nonce = secrets.token_hex(16)
    signature = _sign(private, challenge["code"], "phone-e2e", public_b64)
    complete = public.post(
        "/api/pair/complete",
        json={
            "code_proof": code_proof(challenge["code"], "phone-e2e", public_b64, nonce),
            "client_nonce": nonce,
            "device_id": "phone-e2e",
            "device_public_key": public_b64,
            "signature": signature,
            "device_name": "Phone E2E",
        },
    )
    assert complete.status_code == 200, complete.text
    paired = complete.json()
    assert challenge["code"] not in complete.text
    verify_workstation_confirmation(
        code=challenge["code"],
        device_id="phone-e2e",
        device_public_key_b64=public_b64,
        workstation_public_key_b64=paired["workstation_public_key"],
        key_generation=paired["key_generation"],
        client_nonce=nonce,
        workstation_signature=paired["workstation_signature"],
        key_confirmation=paired["key_confirmation"],
    )
    device_id = paired["device_id"]
    generation = paired["key_generation"]
    key = _client_key(private, paired["workstation_public_key"], device_id, generation)

    def sealed_call(op: str, args: dict, counter: int) -> dict:
        envelope = seal_envelope(
            key,
            {"op": op, "args": args},
            device_id=device_id,
            key_generation=generation,
            counter=counter,
        )
        res = public.post("/api/pair/envelope", json=envelope)
        assert res.status_code == 200, res.text
        return open_envelope(key, res.json(), expected_context="response")

    whoami = sealed_call("whoami", {}, 1)
    assert whoami["ok"] is True
    assert whoami["result"]["principal_id"] == paired["principal_id"]
    assert whoami["result"]["scopes"] == ["read", "write"]
    assert whoami["result"]["paired_device"] is True

    status = sealed_call("status", {}, 2)
    assert status["result"]["state"] == "IDLE"

    created = sealed_call("handoff_create", {"task": "bring the cable", "requires": []}, 3)
    assert created["result"]["creator_principal"] == paired["principal_id"]
    listed = sealed_call("handoff_list", {}, 4)
    assert any(h["task"] == "bring the cable" for h in listed["result"]["handoffs"])

    # Operations outside the paired-device allowlist are refused.
    bad_op = public.post(
        "/api/pair/envelope",
        json=seal_envelope(
            key,
            {"op": "paste", "args": {}},
            device_id=device_id,
            key_generation=generation,
            counter=5,
        ),
    )
    assert bad_op.status_code == 403

    # Replayed counter is rejected with 401.
    replay = seal_envelope(
        key,
        {"op": "whoami", "args": {}},
        device_id=device_id,
        key_generation=generation,
        counter=1,
    )
    assert public.post("/api/pair/envelope", json=replay).status_code == 401

    # Tampered envelope is rejected with 401.
    tampered = seal_envelope(
        key,
        {"op": "whoami", "args": {}},
        device_id=device_id,
        key_generation=generation,
        counter=6,
    )
    raw = bytearray(base64.b64decode(tampered["ciphertext"]))
    raw[-1] ^= 0x01
    tampered["ciphertext"] = base64.b64encode(bytes(raw)).decode("ascii")
    assert public.post("/api/pair/envelope", json=tampered).status_code == 401

    # Revoke through the valid encrypted channel state change: local Orb only.
    revoke = local.post("/api/pair/revoke", json={"device_id": device_id}, headers=origin)
    assert revoke.status_code == 200
    revoked_call = public.post(
        "/api/pair/envelope",
        json=seal_envelope(
            key,
            {"op": "whoami", "args": {}},
            device_id=device_id,
            key_generation=generation,
            counter=7,
        ),
    )
    assert revoked_call.status_code == 403


def test_phone_rejects_substituted_workstation_key_and_bad_confirmation(tmp_path):
    manager = PairingManager(tmp_path / "pairing")
    private, public_b64 = _device_keys()
    challenge = manager.create_challenge()
    nonce = secrets.token_hex(16)
    device_id = "phone-verify"
    result = manager.complete_pairing(
        code_proof=code_proof(challenge["code"], device_id, public_b64, nonce),
        client_nonce=nonce,
        device_id=device_id,
        device_public_key=public_b64,
        signature=_sign(private, challenge["code"], device_id, public_b64),
    )
    args = {
        "code": challenge["code"],
        "device_id": device_id,
        "device_public_key_b64": public_b64,
        "workstation_public_key_b64": result["workstation_public_key"],
        "key_generation": result["key_generation"],
        "client_nonce": nonce,
        "workstation_signature": result["workstation_signature"],
        "key_confirmation": result["key_confirmation"],
    }
    verify_workstation_confirmation(**args)

    # A man-in-the-middle substituting its own workstation key is rejected.
    attacker = ec.generate_private_key(ec.SECP256R1())
    attacker_pub = public_key_spki_b64(attacker.public_key())
    with pytest.raises(PairingError, match="signature"):
        verify_workstation_confirmation(
            **{**args, "workstation_public_key_b64": attacker_pub}
        )

    # A signature over a different transcript is rejected.
    with pytest.raises(PairingError, match="signature"):
        verify_workstation_confirmation(
            **{**args, "client_nonce": secrets.token_hex(16)}
        )

    # A wrong code-bound key confirmation is rejected.
    with pytest.raises(PairingError, match="confirmation"):
        verify_workstation_confirmation(**{**args, "key_confirmation": "0" * 64})

    # A different typed code fails verification (bad signature or confirmation).
    with pytest.raises(PairingError):
        verify_workstation_confirmation(**{**args, "code": "AAAAAAAAAAAA"})
