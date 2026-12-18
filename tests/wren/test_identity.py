import hashlib
import hmac
import json
import stat
from pathlib import Path

import pytest

from wren.core.auth import resolve_agent, tool_allowed
from wren.core.identity import (
    IdentityError,
    derive_installation_id,
    derive_principal_id,
    load_or_create_installation_key,
    validate_installation_key,
)


@pytest.fixture
def identity_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("WREN_AGENT_TOKENS", raising=False)
    return tmp_path


def _write_agents(home: Path, tokens: dict, *, schema_version=1, installation_id=None):
    key = load_or_create_installation_key(home / "wren", principals_exist=False)
    bound_id = installation_id or derive_installation_id(key)
    payload = {
        "schema_version": schema_version,
        "installation_id": bound_id,
        "tokens": tokens,
    }
    path = home / "wren" / "agent-tokens.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    path.chmod(0o600)
    return key, path


def test_installation_key_is_private_stable_and_bound(identity_home):
    key = load_or_create_installation_key(identity_home / "wren", principals_exist=False)
    path = identity_home / "wren" / "principal-hmac-key"
    assert len(key) == 32
    assert path.read_bytes() == key
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load_or_create_installation_key(identity_home / "wren", principals_exist=True) == key
    assert len(derive_installation_id(key)) == 32


def test_principal_is_full_hmac_and_token_rotation_creates_new_identity(identity_home):
    key = load_or_create_installation_key(identity_home / "wren", principals_exist=False)
    first = derive_principal_id(key, "first-token")
    rotated = derive_principal_id(key, "rotated-token")
    expected = hmac.new(key, b"wren-principal-v1\0first-token", hashlib.sha256).hexdigest()
    assert first == expected
    assert len(first) == 64
    assert derive_principal_id(key, "first-token") == first
    assert rotated != first


def test_valid_agent_metadata_resolves_immutable_principal(identity_home):
    key, _ = _write_agents(
        identity_home,
        {
            "agent-token": {
                "name": "shared-name",
                "scopes": ["read"],
                "principal_id": derive_principal_id(
                    load_or_create_installation_key(identity_home / "wren", principals_exist=False),
                    "agent-token",
                ),
            }
        },
    )
    assert key == load_or_create_installation_key(identity_home / "wren", principals_exist=True)
    assert resolve_agent("agent-token", "master-token") == {
        "principal_id": derive_principal_id(key, "agent-token"),
        "name": "shared-name",
        "scopes": ["read"],
        "installation_id": derive_installation_id(key),
    }


def test_duplicate_display_names_do_not_share_principal(identity_home):
    key = load_or_create_installation_key(identity_home / "wren", principals_exist=False)
    _write_agents(
        identity_home,
        {
            token: {
                "name": "same-name",
                "scopes": ["read"],
                "principal_id": derive_principal_id(key, token),
            }
            for token in ("token-a", "token-b")
        },
    )
    first = resolve_agent("token-a", None)
    second = resolve_agent("token-b", None)
    assert first is not None and second is not None
    assert first["name"] == second["name"]
    assert first["principal_id"] != second["principal_id"]


def test_master_token_resolves_distinct_full_principal(identity_home):
    key = load_or_create_installation_key(identity_home / "wren", principals_exist=False)
    master = resolve_agent("master-token", "master-token")
    assert master == {
        "principal_id": derive_principal_id(key, "master-token"),
        "name": "master",
        "scopes": ["*"],
        "installation_id": derive_installation_id(key),
    }
    assert resolve_agent(None, "master-token") is None
    assert resolve_agent("unknown", "master-token") is None


def test_legacy_or_incomplete_agent_metadata_is_quarantined(identity_home):
    path = identity_home / "wren" / "agent-tokens.json"
    path.parent.mkdir(parents=True)
    load_or_create_installation_key(path.parent, principals_exist=False)
    path.write_text(json.dumps({"legacy-token": {"name": "legacy", "scopes": ["*"]}}))
    assert resolve_agent("legacy-token", "master-token") is None

    key = load_or_create_installation_key(path.parent, principals_exist=False)
    _write_agents(
        identity_home,
        {"missing-scopes": {"name": "bad", "principal_id": derive_principal_id(key, "missing-scopes")}},
    )
    assert resolve_agent("missing-scopes", None) is None


def test_tampered_installation_or_principal_metadata_is_rejected(identity_home):
    key = load_or_create_installation_key(identity_home / "wren", principals_exist=False)
    token = "agent-token"
    meta = {
        "name": "agent",
        "scopes": ["read"],
        "principal_id": derive_principal_id(key, token),
    }
    _, path = _write_agents(identity_home, {token: meta}, installation_id="0" * 32)
    assert resolve_agent(token, None) is None

    meta["principal_id"] = "f" * 64
    _write_agents(identity_home, {token: meta})
    assert resolve_agent(token, None) is None
    assert path.exists()


def test_missing_key_after_principals_exist_fails_without_rekeying(identity_home):
    config = identity_home / "wren"
    key = load_or_create_installation_key(config, principals_exist=False)
    (config / "agent-tokens.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "installation_id": derive_installation_id(key),
                "tokens": {
                    "agent-token": {
                        "name": "agent",
                        "scopes": ["read"],
                        "principal_id": derive_principal_id(key, "agent-token"),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (config / "principal-hmac-key").unlink()
    with pytest.raises(IdentityError):
        validate_installation_key(config, principals_exist=True)
    assert not (config / "principal-hmac-key").exists()
    with pytest.raises(IdentityError):
        resolve_agent("master-token", "master-token")
    assert not (config / "principal-hmac-key").exists()


def test_fresh_install_without_principal_records_creates_the_key(identity_home):
    config = identity_home / "wren"
    assert not (config / "principal-hmac-key").exists()
    agent = resolve_agent("master-token", "master-token")
    assert agent["name"] == "master"
    assert stat.S_IMODE((config / "principal-hmac-key").stat().st_mode) == 0o600


def test_unsafe_key_permissions_and_malformed_key_fail_closed(identity_home):
    config = identity_home / "wren"
    load_or_create_installation_key(config, principals_exist=False)
    path = config / "principal-hmac-key"
    path.chmod(0o644)
    with pytest.raises(IdentityError):
        validate_installation_key(config, principals_exist=True)
    path.chmod(0o600)
    path.write_bytes(b"short")
    with pytest.raises(IdentityError):
        validate_installation_key(config, principals_exist=True)
    assert path.read_bytes() == b"short"


def test_explicit_scope_matrix_and_unknown_tool_denial():
    read = {"scopes": ["read"]}
    writer = {"scopes": ["write"]}
    approver = {"scopes": ["approve"]}
    admin = {"scopes": ["admin"]}
    researcher = {"scopes": ["research"]}
    master = {"scopes": ["*"]}

    assert tool_allowed(read, "ren_status")
    assert tool_allowed(read, "ren_files", {"op": "read"})
    assert tool_allowed(read, "ren_converse")
    assert tool_allowed(read, "ren_live_converse")
    assert not tool_allowed(read, "ren_files", {"op": "write"})
    assert not tool_allowed(read, "ren_browser")

    assert tool_allowed(writer, "ren_browser")
    assert tool_allowed(writer, "ren_files", {"op": "write"})
    assert not tool_allowed(writer, "ren_work_resolve")
    assert not tool_allowed(writer, "ren_work_policy", {"get": False})
    assert not tool_allowed(writer, "ren_future_tool")

    assert tool_allowed(approver, "ren_work_resolve")
    assert not tool_allowed(approver, "ren_browser")
    assert tool_allowed(admin, "ren_work_policy", {"get": False})
    assert not tool_allowed(admin, "ren_work_resolve")
    assert not tool_allowed(researcher, "ren_browser")
    assert not tool_allowed(researcher, "ren_files", {"op": "write"})
    assert tool_allowed(master, "ren_browser")
    assert not tool_allowed(master, "ren_future_tool")
    assert not tool_allowed(None, "ren_status")
