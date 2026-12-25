"""Installation-bound identities and explicit authority for Ren's remote surfaces."""
from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

from wren.core.identity import (
    derive_installation_id,
    derive_principal_id,
    validate_installation_key,
)

TOKEN_SCHEMA_VERSION = 1
VALID_SCOPES = {"read", "write", "research", "approve", "admin", "*"}
PAIRED_DEVICE_SCOPES = ("read", "write")


def derive_device_principal_id(key: bytes, device_id: str) -> str:
    """Deterministic principal binding for an E2EE-paired device (S4)."""
    return derive_principal_id(key, f"device:{device_id}")


def paired_device_agent(device: dict, key: bytes) -> dict:
    """Map a verified paired device to a scoped principal.

    Paired devices may read, converse, and work the handoff queue. They do not
    receive admin/approve scopes; consequential mutations still require the
    existing confirmation/approval gates.
    """
    device_id = str(device.get("device_id") or "").strip()
    if not device_id:
        raise ValueError("paired device record requires device_id")
    name = str(device.get("device_name") or f"device-{device_id[:8]}").strip().lower()
    return {
        "principal_id": derive_device_principal_id(key, device_id),
        "name": name or f"device-{device_id[:8]}",
        "scopes": list(PAIRED_DEVICE_SCOPES),
        "installation_id": derive_installation_id(key),
        "paired_device": True,
        "device_id": device_id,
    }

READ_TOOLS = {
    "ren_status",
    "ren_screen_read",
    "ren_paste_preview",
    "ren_memory_recall",
    "ren_handoff_list",
    "ren_live_context",
    "ren_work_actions",
    "ren_work_status",
    "ren_work_poll",
    "ren_work_approvals",
    "ren_work_route",
    "ren_visual_query",
    "ren_converse",
    "ren_live_converse",
    "ren_secret_list",
    "ren_skill_list",
    "ren_skill_read",
}
WRITE_TOOLS = {
    "ren_dictate",
    "ren_paste_commit",
    "ren_browser",
    "ren_set_mode",
    "ren_agent_hello",
    "ren_memory_remember",
    "ren_memory_forget",
    "ren_handoff_create",
    "ren_handoff_claim",
    "ren_handoff_complete",
    "ren_speak",
    "ren_work_begin",
    "ren_work_cancel",
    "ren_secret_request",
}
APPROVE_TOOLS = {"ren_work_resolve", "ren_approval_revise", "ren_skill_promote"}
ADMIN_TOOLS = {"ren_work_policy", "ren_trace_list"}
KNOWN_TOOLS = READ_TOOLS | WRITE_TOOLS | APPROVE_TOOLS | ADMIN_TOOLS | {
    "ren_files",
    "ren_live_history",
}
READ_FILE_OPS = {"list", "read"}


def _tokens_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "wren" / "agent-tokens.json"


def _valid_operation(tool: str, args: dict) -> bool:
    if tool == "ren_files":
        return args.get("op") in READ_FILE_OPS | {"write"}
    if tool == "ren_live_history":
        return args.get("op", "get") in {"get", "clear"}
    if tool == "ren_work_policy":
        return isinstance(args.get("get"), bool)
    return True


def _load_payload() -> dict:
    try:
        payload = json.loads(_tokens_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def load_agent_tokens() -> dict:
    payload = _load_payload()
    tokens = payload.get("tokens")
    if payload.get("schema_version") != TOKEN_SCHEMA_VERSION or not isinstance(tokens, dict):
        return {}
    return tokens


def _identity(name: str, scopes: list[str], installation_id: str, principal_id: str) -> dict:
    return {
        "principal_id": principal_id,
        "name": name,
        "scopes": scopes,
        "installation_id": installation_id,
    }


def resolve_agent(token: str | None, master_token: str | None) -> dict | None:
    if not token:
        return None
    payload = _load_payload()
    key = validate_installation_key(principals_exist=_tokens_path().exists())
    installation_id = derive_installation_id(key)
    if master_token and secrets.compare_digest(token, master_token):
        return _identity("master", ["*"], installation_id, derive_principal_id(key, token))

    tokens = payload.get("tokens")
    if (
        payload.get("schema_version") != TOKEN_SCHEMA_VERSION
        or not isinstance(tokens, dict)
        or not isinstance(payload.get("installation_id"), str)
        or not secrets.compare_digest(payload["installation_id"], installation_id)
    ):
        return None

    for candidate, meta in tokens.items():
        if not isinstance(candidate, str) or not secrets.compare_digest(token, candidate):
            continue
        if not isinstance(meta, dict):
            return None
        name = meta.get("name")
        scopes = meta.get("scopes")
        principal_id = meta.get("principal_id")
        if not isinstance(name, str) or not name.strip():
            return None
        if (
            not isinstance(scopes, list)
            or not scopes
            or any(not isinstance(scope, str) or scope not in VALID_SCOPES for scope in scopes)
        ):
            return None
        if not isinstance(principal_id, str) or not secrets.compare_digest(
            principal_id, derive_principal_id(key, token)
        ):
            return None
        return _identity(name.lower(), scopes, installation_id, principal_id)
    return None


def tool_allowed(agent: dict | None, tool: str, args: dict | None = None) -> bool:
    if agent is None or tool not in KNOWN_TOOLS:
        return False
    scopes = set(agent.get("scopes") or [])
    call_args = args or {}
    if not _valid_operation(tool, call_args):
        return False
    if "*" in scopes:
        return True
    if "read" in scopes:
        if tool in READ_TOOLS:
            return True
        if tool == "ren_files" and call_args.get("op") in READ_FILE_OPS:
            return True
        if tool == "ren_live_history" and call_args.get("op", "get") == "get":
            return True
        if tool == "ren_work_policy" and call_args.get("get") is True:
            return True
    if "write" in scopes:
        if tool in WRITE_TOOLS:
            return True
        if tool == "ren_files" and call_args.get("op") == "write":
            return True
        if tool == "ren_live_history" and call_args.get("op") == "clear":
            return True
    if "approve" in scopes and tool in APPROVE_TOOLS:
        return True
    if "admin" in scopes:
        if tool == "ren_work_policy" and call_args.get("get") is False:
            return True
        if tool in ADMIN_TOOLS and tool != "ren_work_policy":
            return True
    return False
