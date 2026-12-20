"""Clean-room sealed secret store for Ren (mode 0600, origin-bound, never echoed).

Secrets live strictly inside Ren's own data directory (XDG_CONFIG_HOME/wren/secrets.json).
This module NEVER reads /home/chandler/Dev/.env or the OPS vault.
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

SCHEMA_VERSION = 1
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
PLACEHOLDER_RE = re.compile(r"\{\{secret:([A-Za-z0-9][A-Za-z0-9._-]{0,63})\}\}")


class SecretStoreError(ValueError):
    """Raised when a secret cannot be safely stored, listed, or resolved."""


def default_secrets_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "wren" / "secrets.json"


def validate_secret_name(name: str) -> str:
    raw = (name or "").strip()
    if not NAME_RE.match(raw):
        raise SecretStoreError(f"Invalid secret name: {raw!r}")
    return raw


def normalize_origin(url_or_origin: str) -> str:
    raw = (url_or_origin or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise SecretStoreError("Secret origin must be a valid http or https URL")
    if parsed.username or parsed.password:
        raise SecretStoreError("Secret origin must not contain embedded credentials")
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    port = parsed.port
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


class SealedSecretStore:
    """Thread-safe, mode-0600, origin-bound secret store."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_secrets_path()
        self._lock = threading.Lock()

    def _read_raw(self) -> dict[str, dict]:
        if not self.path.exists() and not self.path.is_symlink():
            return {}
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.path, flags)
        except OSError as exc:
            raise SecretStoreError("Secret store is unreadable or unsafe (symlink refused)") from exc
        try:
            with os.fdopen(fd, "r", encoding="utf-8") as fh:
                info = os.fstat(fh.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise SecretStoreError("Secret store must be a regular file")
                if stat.S_IMODE(info.st_mode) != 0o600:
                    raise SecretStoreError("Secret store must have mode 0600")
                payload = json.loads(fh.read())
        except SecretStoreError:
            raise
        except (OSError, ValueError) as exc:
            raise SecretStoreError("Secret store payload is invalid") from exc
        if (
            not isinstance(payload, dict)
            or payload.get("schema_version") != SCHEMA_VERSION
            or not isinstance(payload.get("secrets"), dict)
        ):
            raise SecretStoreError("Secret store schema is invalid")
        return payload["secrets"]

    def _write_raw(self, entries: dict[str, dict]) -> None:
        if self.path.is_symlink():
            raise SecretStoreError("Secret store path must not be a symlink")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        body = json.dumps({"schema_version": SCHEMA_VERSION, "secrets": entries}, sort_keys=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".secrets-", dir=self.path.parent)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                os.fchmod(fh.fileno(), 0o600)
                fh.write(body)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.path)
        finally:
            tmp_path.unlink(missing_ok=True)

    @staticmethod
    def _meta(name: str, entry: dict) -> dict:
        return {
            "name": name,
            "origin": entry.get("origin", ""),
            "updated_at": entry.get("updated_at"),
            "note": entry.get("note", ""),
        }

    def set_secret(self, name: str, value: str, origin: str, *, note: str = "") -> dict:
        clean_name = validate_secret_name(name)
        if not isinstance(value, str) or not value:
            raise SecretStoreError("Secret value must be a non-empty string")
        clean_origin = normalize_origin(origin)
        entry = {
            "value": value,
            "origin": clean_origin,
            "updated_at": round(time.time(), 3),
            "note": str(note or "")[:200],
        }
        with self._lock:
            entries = self._read_raw()
            entries[clean_name] = entry
            self._write_raw(entries)
        return self._meta(clean_name, entry)

    def delete_secret(self, name: str) -> bool:
        clean_name = validate_secret_name(name)
        with self._lock:
            entries = self._read_raw()
            if clean_name not in entries:
                return False
            entries.pop(clean_name)
            self._write_raw(entries)
        return True

    def list_secrets(self) -> list[dict]:
        with self._lock:
            entries = self._read_raw()
        return [self._meta(name, entries[name]) for name in sorted(entries)]

    def resolve_for_origin(self, name: str, current_url: str) -> str:
        clean_name = validate_secret_name(name)
        current_origin = normalize_origin(current_url)
        with self._lock:
            entries = self._read_raw()
        entry = entries.get(clean_name)
        if not isinstance(entry, dict) or not isinstance(entry.get("value"), str):
            raise SecretStoreError(f"Secret '{clean_name}' is not stored")
        bound = entry.get("origin", "")
        if bound != current_origin:
            raise SecretStoreError(
                f"Secret '{clean_name}' is not bound to origin {current_origin}"
            )
        return entry["value"]

    def resolve_placeholders(self, text: str, current_url: str) -> str:
        if "{{secret:" not in text:
            return text

        def _sub(match: re.Match[str]) -> str:
            return self.resolve_for_origin(match.group(1), current_url)

        resolved = PLACEHOLDER_RE.sub(_sub, text)
        if "{{secret:" in resolved:
            raise SecretStoreError("Malformed secret placeholder")
        return resolved
