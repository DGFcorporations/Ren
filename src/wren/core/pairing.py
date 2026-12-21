"""Workstation side of Ren's clean-room E2EE device pairing (S4).

- Long-term P-256 identity keypair stored with mode 0600 in Wren's data directory.
- Single-use 120-second pairing challenges bound to a short typed code.
- ECDH P-256 + HKDF-SHA256 + AES-256-GCM envelopes for paired devices.
- Monotonic per-device counters, key generations, and immediate revocation.

Private keys and raw pairing material never appear in API responses, logs,
traces, audit files, or device listings.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from wren.core.identity import (
    derive_installation_id,
    load_or_create_installation_key,
)

SCHEMA_VERSION = 1
ENVELOPE_VERSION = 1
CHALLENGE_TTL_SECONDS = 120.0
CLOCK_SKEW_SECONDS = 60.0
PAIRING_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PAIRING_CODE_LENGTH = 12
DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CLIENT_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
HKDF_SALT = b"wren-pair-v1"
IDENTITY_FILENAME = "identity-private.pem"
DEVICES_FILENAME = "devices.json"
ALGORITHM_LABEL = "ECDH-P256+HKDF-SHA256+AES-256-GCM"


class PairingError(ValueError):
    """Raised when pairing or envelope verification fails closed."""

    def __init__(self, message: str, *, status_code: int = 401) -> None:
        super().__init__(message)
        self.status_code = status_code


def default_pairing_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "wren" / "pairing"


def _b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _b64d(value: str) -> bytes:
    if not isinstance(value, str):
        raise PairingError("invalid base64 field", status_code=400)
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise PairingError("invalid base64 field", status_code=400) from exc


def _read_private_file(path: Path) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise PairingError("pairing identity key is unreadable or unsafe") from exc
    with os.fdopen(fd, "rb") as fh:
        info = os.fstat(fh.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise PairingError("pairing identity key must be a regular file")
        if stat.S_IMODE(info.st_mode) != 0o600:
            raise PairingError("pairing identity key must have mode 0600")
        return fh.read()


def _atomic_write_private(path: Path, data: bytes) -> None:
    if path.is_symlink():
        raise PairingError("pairing store path must not be a symlink")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".pairing-", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def public_key_spki_b64(public_key: ec.EllipticCurvePublicKey) -> str:
    return _b64e(
        public_key.public_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )


def load_public_key_spki_b64(value: str) -> ec.EllipticCurvePublicKey:
    der = _b64d(value)
    try:
        key = serialization.load_der_public_key(der)
    except Exception as exc:
        raise PairingError("invalid device public key", status_code=400) from exc
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise PairingError("device public key must be P-256", status_code=400)
    return key


def pairing_transcript(code: str, device_id: str, device_public_key_b64: str) -> bytes:
    return f"wren-pair-v1|{code}|{device_id}|{device_public_key_b64}".encode()


def _request_transcript(
    device_id: str, device_public_key_b64: str, client_nonce: str
) -> bytes:
    return (
        f"wren-pair-request-v1|{device_id}|{device_public_key_b64}|{client_nonce}"
    ).encode()


def confirmation_transcript(
    *,
    code: str,
    device_id: str,
    device_public_key_b64: str,
    workstation_public_key_b64: str,
    key_generation: int,
    client_nonce: str,
) -> bytes:
    return (
        f"wren-pair-confirm-v1|{code}|{device_id}|{device_public_key_b64}|"
        f"{workstation_public_key_b64}|{int(key_generation)}|{client_nonce}"
    ).encode()


def derive_confirmation_key(code: str) -> bytes:
    normalized = (code or "").strip().upper()
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=HKDF_SALT,
        info=b"wren-pair-code-confirm-v1",
    ).derive(normalized.encode("utf-8"))


def confirmation_mac(code: str, transcript: bytes) -> str:
    return hmac.new(derive_confirmation_key(code), transcript, hashlib.sha256).hexdigest()


def code_proof(
    code: str, device_id: str, device_public_key_b64: str, client_nonce: str
) -> str:
    """Proof that the phone knows the out-of-band code, without sending the code."""
    transcript = _request_transcript(device_id, device_public_key_b64, client_nonce)
    return confirmation_mac(code, transcript)


def verify_workstation_confirmation(
    *,
    code: str,
    device_id: str,
    device_public_key_b64: str,
    workstation_public_key_b64: str,
    key_generation: int,
    client_nonce: str,
    workstation_signature: str,
    key_confirmation: str,
) -> None:
    """Verify the workstation key before the phone trusts or stores it.

    Two checks must pass: the workstation's P-256 signature over the pairing
    confirmation transcript (proves possession of the returned key), and the
    MAC bound to the typed pairing code (binds that key to this out-of-band
    pairing session and the phone's fresh nonce).
    """
    if not CLIENT_NONCE_RE.match(client_nonce or ""):
        raise PairingError("invalid pairing nonce", status_code=400)
    normalized_code = (code or "").strip().upper()
    ws_pub = load_public_key_spki_b64(workstation_public_key_b64)
    transcript = confirmation_transcript(
        code=normalized_code,
        device_id=device_id,
        device_public_key_b64=device_public_key_b64,
        workstation_public_key_b64=workstation_public_key_b64,
        key_generation=key_generation,
        client_nonce=client_nonce,
    )
    try:
        sig = _b64d(workstation_signature)
    except PairingError as exc:
        raise PairingError("invalid workstation signature", status_code=400) from exc
    try:
        ws_pub.verify(sig, transcript, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature as exc:
        raise PairingError("workstation signature does not match its public key") from exc
    expected = confirmation_mac(normalized_code, transcript)
    if not hmac.compare_digest(expected, str(key_confirmation or "").lower()):
        raise PairingError("workstation key confirmation failed")


def derive_envelope_key(
    private_key: ec.EllipticCurvePrivateKey,
    peer_public_key: ec.EllipticCurvePublicKey,
    device_id: str,
    key_generation: int,
) -> bytes:
    shared = private_key.exchange(ec.ECDH(), peer_public_key)
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=HKDF_SALT,
        info=f"wren-envelope-v1|{device_id}|{int(key_generation)}".encode(),
    ).derive(shared)


def _envelope_aad(device_id: str, key_generation: int, counter: int, context: str) -> bytes:
    return f"wren-pair-v1|{device_id}|{int(key_generation)}|{int(counter)}|{context}".encode()


def seal_envelope(
    key: bytes,
    payload: dict[str, Any],
    *,
    device_id: str,
    key_generation: int,
    counter: int,
    context: str = "request",
    nonce: bytes | None = None,
) -> dict[str, Any]:
    raw_nonce = nonce if nonce is not None else os.urandom(12)
    if len(raw_nonce) != 12:
        raise PairingError("envelope nonce must be 12 bytes", status_code=400)
    plaintext = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    aad = _envelope_aad(device_id, key_generation, counter, context)
    ciphertext = AESGCM(key).encrypt(raw_nonce, plaintext, aad)
    return {
        "v": ENVELOPE_VERSION,
        "device_id": device_id,
        "key_generation": int(key_generation),
        "counter": int(counter),
        "nonce": _b64e(raw_nonce),
        "ciphertext": _b64e(ciphertext),
    }


def open_envelope(
    key: bytes,
    envelope: dict[str, Any],
    *,
    expected_context: str = "request",
) -> dict[str, Any]:
    if not isinstance(envelope, dict):
        raise PairingError("malformed envelope", status_code=400)
    if envelope.get("v") != ENVELOPE_VERSION:
        raise PairingError("unsupported envelope version", status_code=400)
    device_id = envelope.get("device_id")
    key_generation = envelope.get("key_generation")
    counter = envelope.get("counter")
    if not isinstance(device_id, str) or not DEVICE_ID_RE.match(device_id):
        raise PairingError("malformed envelope device id", status_code=400)
    if not isinstance(key_generation, int) or key_generation < 1:
        raise PairingError("malformed envelope generation", status_code=400)
    if not isinstance(counter, int) or counter < 1:
        raise PairingError("malformed envelope counter", status_code=400)
    nonce = _b64d(envelope.get("nonce", ""))
    ciphertext = _b64d(envelope.get("ciphertext", ""))
    if len(nonce) != 12:
        raise PairingError("malformed envelope nonce", status_code=400)
    aad = _envelope_aad(device_id, key_generation, counter, expected_context)
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, aad)
    except InvalidTag as exc:
        raise PairingError("envelope authentication failed") from exc
    try:
        payload = json.loads(plaintext.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PairingError("envelope payload is invalid") from exc
    if not isinstance(payload, dict):
        raise PairingError("envelope payload must be an object")
    return payload


class PairingManager:
    """Owns the workstation pairing identity, challenges, devices, and envelopes."""

    def __init__(
        self,
        data_dir: Path | None = None,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.data_dir = Path(data_dir) if data_dir is not None else default_pairing_dir()
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._challenges: dict[str, dict[str, Any]] = {}
        self._identity_private = self._load_or_create_identity()
        self._devices = self._load_devices()

    # ------------------------------------------------------------------ identity
    def _identity_path(self) -> Path:
        return self.data_dir / IDENTITY_FILENAME

    def _load_or_create_identity(self) -> ec.EllipticCurvePrivateKey:
        path = self._identity_path()
        if path.exists() or path.is_symlink():
            pem = _read_private_file(path)
            try:
                key = serialization.load_pem_private_key(pem, password=None)
            except Exception as exc:
                raise PairingError("pairing identity key is invalid") from exc
            if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(
                key.curve, ec.SECP256R1
            ):
                raise PairingError("pairing identity key must be P-256")
            return key
        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        _atomic_write_private(path, pem)
        return key

    def workstation_public_key_b64(self) -> str:
        return public_key_spki_b64(self._identity_private.public_key())

    def _installation_key(self) -> bytes:
        config_dir = self.data_dir.parent
        principals_exist = (config_dir / "agent-tokens.json").exists()
        return load_or_create_installation_key(config_dir, principals_exist=principals_exist)

    def installation_id(self) -> str:
        return derive_installation_id(self._installation_key())

    def principal_id_for(self, device_id: str) -> str:
        from wren.core.auth import derive_device_principal_id

        return derive_device_principal_id(self._installation_key(), device_id)

    def device_agent(self, device: dict[str, Any]) -> dict[str, Any]:
        from wren.core.auth import paired_device_agent

        return paired_device_agent(device, self._installation_key())

    # ------------------------------------------------------------------ devices
    def _devices_path(self) -> Path:
        return self.data_dir / DEVICES_FILENAME

    def _load_devices(self) -> dict[str, dict[str, Any]]:
        path = self._devices_path()
        if not path.exists() and not path.is_symlink():
            return {}
        try:
            payload = json.loads(_read_private_file(path).decode("utf-8"))
        except PairingError:
            raise
        except Exception as exc:
            raise PairingError("device registry is invalid") from exc
        if (
            not isinstance(payload, dict)
            or payload.get("schema_version") != SCHEMA_VERSION
            or not isinstance(payload.get("devices"), dict)
        ):
            raise PairingError("device registry schema is invalid")
        return payload["devices"]

    def _save_devices(self) -> None:
        body = json.dumps(
            {"schema_version": SCHEMA_VERSION, "devices": self._devices},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        _atomic_write_private(self._devices_path(), body)

    def list_devices(self) -> list[dict[str, Any]]:
        with self._lock:
            items: list[dict[str, Any]] = []
            for device_id in sorted(self._devices):
                rec = self._devices[device_id]
                items.append(
                    {
                        "device_id": device_id,
                        "device_name": rec.get("device_name", ""),
                        "public_key": rec.get("public_key", ""),
                        "key_generation": rec.get("key_generation"),
                        "last_counter": rec.get("last_counter", 0),
                        "revoked_at": rec.get("revoked_at"),
                        "created_at": rec.get("created_at"),
                        "active": not rec.get("revoked_at"),
                    }
                )
            return items

    def revoke_device(self, device_id: str) -> dict[str, Any]:
        clean = (device_id or "").strip()
        if not DEVICE_ID_RE.match(clean):
            raise PairingError("invalid device id", status_code=400)
        with self._lock:
            rec = self._devices.get(clean)
            if rec is None:
                raise PairingError("unknown device", status_code=404)
            if not rec.get("revoked_at"):
                rec["revoked_at"] = round(self._clock(), 3)
                rec["key_generation"] = int(rec.get("key_generation", 1)) + 1
                self._save_devices()
            return {
                "status": "revoked",
                "device_id": clean,
                "key_generation": rec["key_generation"],
                "revoked_at": rec["revoked_at"],
            }

    # ------------------------------------------------------------------ challenges
    def _purge_challenges(self, now: float) -> None:
        stale = [
            pairing_id
            for pairing_id, ch in self._challenges.items()
            if ch["used"] or now > ch["expires_at"] + CLOCK_SKEW_SECONDS
        ]
        for pairing_id in stale:
            self._challenges.pop(pairing_id, None)

    def create_challenge(self, ttl_s: float = CHALLENGE_TTL_SECONDS) -> dict[str, Any]:
        ttl = min(max(float(ttl_s), 1.0), CHALLENGE_TTL_SECONDS)
        with self._lock:
            now = self._clock()
            self._purge_challenges(now)
            code = "".join(
                secrets.choice(PAIRING_CODE_ALPHABET) for _ in range(PAIRING_CODE_LENGTH)
            )
            pairing_id = secrets.token_hex(12)
            self._challenges[pairing_id] = {
                "pairing_id": pairing_id,
                "code": code,
                "created_at": now,
                "expires_at": now + ttl,
                "used": False,
            }
            return {
                "pairing_id": pairing_id,
                "code": code,
                "expires_at": round(now + ttl, 3),
                "ttl_s": ttl,
                "workstation_public_key": self.workstation_public_key_b64(),
                "algorithm": ALGORITHM_LABEL,
            }

    def _match_challenge_proof_locked(
        self,
        proof: str,
        device_id: str,
        device_public_key: str,
        client_nonce: str,
        now: float,
    ) -> dict[str, Any]:
        required = (proof or "").strip().lower()
        if not required:
            raise PairingError("pairing proof is required", status_code=400)
        self._purge_challenges(now)
        transcript = _request_transcript(device_id, device_public_key, client_nonce)
        for pairing_id, challenge in list(self._challenges.items()):
            expected = confirmation_mac(challenge["code"], transcript)
            if not secrets.compare_digest(expected, required):
                continue
            if now > challenge["expires_at"]:
                self._challenges.pop(pairing_id, None)
                raise PairingError("pairing code expired")
            if now < challenge["created_at"] - CLOCK_SKEW_SECONDS:
                raise PairingError("clock skew rejected")
            challenge["used"] = True
            self._challenges.pop(pairing_id, None)
            return challenge
        raise PairingError("pairing proof is invalid or expired")

    def complete_pairing(
        self,
        *,
        code_proof: str,
        client_nonce: str,
        device_id: str,
        device_public_key: str,
        signature: str,
        device_name: str = "",
        client_time: float | None = None,
    ) -> dict[str, Any]:
        clean_device_id = (device_id or "").strip()
        if not DEVICE_ID_RE.match(clean_device_id):
            raise PairingError("invalid device id", status_code=400)
        if not CLIENT_NONCE_RE.match(client_nonce or ""):
            raise PairingError("invalid pairing nonce", status_code=400)
        pub = load_public_key_spki_b64(device_public_key)
        now = self._clock()
        if client_time is not None:
            try:
                skew = abs(float(client_time) - now)
            except (TypeError, ValueError) as exc:
                raise PairingError("invalid client time", status_code=400) from exc
            if skew > CLOCK_SKEW_SECONDS:
                raise PairingError("clock skew rejected")
        try:
            sig = _b64d(signature)
        except PairingError as exc:
            raise PairingError("invalid device signature", status_code=400) from exc
        with self._lock:
            challenge = self._match_challenge_proof_locked(
                code_proof, clean_device_id, device_public_key, client_nonce, now
            )
            transcript = pairing_transcript(
                challenge["code"], clean_device_id, device_public_key
            )
            try:
                pub.verify(sig, transcript, ec.ECDSA(hashes.SHA256()))
            except InvalidSignature as exc:
                raise PairingError("invalid device signature") from exc
            existing = self._devices.get(clean_device_id)
            if existing is not None:
                if not existing.get("revoked_at"):
                    raise PairingError("device is already paired", status_code=403)
                generation = int(existing.get("key_generation", 1)) + 1
            else:
                generation = 1
            record = {
                "device_id": clean_device_id,
                "device_name": str(device_name or "")[:80],
                "public_key": device_public_key,
                "key_generation": generation,
                "last_counter": 0,
                "revoked_at": None,
                "created_at": round(now, 3),
            }
            self._devices[clean_device_id] = record
            self._save_devices()
            workstation_pub = self.workstation_public_key_b64()
            confirm = confirmation_transcript(
                code=challenge["code"],
                device_id=clean_device_id,
                device_public_key_b64=device_public_key,
                workstation_public_key_b64=workstation_pub,
                key_generation=generation,
                client_nonce=client_nonce,
            )
            workstation_signature = _b64e(
                self._identity_private.sign(confirm, ec.ECDSA(hashes.SHA256()))
            )
            key_confirmation = confirmation_mac(challenge["code"], confirm)
        return {
            "status": "paired",
            "device_id": clean_device_id,
            "key_generation": generation,
            "workstation_public_key": workstation_pub,
            "workstation_signature": workstation_signature,
            "key_confirmation": key_confirmation,
            "client_nonce": client_nonce,
            "principal_id": self.principal_id_for(clean_device_id),
            "installation_id": self.installation_id(),
            "algorithm": ALGORITHM_LABEL,
        }

    # ------------------------------------------------------------------ envelopes
    def _device_and_key(
        self, device_id: str, key_generation: int
    ) -> tuple[dict[str, Any], bytes]:
        rec = self._devices.get(device_id)
        if rec is None:
            raise PairingError("unknown device")
        if rec.get("revoked_at"):
            raise PairingError("device revoked", status_code=403)
        if int(rec.get("key_generation", 0)) != int(key_generation):
            raise PairingError("stale device key generation", status_code=403)
        pub = load_public_key_spki_b64(rec["public_key"])
        key = derive_envelope_key(self._identity_private, pub, device_id, key_generation)
        return rec, key

    def open_from_device(
        self, envelope: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if not isinstance(envelope, dict):
            raise PairingError("malformed envelope", status_code=400)
        device_id = envelope.get("device_id")
        key_generation = envelope.get("key_generation")
        counter = envelope.get("counter")
        if not isinstance(device_id, str) or not DEVICE_ID_RE.match(device_id):
            raise PairingError("malformed envelope device id", status_code=400)
        if not isinstance(key_generation, int) or not isinstance(counter, int):
            raise PairingError("malformed envelope", status_code=400)
        with self._lock:
            rec, key = self._device_and_key(device_id, key_generation)
            if counter <= int(rec.get("last_counter", 0)):
                raise PairingError("replayed device envelope")
            payload = open_envelope(key, envelope, expected_context="request")
            rec["last_counter"] = counter
            self._save_devices()
            device_public = {
                "device_id": rec["device_id"],
                "device_name": rec.get("device_name", ""),
                "key_generation": rec["key_generation"],
                "principal_id": self.principal_id_for(rec["device_id"]),
            }
        return payload, device_public

    def seal_for_device(
        self,
        device_id: str,
        payload: dict[str, Any],
        *,
        counter: int,
        nonce: bytes | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            rec = self._devices.get(device_id)
            if rec is None:
                raise PairingError("unknown device")
            if rec.get("revoked_at"):
                raise PairingError("device revoked", status_code=403)
            generation = int(rec["key_generation"])
            pub = load_public_key_spki_b64(rec["public_key"])
            key = derive_envelope_key(self._identity_private, pub, device_id, generation)
        return seal_envelope(
            key,
            payload,
            device_id=device_id,
            key_generation=generation,
            counter=counter,
            context="response",
            nonce=nonce,
        )
