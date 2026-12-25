"""Stdio MCP bridge so other agents can call the running Ren workstation.

Ren itself must already be running (`wren`). When this module runs inside the
Ren server process (the HTTP MCP transport), tool calls run directly against
the live controller — no HTTP self-call. As a standalone stdio process it
forwards tool calls to the loopback API. It does not open its own browser or
microphone.
"""

from __future__ import annotations

import contextvars
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

PROTOCOL = "2024-11-05"
REN_URL = os.environ.get("REN_URL", "http://127.0.0.1:8765").rstrip("/")

# Set per-request by the HTTP MCP transport so tool calls reach the same server
# the client addressed (any port / host / future tunnel scheme). stdio leaves it unset.
request_base_url: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "wren_ren_request_base_url", default=None
)

# Set per-request by the in-process HTTP MCP transport to the live controller.
# When set, dispatch() runs tools directly against the controller and never
# makes an HTTP call to the REST API — so a remote MCP client behind a proxy
# (Cloudflare) cannot break the tools by blocking the self-call. stdio leaves
# it unset and keeps the loopback-HTTP path. The controller is typed Any here
# on purpose: the stdio bridge must not import the controller graph.
local_controller: contextvars.ContextVar[Any | None] = contextvars.ContextVar(
    "wren_local_controller", default=None
)

# Resolved caller identity ({'principal_id','name','scopes','installation_id'}) set
# per request: the HTTP transport resolves the bearer token, stdio resolves through
# establish_stdio_identity(). dispatch() denies every call without one and enforces
# the tool's scope with it -- loopback and a successful self-call are not identity.
current_agent: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "wren_current_agent", default=None
)

# Credential the stdio bridge presents on every forwarded request. Set only by
# establish_stdio_identity(); never logged and never reused as the Orb local lane.
stdio_credential: str | None = None


class StdioTrustError(RuntimeError):
    """The stdio bridge may not run: missing flag or unusable credential."""


# Physical browser mutations. Snapshot and navigate stay immediate; these four
# require a durable AgentWork action approved by a different principal.
MUTATING_BROWSER_OPS = {"click", "type", "move", "scroll"}

TOOLS = [
    {
        "name": "ren_status",
        "description": "Read Ren's mode, dictation state, current paste preview, and last reply.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "ren_converse",
        "description": "Send a conversational turn to Ren and receive the spoken reply. Does not paste.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "ren_dictate",
        "description": "Stage dictated text as a clipboard preview. Does not paste until ren_paste_commit.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "ren_screen_read",
        "description": "Read the phone screen bridge and the workstation's active window.",
        "inputSchema": {
            "type": "object",
            "properties": {"source": {"type": "string", "enum": ["phone", "desktop", "both"]}},
        },
    },
    {
        "name": "ren_paste_preview",
        "description": "Return the text currently waiting for a paste confirmation.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "ren_paste_commit",
        "description": (
            "Paste the current preview into the focused workstation window. confirm true "
            "acknowledges the preview; the paste itself runs only as an AgentWork action "
            "approved by a different principal. Send action_id back to continue it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"confirm": {"type": "boolean"}},
            "required": ["confirm"],
        },
    },
    {
        "name": "ren_browser",
        "description": (
            "Control Ren's owned Chromium. snapshot and navigate run immediately; "
            "click, type, move, and scroll open an AgentWork action that a different "
            "principal must approve before this caller can continue it with action_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["snapshot", "navigate", "click", "type", "move", "scroll"]},
                "url": {"type": "string"},
                "selector": {"type": "string"},
                "text": {"type": "string"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "delta_y": {"type": "number"},
                "confirm": {"type": "boolean"},
                "approval_id": {"type": "string"},
            },
            "required": ["op"],
        },
    },
    {
        "name": "ren_files",
        "description": (
            "List, read, or write files inside WREN_WORKSPACE. A write opens an AgentWork "
            "action that a different principal must approve; continue it with action_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["list", "read", "write"]},
                "path": {"type": "string"},
                "content": {"type": "string"},
                "confirm": {"type": "boolean"},
                "approval_id": {"type": "string"},
            },
            "required": ["op"],
        },
    },
    {
        "name": "ren_set_mode",
        "description": "Set Ren's mode to elevate, agent, or brainstorm.",
        "inputSchema": {
            "type": "object",
            "properties": {"mode": {"type": "string", "enum": ["elevate", "agent", "brainstorm"]}},
            "required": ["mode"],
        },
    },
    {
        "name": "ren_agent_hello",
        "description": "Announce this agent to the registry: name + capabilities. "
        "Call once after initialize so Ren knows who is connected and what they can do.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "capabilities": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["name"],
        },
    },
    {
        "name": "ren_memory_remember",
        "description": "Store a durable fact (key/value/tags). "
        "tags 'correction' feeds the STT spelling glossary.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string"},
                "value": {"type": "string"},
                "tags": {"type": "string"},
            },
            "required": ["key", "value"],
        },
    },
    {
        "name": "ren_memory_recall",
        "description": "Full-text recall over stored facts. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
            "required": ["query"],
        },
    },
    {
        "name": "ren_memory_forget",
        "description": "Delete a stored fact by key.",
        "inputSchema": {
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
        },
    },
    {
        "name": "ren_handoff_create",
        "description": "Queue a task for an agent to claim later. requires lists needed capabilities.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string"},
                "requires": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["task"],
        },
    },
    {
        "name": "ren_handoff_claim",
        "description": "Claim the oldest open handoff your capabilities satisfy.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string"},
                "capabilities": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["agent"],
        },
    },
    {
        "name": "ren_handoff_complete",
        "description": "Report a claimed handoff done (or failed) with its result text.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "result": {"type": "string"},
                "ok": {"type": "boolean"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "ren_handoff_list",
        "description": "List handoffs, optionally filtered by status (open/claimed/done/failed). Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {"status": {"type": "string"}},
        },
    },
    {
        "name": "ren_trace_list",
        "description": "List recent server trace spans (admin scope required). Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Max trace spans to return (1-500, default 50).",
                }
            },
        },
    },
    {
        "name": "ren_secret_list",
        "description": "List sealed secret names and bound origins only (never values). Read-only.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "ren_secret_request",
        "description": (
            "Open a pending approval card requesting that the owner enter a sealed secret "
            "locally on the Orb for a specific origin. Never returns or accepts secret values."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "origin": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["name", "origin"],
        },
    },
    {
        "name": "ren_skill_list",
        "description": "List Ren-local draft and active skills (read-only).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "ren_skill_read",
        "description": "Read a Ren-local SKILL.md (active or draft, read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string"},
                "kind": {"type": "string", "enum": ["active", "draft"]},
            },
            "required": ["slug"],
        },
    },
    {
        "name": "ren_skill_promote",
        "description": (
            "Promote a draft Ren-local skill to active using an independent "
            "approval card (approve scope required)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string"},
                "action_id": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["slug", "action_id"],
        },
    },
    {
        "name": "ren_speak",
        "description": "Speak text aloud on the workstation through Ren's TTS chain — "
        "remote agents borrow his voice.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "ren_live_context",
        "description": (
            "Capture a live snapshot of current workspace files, open desktop app interfaces, "
            "the active window, and an optional PNG screenshot (returned as an MCP image block)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_screenshot": {
                    "type": "boolean",
                    "description": "If true, capture and attach a PNG screenshot of the desktop.",
                },
                "include_files": {"type": "boolean"},
                "include_windows": {"type": "boolean"},
                "file_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional specific workspace file paths to inspect.",
                },
            },
        },
    },
    {
        "name": "ren_live_converse",
        "description": (
            "Run a live conversation turn with Ren grounded in current workspace files, "
            "desktop app interfaces, and optional screen capture; shares history with the user."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Message or question for Ren."},
                "role": {"type": "string", "enum": ["user", "agent"]},
                "include_screenshot": {"type": "boolean"},
                "include_files": {"type": "boolean"},
                "include_windows": {"type": "boolean"},
                "file_paths": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["text"],
        },
    },
    {
        "name": "ren_live_history",
        "description": "Read or clear the shared live conversation history between user, Ren, and MCP.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["get", "clear"]},
                "limit": {"type": "integer"},
            },
        },
    },
    {
        "name": "ren_work_begin",
        "description": (
            "Open (or resume) a durable agent work session. Returns a session_id "
            "you carry on later tool calls for continuity and ledger receipts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "context": {"type": "object"},
            },
        },
    },
    {
        "name": "ren_work_actions",
        "description": "List durable actions for a session, optionally filtered by status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "status": {
                    "type": "string",
                    "enum": [
                        "queued", "running", "awaiting_approval", "approved", "executing",
                        "completed", "cancelled", "failed", "denied", "expired",
                        "uncertain", "interrupted",
                    ],
                },
                "limit": {"type": "integer"},
            },
        },
    },
    {
        "name": "ren_work_status",
        "description": "Inspect one action: status, progress, receipt, and verified outcome.",
        "inputSchema": {
            "type": "object",
            "properties": {"action_id": {"type": "string"}},
            "required": ["action_id"],
        },
    },
    {
        "name": "ren_work_cancel",
        "description": "Request cancellation of a running action.",
        "inputSchema": {
            "type": "object",
            "properties": {"action_id": {"type": "string"}},
            "required": ["action_id"],
        },
    },
    {
        "name": "ren_work_poll",
        "description": "Pull events (progress, actions, approvals) since an event id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "after_id": {"type": "integer"},
                "topics": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "ren_work_approvals",
        "description": "List pending async approvals awaiting resolve (user or agent).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "ren_work_resolve",
        "description": (
            "Approve or deny a pending action. The approver must be a different "
            "principal than the requester and needs approve or * scope."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action_id": {"type": "string"},
                "approved": {"type": "boolean"},
                "reason": {"type": "string"},
            },
            "required": ["action_id", "approved"],
        },
    },
    {
        "name": "ren_approval_revise",
        "description": (
            "Revise a pending approval card with updated args (approve scope required). "
            "Creates a new approval version and marks the old digest superseded."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action_id": {"type": "string"},
                "revised_args": {"type": "object"},
                "approve": {"type": "boolean"},
                "reason": {"type": "string"},
                "expected_digest": {"type": "string"},
            },
            "required": ["action_id", "revised_args"],
        },
    },
    {
        "name": "ren_work_policy",
        "description": "Get or set this principal's own policy (rate quotas, write allow).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "get": {"type": "boolean"},
                "quota_per_min": {"type": "number"},
                "quota_per_day": {"type": "number"},
                "write_allowed": {"type": "boolean"},
            },
        },
    },
    {
        "name": "ren_work_route",
        "description": "Route a task to the best online agent by required capabilities.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string"},
                "requires": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["task"],
        },
    },
    {
        "name": "ren_visual_query",
        "description": "Semantic grounding: map a text query to on-screen/browser elements by label.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
]


class MCPError(RuntimeError):
    pass


# The durable lane always speaks the same continuation vocabulary: a caller that is
# handed an action must be able to send that action back with the same arguments.
_CONTINUATION_PROPS = {
    "work": {
        "type": "boolean",
        "description": "Request the durable AgentWork lane. Physical mutations always use it.",
    },
    "action_id": {
        "type": "string",
        "description": "AgentWork action to continue after an independent approval.",
    },
    "session_id": {"type": "string", "description": "AgentWork session that owns the action."},
}
DURABLE_LANE_TOOLS = frozenset(
    {
        "ren_paste_commit",
        "ren_browser",
        "ren_files",
        "ren_work_begin",
        "ren_work_actions",
        "ren_work_status",
        "ren_work_cancel",
        "ren_work_poll",
        "ren_work_approvals",
        "ren_work_resolve",
        "ren_approval_revise",
        "ren_work_policy",
    }
)


def _close_tool_schemas(tools: list[dict]) -> None:
    """Every declared schema is closed, so a caller cannot smuggle a new argument."""
    for tool in tools:
        schema = tool["inputSchema"]
        schema["additionalProperties"] = False
        if tool["name"] in DURABLE_LANE_TOOLS:
            schema.setdefault("properties", {}).update(_CONTINUATION_PROPS)


_close_tool_schemas(TOOLS)



def _principal() -> dict:
    """The resolved caller identity. Nothing in the durable lane runs without it."""
    agent = current_agent.get()
    if not isinstance(agent, dict) or not agent.get("principal_id"):
        raise MCPError("unauthenticated principal denied tool call")
    return agent


def _raw_request(
    method: str, url: str, *, data: bytes | None = None, headers: dict | None = None, timeout: float = 30
) -> dict:
    request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise MCPError(f"{method} {url} failed ({exc.code}): {detail[:400]}") from exc
    except urllib.error.URLError as exc:
        raise MCPError(
            f"Ren is not reachable at {REN_URL}. Start it with ./run_ren.sh. {exc.reason}"
        ) from exc


def _request(method: str, path: str, payload: dict | None = None, timeout: float = 30) -> dict:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    base = (request_base_url.get() or REN_URL).rstrip("/")
    headers = {"content-type": "application/json", "accept": "application/json"}
    if stdio_credential:
        headers["authorization"] = f"Bearer {stdio_credential}"
    return _raw_request(method, base + path, data=data, headers=headers, timeout=timeout)


def establish_stdio_identity(*, trusted_local: bool) -> dict:
    """Resolve the stdio bridge's principal against the running Ren, or refuse to start.

    Loopback is not identity: the operator must pass --trusted-local *and* supply a
    credential in WREN_STDIO_TOKEN that the workstation itself accepts. The credential
    is never logged and never buys the Orb's local-operator lane.
    """
    global stdio_credential
    if not trusted_local:
        raise StdioTrustError("stdio bridge requires --trusted-local; loopback alone grants no identity")
    token = os.environ.get("WREN_STDIO_TOKEN", "").strip()
    if not token:
        raise StdioTrustError("stdio bridge requires a credential in WREN_STDIO_TOKEN")
    stdio_credential = token
    try:
        principal = _request("GET", "/api/whoami")
    except MCPError as exc:
        stdio_credential = None
        raise StdioTrustError(f"stdio authorization failed: {str(exc)[:180]}") from exc
    if not isinstance(principal, dict) or not principal.get("principal_id"):
        stdio_credential = None
        raise StdioTrustError("stdio authorization failed: workstation returned no principal")
    if not principal.get("installation_id"):
        stdio_credential = None
        raise StdioTrustError(
            "stdio authorization failed: workstation returned no installation binding"
        )
    agent = {
        "principal_id": str(principal["principal_id"]),
        "name": str(principal.get("name") or "stdio"),
        "scopes": [str(scope) for scope in principal.get("scopes") or []],
        "installation_id": str(principal["installation_id"]),
    }
    current_agent.set(agent)
    return agent


def _live_snapshotter(controller: Any):
    snap = getattr(controller, "live_snapshotter", None)
    if snap is None:
        raise MCPError("live context is not ready: Ren serves it from the Orb app")
    return snap


def _live_engine(controller: Any):
    engine = getattr(controller, "live_engine", None)
    if engine is None:
        raise MCPError("live context is not ready: Ren serves it from the Orb app")
    return engine


def _handle_live_context_local(controller: Any, args: dict) -> dict:
    """Handle ren_live_context against the controller's one snapshotter."""
    return _live_snapshotter(controller).capture(
        include_files=bool(args.get("include_files", True)),
        include_windows=bool(args.get("include_windows", True)),
        include_screenshot=bool(args.get("include_screenshot", False)),
        file_paths=args.get("file_paths") or None,
    )


def _handle_live_converse_local(controller: Any, args: dict) -> dict:
    """Handle ren_live_converse against the controller's one live engine."""
    return _live_engine(controller).converse(
        args.get("text", ""),
        role=args.get("role", "user"),
        include_screenshot=bool(args.get("include_screenshot", False)),
        include_files=bool(args.get("include_files", True)),
        include_windows=bool(args.get("include_windows", True)),
        file_paths=args.get("file_paths") or None,
    )


def _handle_live_history_local(controller: Any, args: dict) -> dict:
    """Handle ren_live_history against the controller's one live engine."""
    engine = _live_engine(controller)
    if args.get("op", "get") == "clear":
        return engine.clear_history()
    return {"turns": engine.get_history(limit=int(args.get("limit", 30)))}


def _run_execute(
    controller: Any,
    name: str,
    args: dict,
    fn,
    *,
    require_approval: bool = False,
    verify_fn=None,
    write: bool = False,
    expected_postcondition: dict | None = None,
) -> dict:
    """Route a mutating tool through the AgentWorkspace ledger + approval bridge."""
    ws, session_id, principal = _agentwork_session(controller, args)
    return ws.execute(
        session_id,
        principal,
        name,
        args,
        fn,
        require_approval=require_approval,
        expected_postcondition=expected_postcondition,
        verify_fn=verify_fn,
        write=write,
    )


def _continuation(controller: Any, name: str, args: dict, action_id: str, fn, verify_fn) -> dict:
    """Resume a durable action this caller owns that an independent principal approved."""
    ws = controller.agentwork
    principal = _principal()
    action = ws.ledger.get_action(action_id, principal)
    session_id = (args.get("session_id") or "").strip() or action["session_id"]
    ws.ledger.get_session(session_id, principal)
    return ws.execute_after_approval(
        action_id,
        fn,
        verify_fn,
        principal=principal,
        tool=name,
        args=args,
        session_id=session_id,
    )


def _agentwork_session(controller: Any, args: dict) -> tuple:
    """Resolve (workspace, session_id, principal) for the durable work lane."""
    principal = _principal()
    ws = controller.agentwork
    session_id = (args.get("session_id") or "").strip() or uuid.uuid4().hex
    context = args.get("context") if isinstance(args.get("context"), dict) else None
    sess = ws.begin(session_id, principal, context)
    return ws, sess["session_id"], principal


def _handle_work_begin(controller: Any, args: dict) -> dict:
    _, session_id, principal = _agentwork_session(controller, args)
    sess = controller.agentwork.ledger.get_session(session_id, principal)
    return {
        "type": "session_ready",
        "session_id": session_id,
        "agent": sess["agent"],
        "created": sess["created"],
    }


def _read_scope(controller: Any, args: dict) -> tuple[str | None, dict]:
    """Principal for a ledger read; a named session must belong to it, an unnamed read stays unfiltered."""
    principal = _principal()
    session_id = (args.get("session_id") or "").strip() or None
    if session_id:
        controller.agentwork.ledger.get_session(session_id, principal)
    return session_id, principal


def _handle_work_actions(controller: Any, args: dict) -> dict:
    session_id, principal = _read_scope(controller, args)
    actions = controller.agentwork.ledger.list_actions(
        principal, session_id=session_id, status=args.get("status"), limit=args.get("limit", 50)
    )
    return {"type": "agentwork_actions", "session_id": session_id, "count": len(actions), "actions": actions}


def _handle_work_status(controller: Any, args: dict) -> dict:
    return controller.agentwork.ledger.get_action(args["action_id"], _principal())


def _handle_work_cancel(controller: Any, args: dict) -> dict:
    return controller.agentwork.ledger.request_cancel(args["action_id"], _principal())


def _handle_work_poll(controller: Any, args: dict) -> dict:
    session_id, principal = _read_scope(controller, args)
    events = controller.agentwork.ledger.poll_events(
        principal, session_id=session_id, after_id=args.get("after_id", 0), topics=args.get("topics")
    )
    return {"type": "agentwork_events", "session_id": session_id, "events": events}


def _handle_work_approvals(controller: Any, args: dict) -> dict:
    pending = controller.agentwork.bridge.list_pending(_principal())
    return {"type": "pending_approvals", "count": len(pending), "approvals": pending}


def _handle_work_resolve(controller: Any, args: dict) -> dict:
    return controller.agentwork.bridge.resolve(
        args["action_id"], bool(args["approved"]), _principal(), reason=args.get("reason")
    )


def _handle_approval_revise(controller: Any, args: dict) -> dict:
    from wren.core.audit_md import append_audit_entry

    principal = _principal()
    out = controller.agentwork.bridge.revise(
        args["action_id"],
        args["revised_args"],
        principal,
        approve=bool(args.get("approve", False)),
        reason=args.get("reason"),
        expected_digest=args.get("expected_digest"),
    )
    append_audit_entry(
        "approval.revise",
        principal_id=principal.get("principal_id") or "anonymous",
        actor_name=principal.get("name") or "approver",
        summary=(
            f"action_id={args['action_id']} "
            f"ver={out.get('approval_version')} status={out.get('status')}"
        ),
    )
    return out


def _handle_work_policy(controller: Any, args: dict) -> dict:
    principal = _principal()
    if args.get("get"):
        return controller.agentwork.ledger.get_policy(principal)
    changes = {
        key: args[key]
        for key in ("quota_per_min", "quota_per_day", "write_allowed")
        if args.get(key) is not None
    }
    return controller.agentwork.ledger.set_policy(principal, **changes)


def _handle_work_route(controller: Any, args: dict) -> dict:
    candidates = controller.agentwork.router.route(args.get("task", ""), args.get("requires"))
    return {"type": "route_result", "task": args.get("task"), "candidates": candidates}


def _handle_visual_query(controller: Any, args: dict) -> dict:
    snap = getattr(controller, "live_snapshotter", None)
    live_text = ""
    if snap is not None:
        try:
            cap = snap.capture(include_files=True, include_windows=True, include_screenshot=False)
            live_text = "\n".join(f.get("content", "") for f in cap.get("files", [])[:4])
        except Exception:
            live_text = ""
    hits = controller.agentwork.grounding.visual_query(args.get("query", ""), live_text)
    return {"type": "visual_query_result", "query": args.get("query"), "hits": hits}


def _trusted_capabilities(agent: dict, memory: Any) -> list[str]:
    """Derive capabilities from authenticated token metadata and principal registry only."""
    caps: set[str] = set()
    token_caps = agent.get("capabilities")
    if isinstance(token_caps, list):
        caps.update(str(c) for c in token_caps if isinstance(c, str))
    pid = agent.get("principal_id") or ""
    if pid and hasattr(memory, "capabilities_for_principal"):
        caps.update(memory.capabilities_for_principal(pid))
    return sorted(caps)


def _record_mcp_span(
    controller: Any,
    tool_name: str,
    status: str,
    duration_ms: float,
    error_type: str | None = None,
) -> None:
    """Emit one server-side MCP tool span without logging arguments or raw exceptions."""
    from wren.wave3.telemetry import TaskTelemetry, default_traces_path

    telemetry = getattr(controller, "telemetry", None)
    if telemetry is None:
        telemetry = TaskTelemetry(audit_log_path=default_traces_path())
    agent = current_agent.get() or {}
    telemetry.record_span(
        "mcp.tool",
        {
            "tool": tool_name,
            "principal_id": agent.get("principal_id") or "anonymous",
        },
        status=status,
        duration_ms=duration_ms,
        error=error_type,
    )


def _dispatch_local(controller: Any, name: str, args: dict) -> dict:
    """Run a tool directly against the live controller, without any HTTP call.

    This is the path the in-process HTTP MCP transport uses. Every branch
    mirrors the REST route handler in ``wren.ui.orb_preview`` for the same
    operation (same controller call, same result shape, same confirm gates),
    so the tool contract is identical whether the caller reaches Ren over
    stdio (loopback HTTP) or over MCP-HTTP (direct). Controller failures
    surface as MCPError, exactly like an HTTP 400 from the REST route.
    """
    import time

    t0 = time.monotonic()
    span_status = "ok"
    span_error: str | None = None
    try:
        if name == "ren_trace_list":
            from wren.wave3.telemetry import default_traces_path, read_traces

            tel = getattr(controller, "telemetry", None)
            trace_path = getattr(tel, "audit_log_path", None) or default_traces_path()
            return {"traces": read_traces(path=trace_path, limit=int(args.get("limit") or 50))}
        if name == "ren_secret_list":
            from wren.core.secrets import SealedSecretStore

            return {"secrets": SealedSecretStore().list_secrets()}
        if name == "ren_skill_list":
            from wren.skills.proposals import SkillProposalStore

            return {"skills": SkillProposalStore().list_skills()}
        if name == "ren_skill_read":
            from wren.skills.proposals import SkillProposalStore

            return SkillProposalStore().read_skill(
                args.get("slug", ""), kind=args.get("kind") or "active"
            )
        if name == "ren_skill_promote":
            from wren.skills.proposals import SkillProposalStore

            principal = _principal()
            return SkillProposalStore().promote_with_approval(
                args["slug"],
                args["action_id"],
                principal,
                controller.agentwork,
                reason=args.get("reason"),
            )
        if name == "ren_secret_request":
            from wren.core.audit_md import append_audit_entry
            from wren.core.secrets import normalize_origin, validate_secret_name

            clean_name = validate_secret_name(args.get("name", ""))
            clean_origin = normalize_origin(args.get("origin", ""))
            reason = str(args.get("reason") or "")[:200]
            ws, session_id, principal = _agentwork_session(controller, args)
            action, _created = ws.ledger.reserve_action(
                session_id,
                principal,
                "ren_secret_request",
                {"name": clean_name, "origin": clean_origin, "reason": reason},
            )
            approval = ws.bridge.open(
                action["id"],
                expected_postcondition={
                    "type": "local_orb_secret_entry",
                    "name": clean_name,
                    "origin": clean_origin,
                },
            )
            append_audit_entry(
                "secret.request",
                principal_id=principal.get("principal_id") or "anonymous",
                actor_name=principal.get("name") or "agent",
                summary=f"name={clean_name} origin={clean_origin}",
            )
            return {
                "type": "secret_request_pending",
                "action_id": action["id"],
                "approval_id": approval.get("approval_id") or action["id"],
                "session_id": session_id,
                "name": clean_name,
                "origin": clean_origin,
                "requires_local_orb_entry": True,
            }
        if name == "ren_status":
            # mcp_http_mounted is True by construction: this path only runs
            # when the MCP HTTP transport is active.
            return controller.status_dict(True)
        if name == "ren_converse":
            # REST defaults: src="orb", speak=False — the MCP call sends text only.
            reply = controller.converse(args.get("text", ""), source="orb")
            return {"type": "assistant_message", "text": reply, "requires_confirm": True}
        if name == "ren_dictate":
            draft = controller.accept_dictation(args.get("text", ""), source="mcp")
            return {
                "type": "paste_preview",
                "requires_confirm": True,
                "raw": args.get("text", ""),
                "status": "draft_ready",
                "revision": draft.revision,
                "text": draft.text,
            }
        if name == "ren_screen_read":
            source = args.get("source") or "both"
            out: dict = {"source": source}
            if source in {"phone", "both"}:
                out["phone"] = controller.phone_screen
            if source in {"desktop", "both"}:
                ctx = controller.get_screen_context(capture_screenshot=False)
                out["desktop"] = {
                    "app_name": ctx.app_name,
                    "window_title": ctx.window_title,
                    "window_id": ctx.window_id,
                    "is_browser": ctx.is_browser,
                    "is_editor": ctx.is_editor,
                    "is_terminal": ctx.is_terminal,
                    "timestamp": ctx.timestamp,
                }
            return out
        if name == "ren_paste_preview":
            return controller.paste_preview()
        if name == "ren_paste_commit":
            if args.get("confirm") is not True:
                raise MCPError("ren_paste_commit requires confirm true after the clipboard preview")

            def _paste():
                receipt = controller.paste_current_draft()
                return {"status": "pasted", "outcome": receipt.outcome, "evidence": receipt.evidence}

            def verify():
                return controller.agentwork.verify.paste_receipt()

            action_id = args.get("action_id") or args.get("approval_id")
            if action_id:
                return _continuation(controller, name, args, str(action_id), _paste, verify)
            # confirm is the caller acknowledging the preview, never authority: an
            # MCP paste runs only after a different principal approves the action.
            return _run_execute(
                controller, name, args, _paste,
                require_approval=True, verify_fn=verify, write=True,
                expected_postcondition={"type": "paste_receipt"},
            )
        if name == "ren_browser":
            op = args.get("op")
            mutating = op in MUTATING_BROWSER_OPS
            if op not in {"snapshot", "navigate"} | MUTATING_BROWSER_OPS:
                raise MCPError("ren_browser op must be snapshot, navigate, click, type, move, or scroll")
            if not mutating:
                return controller.browser.act(
                    op,
                    url=args.get("url"),
                    selector=args.get("selector"),
                    text=args.get("text"),
                    x=args.get("x"),
                    y=args.get("y"),
                    delta_y=args.get("delta_y"),
                )

            def _browser():
                return controller.browser.act(
                    op,
                    confirm=True,
                    url=args.get("url"),
                    selector=args.get("selector"),
                    text=args.get("text"),
                    x=args.get("x"),
                    y=args.get("y"),
                    delta_y=args.get("delta_y"),
                )

            def verify():
                return controller.agentwork.verify.browser_state()

            # A provider-local browser proposal is not a durable approval, so an
            # MCP caller can never commit one; mutations open an AgentWork action.
            action_id = args.get("action_id") or args.get("approval_id")
            if action_id:
                return _continuation(controller, name, args, str(action_id), _browser, verify)
            return _run_execute(
                controller, name, args, _browser,
                require_approval=True, verify_fn=verify, write=True,
                expected_postcondition={"type": "browser_state", "op": op},
            )
        if name == "ren_files":
            op = args.get("op")
            if op == "list":
                return controller.workspace.list_dir(args.get("path") or ".")
            if op == "read":
                return controller.workspace.read(args.get("path", ""))
            if op != "write":
                raise MCPError("ren_files op must be list, read, or write")

            def _write():
                return controller.workspace.write(
                    args.get("path", ""), args.get("content", ""), confirm=True
                )

            def verify():
                return controller.agentwork.verify.file_written(
                    args.get("path", ""), args.get("content")
                )

            # A workspace preview id is a local capability, never remote authority:
            # an MCP write runs only after a different principal approves the action.
            action_id = args.get("action_id") or args.get("approval_id")
            if action_id:
                return _continuation(controller, name, args, str(action_id), _write, verify)
            return _run_execute(
                controller, name, args, _write,
                require_approval=True, verify_fn=verify, write=True,
                expected_postcondition={"type": "file_written", "path": args.get("path")},
            )
        if name == "ren_set_mode":
            new_mode = controller.set_mode(args.get("mode", "elevate"))
            return {"status": "ok", "mode": new_mode}
        if name == "ren_agent_hello":
            agent = current_agent.get() or {}
            return controller.memory.upsert_agent(
                args.get("name") or agent.get("name", "agent"),
                args.get("capabilities"),
                principal_id=agent.get("principal_id"),
            )
        if name == "ren_memory_remember":
            return controller.memory.remember(
                args.get("key", ""), args.get("value", ""), args.get("tags", "")
            )
        if name == "ren_memory_recall":
            return {"facts": controller.memory.recall(args.get("query", ""), int(args.get("limit") or 5))}
        if name == "ren_memory_forget":
            return {"forgotten": controller.memory.forget(args.get("key", ""))}
        if name == "ren_handoff_create":
            from wren.core.audit_md import append_audit_entry

            agent = current_agent.get() or {}
            actor = agent.get("name", "mcp")
            pid = agent.get("principal_id")
            created = controller.memory.create_handoff(
                args.get("task", ""),
                args.get("requires"),
                created_by=actor,
                creator_principal=pid,
            )
            append_audit_entry(
                "handoff.create",
                principal_id=created.get("creator_principal") or pid or "anonymous",
                actor_name=actor,
                summary=f"id={created.get('id')} task={args.get('task', '')}",
            )
            return created
        if name == "ren_handoff_claim":
            from wren.core.audit_md import append_audit_entry

            agent = current_agent.get() or {}
            actor = agent.get("name", "agent")
            pid = agent.get("principal_id")
            caps = _trusted_capabilities(agent, controller.memory)
            claimed = controller.memory.claim_handoff(
                actor, caps, claimant_principal=pid
            )
            if claimed:
                append_audit_entry(
                    "handoff.claim",
                    principal_id=claimed.get("claimant_principal") or pid or "anonymous",
                    actor_name=actor,
                    summary=f"id={claimed.get('id')} task={claimed.get('task', '')}",
                )
            return claimed or {"status": "no_open_handoffs"}
        if name == "ren_handoff_complete":
            from wren.core.audit_md import append_audit_entry

            agent = current_agent.get() or {}
            actor = agent.get("name", "agent")
            pid = agent.get("principal_id")
            hid = int(args.get("id") or 0)
            result_text = args.get("result", "")
            ok = bool(args.get("ok", True))
            done = controller.memory.complete_handoff(
                hid, result_text, ok, claimant_principal=pid
            )
            append_audit_entry(
                "handoff.complete",
                principal_id=pid or "anonymous",
                actor_name=actor,
                summary=f"id={hid} status={done.get('status')} result={result_text}",
            )
            return done
        if name == "ren_handoff_list":
            agent = current_agent.get()
            return {"handoffs": controller.memory.list_handoffs(args.get("status"), principal=agent)}
        if name == "ren_speak":
            text = (args.get("text") or "").strip()
            if not text:
                raise MCPError("ren_speak requires text")
            controller.speak_async(text)
            return {"status": "speaking", "chars": len(text)}
        if name == "ren_live_context":
            return _handle_live_context_local(controller, args)
        if name == "ren_live_converse":
            return _handle_live_converse_local(controller, args)
        if name == "ren_live_history":
            return _handle_live_history_local(controller, args)
        if name == "ren_work_begin":
            return _handle_work_begin(controller, args)
        if name == "ren_work_actions":
            return _handle_work_actions(controller, args)
        if name == "ren_work_status":
            return _handle_work_status(controller, args)
        if name == "ren_work_cancel":
            return _handle_work_cancel(controller, args)
        if name == "ren_work_poll":
            return _handle_work_poll(controller, args)
        if name == "ren_work_approvals":
            return _handle_work_approvals(controller, args)
        if name == "ren_work_resolve":
            return _handle_work_resolve(controller, args)
        if name == "ren_approval_revise":
            return _handle_approval_revise(controller, args)
        if name == "ren_work_policy":
            return _handle_work_policy(controller, args)
        if name == "ren_work_route":
            return _handle_work_route(controller, args)
        if name == "ren_visual_query":
            return _handle_visual_query(controller, args)
        raise MCPError(f"Unknown tool {name}")
    except MCPError as exc:
        span_status = "error"
        span_error = type(exc).__name__
        raise
    except Exception as exc:
        span_status = "error"
        span_error = type(exc).__name__
        raise MCPError(str(exc)) from exc
    finally:
        _record_mcp_span(
            controller,
            name,
            span_status,
            round((time.monotonic() - t0) * 1000.0, 3),
            error_type=span_error,
        )


def dispatch(name: str, args: dict) -> dict:
    # Every tool call carries a resolved principal: the HTTP transport resolves the
    # bearer token, stdio resolves through establish_stdio_identity(). No principal,
    # no tool — loopback and a successful self-call are not identity.
    from wren.core.auth import tool_allowed

    agent = current_agent.get()
    if agent is None:
        raise MCPError(f"unauthenticated principal denied tool {name}")
    if not tool_allowed(agent, name, args):
        raise MCPError(f"agent '{agent.get('name')}' scope denied tool {name}")
    # In-process MCP transport: run the tool directly against the live
    # controller. No HTTP call to the REST API, so a proxy (Cloudflare) can
    # never block the tools by banning the self-call.
    controller = local_controller.get()
    if controller is not None:
        return _dispatch_local(controller, name, args)
    # Standalone stdio bridge: separate process, so the loopback HTTP API is
    # the only way to reach the running Ren.
    if name == "ren_status":
        return _request("GET", "/api/status")
    if name == "ren_converse":
        return _request("POST", "/api/converse", {"text": args.get("text", "")})
    if name == "ren_dictate":
        return _request("POST", "/api/dictate", {"text": args.get("text", ""), "source": "mcp"})
    if name == "ren_screen_read":
        source = args.get("source") or "both"
        out: dict = {"source": source}
        if source in {"phone", "both"}:
            out["phone"] = _request("GET", "/api/screen/phone")
        if source in {"desktop", "both"}:
            out["desktop"] = _request("GET", "/api/screen/active")
        return out
    if name == "ren_paste_preview":
        return _request("GET", "/api/paste/preview")
    if name == "ren_paste_commit":
        if args.get("confirm") is not True:
            raise MCPError("ren_paste_commit requires confirm true after the clipboard preview")
        return _request("POST", "/api/paste", {})
    if name == "ren_browser":
        return _request("POST", "/api/browser/act", args)
    if name == "ren_files":
        op = args.get("op")
        if op == "list":
            path = urllib.parse.quote(args.get("path") or ".")
            return _request("GET", f"/api/workspace/list?path={path}")
        if op == "read":
            return _request("POST", "/api/workspace/read", {"path": args.get("path", "")})
        if op == "write":
            return _request(
                "POST",
                "/api/workspace/write",
                {
                    "path": args.get("path", ""),
                    "content": args.get("content", ""),
                    "confirm": bool(args.get("confirm")),
                    "approval_id": args.get("approval_id"),
                },
            )
        raise MCPError("ren_files op must be list, read, or write")
    if name == "ren_set_mode":
        return _request("POST", "/api/mode", {"mode": args.get("mode", "elevate")})
    if name == "ren_agent_hello":
        return _request("POST", "/api/agents/hello", args)
    if name == "ren_memory_remember":
        return _request("POST", "/api/memory/remember", args)
    if name == "ren_memory_recall":
        return _request(
            "GET",
            "/api/memory/recall?query=" + urllib.parse.quote(args.get("query", ""))
            + f"&limit={int(args.get('limit') or 5)}",
        )
    if name == "ren_memory_forget":
        return _request("POST", "/api/memory/forget", {"key": args.get("key", "")})
    if name == "ren_handoff_create":
        return _request("POST", "/api/handoffs", args)
    if name == "ren_handoff_claim":
        return _request("POST", "/api/handoffs/claim", args)
    if name == "ren_handoff_complete":
        return _request("POST", f"/api/handoffs/{int(args.get('id') or 0)}/complete", args)
    if name == "ren_handoff_list":
        qs = f"?status={args['status']}" if args.get("status") else ""
        return _request("GET", f"/api/handoffs{qs}")
    if name == "ren_trace_list":
        limit = max(1, min(500, int(args.get("limit") or 50)))
        return _request("GET", f"/api/traces?limit={limit}")
    if name == "ren_secret_list":
        return _request("GET", "/api/secrets")
    if name == "ren_secret_request":
        return _request(
            "POST",
            "/api/secrets/request",
            {
                "name": args.get("name", ""),
                "origin": args.get("origin", ""),
                "reason": args.get("reason", ""),
            },
        )
    if name == "ren_approval_revise":
        return _request(
            "POST",
            f"/api/approvals/{args['action_id']}/revise",
            {
                "revised_args": args["revised_args"],
                "approve": bool(args.get("approve", False)),
                "reason": args.get("reason"),
                "expected_digest": args.get("expected_digest"),
            },
        )
    if name == "ren_speak":
        return _request("POST", "/api/speak", {"text": args.get("text", "")})
    if name == "ren_live_context":
        params = urllib.parse.urlencode(
            {
                "include_screenshot": str(bool(args.get("include_screenshot", False))).lower(),
                "include_files": str(bool(args.get("include_files", True))).lower(),
                "include_windows": str(bool(args.get("include_windows", True))).lower(),
                "files": ",".join(args.get("file_paths") or []),
            }
        )
        return _request("GET", f"/api/live/context?{params}")
    if name == "ren_live_converse":
        return _request(
            "POST",
            "/api/live/converse",
            {
                "text": args.get("text", ""),
                "role": args.get("role", "user"),
                "include_screenshot": bool(args.get("include_screenshot", False)),
                "include_files": bool(args.get("include_files", True)),
                "include_windows": bool(args.get("include_windows", True)),
                "file_paths": args.get("file_paths") or [],
            },
        )
    if name == "ren_live_history":
        if args.get("op", "get") == "clear":
            return _request("DELETE", "/api/live/history")
        return _request("GET", f"/api/live/history?limit={int(args.get('limit', 30))}")
    if name.startswith("ren_work_") or name == "ren_visual_query":
        raise MCPError(
            f"{name} requires the live HTTP MCP transport (in-process controller); "
            "stdio bridge has no controller to drive the agent-work ledger."
        )
    raise MCPError(f"Unknown tool {name}")


def handle(message: dict) -> dict | None:
    method = message.get("method")
    msg_id = message.get("id")
    if method and method.startswith("notifications/"):
        return None
    if msg_id is None and method:
        return None

    def ok(result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def fail(text: str) -> dict:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32000, "message": text}}

    if method == "initialize":
        return ok(
            {
                "protocolVersion": PROTOCOL,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "ren", "version": "0.1.0a3"},
            }
        )
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        params = message.get("params") or {}
        try:
            result = dispatch(params.get("name", ""), params.get("arguments") or {})
            return ok(
                {"content": _format_tool_content(result), "isError": False}
            )
        except MCPError as exc:
            return ok({"content": [{"type": "text", "text": str(exc)}], "isError": True})
    if method is None and msg_id is not None:
        return fail("Missing method")
    return fail(f"Unsupported method {method}")


def _format_tool_content(result: dict) -> list[dict]:
    """Build MCP content blocks, separating any PNG screenshot into a native image block."""
    payload = dict(result)
    screenshot_b64 = payload.pop("screenshot_b64", "")
    blocks: list[dict] = [{"type": "text", "text": json.dumps(payload)}]
    if screenshot_b64:
        blocks.append({"type": "image", "data": screenshot_b64, "mimeType": "image/png"})
    return blocks


def main(argv: list[str] | None = None) -> None:
    import argparse

    parser = argparse.ArgumentParser(prog="ren-mcp", description="Ren MCP stdio bridge")
    parser.add_argument(
        "--trusted-local",
        action="store_true",
        help="assert this bridge runs on the workstation that owns Ren; required with WREN_STDIO_TOKEN",
    )
    args = parser.parse_args(argv)
    try:
        establish_stdio_identity(trusted_local=args.trusted_local)
    except StdioTrustError as exc:
        print(f"ren-mcp: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw)
        except json.JSONDecodeError:
            continue
        response = handle(message)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
