from __future__ import annotations

import hashlib
import hmac
import os
import stat
import tempfile
from pathlib import Path


class IdentityError(RuntimeError):
    pass


def _default_config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "wren"


def _key_path(config_dir: str | os.PathLike[str] | None) -> Path:
    return Path(config_dir).expanduser() if config_dir is not None else _default_config_dir()


def _read_private_key(path: Path) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise IdentityError(f"installation key is unavailable: {path}") from exc
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise IdentityError(f"installation key is not a regular file: {path}")
        if stat.S_IMODE(info.st_mode) != 0o600:
            raise IdentityError(f"installation key must have mode 0600: {path}")
        key = handle.read(33)
    if len(key) != 32:
        raise IdentityError(f"installation key must contain exactly 32 bytes: {path}")
    return key


def load_or_create_installation_key(
    config_dir: str | os.PathLike[str] | None = None,
    *,
    principals_exist: bool,
) -> bytes:
    directory = _key_path(config_dir)
    path = directory / "principal-hmac-key"
    if path.exists() or path.is_symlink():
        return _read_private_key(path)
    if principals_exist:
        raise IdentityError(f"installation key is missing but principals exist: {path}")

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".principal-hmac-key-", dir=directory)
    temporary = Path(temporary_name)
    try:
        key = os.urandom(32)
        with os.fdopen(descriptor, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(key)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            return _read_private_key(path)
        return key
    finally:
        temporary.unlink(missing_ok=True)


def validate_installation_key(
    config_dir: str | os.PathLike[str] | None = None,
    *,
    principals_exist: bool,
) -> bytes:
    return load_or_create_installation_key(config_dir, principals_exist=principals_exist)


def derive_installation_id(key: bytes) -> str:
    digest = hmac.new(key, b"wren-installation-v1\0", hashlib.sha256).digest()
    return digest[:16].hex()


def derive_principal_id(key: bytes, token: str) -> str:
    return hmac.new(key, b"wren-principal-v1\0" + token.encode("utf-8"), hashlib.sha256).hexdigest()
