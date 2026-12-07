"""Durable authority, approvals, recovery, and work-through coordination."""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from wren.agentwork import (
    ActionNotFound,
    AgentWorkError,
    AgentWorkLedger,
    AgentWorkspace,
    ApprovalBridge,
    LimitExceeded,
    Router,
)
from wren.core.canonical import canonical_json


def _principal(name: str, scopes: list[str] | None = None) -> dict:
    return {
        "principal_id": hashlib.sha256(f"principal:{name}".encode()).hexdigest(),
        "name": name,
        "scopes": scopes or ["*"],
        "installation_id": hashlib.sha256(f"installation:{name}".encode()).hexdigest()[:32],
    }


def _ledger(tmp_path: Path, clock=None) -> AgentWorkLedger:
    kwargs = {"clock": clock} if clock is not None else {}
    return AgentWorkLedger(str(tmp_path / "agentwork.db"), **kwargs)


def _approved_action(ws, session_id, principal, tool, args, approver=None):
    action, _ = ws.ledger.reserve_action(session_id, principal, tool, args)
    ws.bridge.open(action["id"], expected_postcondition={"verified": True})
    ws.bridge.resolve(action["id"], True, approver or _principal("approver"))
    return action


def test_jcs_sorts_object_keys_by_utf16_units():
    value = {"\uffff": "bmp", "\U0001f600": "supplementary", "a": "ascii"}
    assert canonical_json(value) == '{"a":"ascii","\U0001f600":"supplementary","\uffff":"bmp"}'


def test_jcs_uses_minimal_string_escaping_and_no_ascii_encoding():
    value = {"text": 'quote" slash/ backslash\\ line\n tab\t null\x00 café'}
    assert canonical_json(value) == (
        '{"text":"quote\\" slash/ backslash\\\\ line\\n tab\\t null\\u0000 café"}'
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0.0, "0"),
        (-0.0, "0"),
        (5e-324, "5e-324"),
        (-5e-324, "-5e-324"),
        (1.7976931348623157e308, "1.7976931348623157e+308"),
        (-1.7976931348623157e308, "-1.7976931348623157e+308"),
        (9007199254740992, "9007199254740992"),
        (9007199254740993, "9007199254740992"),
        (9.999999999999997e22, "9.999999999999997e+22"),
        (1e23, "1e+23"),
        (1.0000000000000001e23, "1.0000000000000001e+23"),
        (999999999999999700000, "999999999999999700000"),
        (999999999999999900000, "999999999999999900000"),
        (1e20, "100000000000000000000"),
        (1e21, "1e+21"),
        (9.999999999999997e-7, "9.999999999999997e-7"),
        (1e-6, "0.000001"),
        (333333333.3333332, "333333333.3333332"),
        (333333333.33333325, "333333333.33333325"),
        (333333333.3333333, "333333333.3333333"),
        (333333333.3333334, "333333333.3333334"),
        (333333333.33333343, "333333333.33333343"),
        (-0.0000033333333333333333, "-0.0000033333333333333333"),
        (1424953923781206.2, "1424953923781206.2"),
    ],
)
def test_jcs_ecmascript_number_vectors(value, expected):
    assert canonical_json(value) == expected


def test_jcs_preserves_json_types_and_rejects_non_finite_numbers():
    assert canonical_json({"a": [True, False, None, 1, 1.5]}) == '{"a":[true,false,null,1,1.5]}'
    for value in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            canonical_json(value)


def test_jcs_rejects_non_string_keys_and_unpaired_surrogates():
    with pytest.raises(TypeError):
        canonical_json({1: "value"})
    with pytest.raises(ValueError):
        canonical_json({"key": "\ud800"})


def test_legacy_database_is_quarantined_and_source_rows_are_preserved(tmp_path):
    path = tmp_path / "agentwork.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sessions(session_id TEXT PRIMARY KEY, agent TEXT NOT NULL,
            context_json TEXT NOT NULL DEFAULT '{}', created REAL NOT NULL, updated REAL NOT NULL);
        CREATE TABLE actions(id TEXT PRIMARY KEY, session_id TEXT NOT NULL, agent TEXT NOT NULL,
            tool TEXT NOT NULL, args_json TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
            progress REAL NOT NULL DEFAULT 0.0, cancel_requested INTEGER NOT NULL DEFAULT 0,
            receipt_json TEXT, error TEXT, created REAL NOT NULL, updated REAL NOT NULL);
        CREATE TABLE events(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
            topic TEXT NOT NULL, payload_json TEXT NOT NULL, ts REAL NOT NULL);
        CREATE TABLE policies(agent TEXT PRIMARY KEY, quota_per_min REAL NOT NULL DEFAULT 60.0,
            quota_per_day REAL NOT NULL DEFAULT 2000.0, write_allowed INTEGER NOT NULL DEFAULT 1,
            window_min INTEGER NOT NULL DEFAULT 1, window_day INTEGER NOT NULL DEFAULT 1440,
            used_min REAL NOT NULL DEFAULT 0.0, used_day REAL NOT NULL DEFAULT 0.0,
            reset_min REAL NOT NULL, reset_day REAL NOT NULL);
        INSERT INTO sessions VALUES('old-session','alice','{}',1,1);
        INSERT INTO actions VALUES('old-action','old-session','alice','ren_files','{}',
            'running',0,0,NULL,NULL,1,1);
        INSERT INTO policies(agent,reset_min,reset_day) VALUES('alice',1,1);
        """
    )
    conn.commit()
    conn.close()

    ledger = _ledger(tmp_path)
    assert ledger._conn.execute("PRAGMA user_version").fetchone()[0] == 1
    assert ledger.has_principals()
    with pytest.raises(ActionNotFound):
        ledger.get_session("old-session", _principal("alice"))
    with pytest.raises(ActionNotFound):
        ledger.get_action("old-action", _principal("alice"))
    legacy = ledger._conn.execute("SELECT * FROM legacy_actions_v0 WHERE id='old-action'").fetchone()
    assert legacy["agent"] == "alice"
    migrated = ledger._conn.execute("SELECT agent FROM actions WHERE id='old-action'").fetchone()
    assert migrated["agent"] == "legacy:alice"
    assert ledger._conn.execute(
        "SELECT COUNT(*) FROM events WHERE topic='migration'"
    ).fetchone()[0] == 1


def test_session_ownership_is_immutable_and_display_names_do_not_share_identity(tmp_path):
    ledger = _ledger(tmp_path)
    first = _principal("token-one")
    rotated = _principal("token-two")
    first["name"] = rotated["name"] = "same-display"

    session = ledger.ensure_session("shared-session", first)
    assert session["principal_id"] == first["principal_id"]
    with pytest.raises(ActionNotFound):
        ledger.ensure_session("shared-session", rotated)
    with pytest.raises(ActionNotFound):
        ledger.get_session("shared-session", rotated)
    assert ledger.ensure_session("shared-session", first)["principal_id"] == first["principal_id"]


def test_action_replay_checks_owner_tool_args_and_session_before_returning_data(tmp_path):
    ledger = _ledger(tmp_path)
    owner = _principal("owner")
    other = _principal("other")
    ledger.ensure_session("session", owner)
    args = {"op": "write", "path": "a.txt", "content": "hello"}
    action, is_new = ledger.reserve_action("session", owner, "ren_files", args, "action-key")
    assert is_new
    replay, is_new = ledger.reserve_action("session", owner, "ren_files", args, "action-key")
    assert not is_new and replay["id"] == action["id"]

    for session_id, principal, tool, call_args in (
        ("session", other, "ren_files", args),
        ("session", owner, "ren_browser", args),
        ("session", owner, "ren_files", {**args, "content": "changed"}),
        ("other-session", owner, "ren_files", args),
    ):
        with pytest.raises(AgentWorkError):
            ledger.reserve_action(session_id, principal, tool, call_args, "action-key")
    with pytest.raises(ActionNotFound):
        ledger.get_action(action["id"], other)
    assert ledger.list_actions(other) == []


def test_policy_usage_is_principal_scoped(tmp_path):
    ledger = _ledger(tmp_path)
    first = _principal("first")
    second = _principal("second")
    ledger.set_policy(first, quota_per_min=2)
    ledger.check_limit(first)
    ledger.check_limit(first)
    with pytest.raises(LimitExceeded):
        ledger.check_limit(first)
    ledger.check_limit(second)
    assert ledger.get_policy(first)["used_min"] == 2
    assert ledger.get_policy(second)["used_min"] == 1
    unrelated = _principal("unrelated")
    unrelated["name"] = first["name"]
    assert ledger.get_policy(unrelated)["used_min"] == 0


def test_durable_approval_digest_lifecycle_and_atomic_consumption(tmp_path):
    ledger = _ledger(tmp_path)
    requester = _principal("requester")
    approver = _principal("approver", ["approve"])
    ledger.ensure_session("session", requester)
    args = {
        "op": "write",
        "path": "a.txt",
        "content": "hello",
        "work": True,
        "action_id": "continuation-only",
        "confirm": True,
        "approval_id": "continuation-only",
        "session_id": "session",
    }
    action, _ = ledger.reserve_action(
        "session", requester, "ren_files", args, idempotency_key="continuation-only"
    )
    bridge = ApprovalBridge(ledger)
    pending = bridge.open(
        action["id"],
        expected_postcondition={"path": "a.txt", "contains": "hello"},
        policy_version="policy-v1",
        adapter_version="workspace-v1",
    )
    semantic = {"op": "write", "path": "a.txt", "content": "hello"}
    digest_input = {
        "tool": "ren_files",
        "semantic_args": semantic,
        "requester_principal_id": requester["principal_id"],
        "session_id": "session",
        "policy_version": "policy-v1",
        "adapter_version": "workspace-v1",
        "expected_postcondition": {"path": "a.txt", "contains": "hello"},
    }
    expected_digest = hashlib.sha256(canonical_json(digest_input).encode("utf-8")).hexdigest()
    assert pending["id"] == pending["action_id"] == action["id"]
    assert pending["semantic_args_json"] == canonical_json(semantic)
    assert pending["digest_sha256"] == expected_digest
    assert pending["requester_principal_id"] == requester["principal_id"]
    assert pending["status"] == "pending"
    assert ledger.get_action(action["id"], requester)["status"] == "awaiting_approval"

    with pytest.raises(AgentWorkError):
        bridge.resolve(action["id"], True, requester)
    assert bridge.get(action["id"], requester)["status"] == "pending"

    approved = bridge.resolve(action["id"], True, approver, reason="reviewed")
    assert approved["status"] == "approved"
    assert approved["approver_principal_id"] == approver["principal_id"]
    claimed, is_new = ledger.claim_approved(
        action["id"], requester, tool="ren_files", args=args, session_id="session"
    )
    assert is_new and claimed["status"] == "executing"
    assert bridge.get(action["id"], requester)["status"] == "approved"

    completed = ledger.complete(action["id"], {"result": {"written": True}})
    assert completed["status"] == "completed"
    consumed = bridge.get(action["id"], requester)
    assert consumed["status"] == "consumed"
    assert consumed["id"] == consumed["action_id"]
    assert ledger._conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 1
    assert ledger.poll_events(requester, topics=["action"])[-1]["payload"] == {
        "id": action["id"],
        "status": "completed",
        "approval_status": "consumed",
    }


def test_approval_survives_restart_and_expires_once(tmp_path):
    clock = [100.0]
    ledger = _ledger(tmp_path, clock=lambda: clock[0])
    requester = _principal("requester")
    approver = _principal("approver")
    ledger.ensure_session("session", requester)
    action, _ = ledger.reserve_action("session", requester, "ren_files", {"op": "write"})
    ApprovalBridge(ledger).open(action["id"], ttl_s=5)
    ledger.close()

    reopened = _ledger(tmp_path, clock=lambda: clock[0])
    bridge = ApprovalBridge(reopened)
    assert bridge.list_pending(approver)[0]["action_id"] == action["id"]
    clock[0] = 106.0
    assert bridge.list_pending(approver) == []
    expired = bridge.get(action["id"], requester)
    assert expired["status"] == "expired"
    assert reopened.get_action(action["id"], requester)["status"] == "expired"
    assert bridge.resolve(action["id"], True, approver)["status"] == "expired"
    assert bridge.list_pending(approver) == []


def test_resolve_expires_approved_unclaimed_before_idempotent_return(tmp_path):
    clock = [100.0]
    ledger = _ledger(tmp_path, clock=lambda: clock[0])
    requester = _principal("requester")
    approver = _principal("approver")
    ledger.ensure_session("session", requester)
    action, _ = ledger.reserve_action("session", requester, "ren_files", {"op": "write"})
    bridge = ApprovalBridge(ledger)
    bridge.open(action["id"], ttl_s=5)
    bridge.resolve(action["id"], True, approver)
    clock[0] = 106.0

    resolved = bridge.resolve(action["id"], True, approver)

    assert resolved["status"] == "expired"
    assert resolved["approver_principal_id"] is None
    assert ledger.get_action(action["id"], requester)["status"] == "expired"


def test_recovery_does_not_expire_executing_approval(tmp_path):
    clock = [100.0]
    ledger = _ledger(tmp_path, clock=lambda: clock[0])
    requester = _principal("requester")
    approver = _principal("approver")
    ledger.ensure_session("session", requester)
    action, _ = ledger.reserve_action("session", requester, "ren_files", {"op": "write"})
    bridge = ApprovalBridge(ledger)
    bridge.open(action["id"], ttl_s=5)
    bridge.resolve(action["id"], True, approver)
    ledger.claim_approved(action["id"], requester)
    clock[0] = 106.0

    assert ledger.recover() == 1
    assert ledger.get_action(action["id"], requester)["status"] == "uncertain"
    assert bridge.get(action["id"], requester)["status"] == "approved"
    recovery = ledger.poll_events(requester, topics=["recovery"])
    assert len(recovery) == 1
    assert recovery[0]["payload"]["previous_status"] == "executing"
    assert recovery[0]["payload"]["status"] == "uncertain"


def test_approved_unclaimed_approval_expires_without_invalid_decided_state(tmp_path):
    clock = [100.0]
    ledger = _ledger(tmp_path, clock=lambda: clock[0])
    requester = _principal("requester")
    approver = _principal("approver")
    ledger.ensure_session("session", requester)
    action, _ = ledger.reserve_action("session", requester, "ren_files", {"op": "write"})
    bridge = ApprovalBridge(ledger)
    bridge.open(action["id"], ttl_s=5)
    bridge.resolve(action["id"], True, approver)
    clock[0] = 106.0

    expired = bridge.list_pending(approver)
    assert expired == []
    approval = bridge.get(action["id"], requester)
    assert approval["status"] == "expired"
    assert approval["approver_principal_id"] is None
    claimed, is_new = ledger.claim_approved(action["id"], requester)
    assert not is_new and claimed["status"] == "expired"


def test_expiry_does_not_invalidate_an_already_executing_action(tmp_path):
    clock = [100.0]
    ledger = _ledger(tmp_path, clock=lambda: clock[0])
    requester = _principal("requester")
    approver = _principal("approver")
    ledger.ensure_session("session", requester)
    action, _ = ledger.reserve_action("session", requester, "ren_files", {"op": "write"})
    bridge = ApprovalBridge(ledger)
    bridge.open(action["id"], ttl_s=5)
    bridge.resolve(action["id"], True, approver)
    claimed, is_new = ledger.claim_approved(action["id"], requester)
    assert is_new and claimed["status"] == "executing"
    clock[0] = 106.0

    assert bridge.list_pending(approver) == []
    assert bridge.get(action["id"], requester)["status"] == "approved"
    assert ledger.complete(action["id"], {"result": "done"})["status"] == "completed"
    assert bridge.get(action["id"], requester)["status"] == "consumed"


def test_claim_rejects_tampered_approval_digest(tmp_path):
    ledger = _ledger(tmp_path)
    requester = _principal("requester")
    ledger.ensure_session("session", requester)
    action, _ = ledger.reserve_action("session", requester, "ren_files", {"op": "write"})
    bridge = ApprovalBridge(ledger)
    bridge.open(action["id"])
    bridge.resolve(action["id"], True, _principal("approver"))
    ledger._conn.execute(
        "UPDATE approvals SET digest_sha256=? WHERE action_id=?",
        ("0" * 64, action["id"]),
    )
    ledger._conn.commit()

    claimed, is_new = ledger.claim_approved(action["id"], requester)
    assert not is_new and claimed["status"] == "approved"


def test_recovery_preserves_pending_and_approved_but_interrupts_other_active_work(tmp_path):
    ledger = _ledger(tmp_path)
    requester = _principal("requester")
    approver = _principal("approver")
    ledger.ensure_session("recovery", requester)
    statuses = ["queued", "running", "awaiting_approval", "approved", "executing"]
    actions = {}
    for status in statuses:
        action, _ = ledger.reserve_action("recovery", requester, "ren_files", {"op": "write"})
        if status in {"awaiting_approval", "approved"}:
            ApprovalBridge(ledger).open(action["id"])
            if status == "approved":
                ApprovalBridge(ledger).resolve(action["id"], True, approver)
        elif status != "running":
            ledger._transition(action["id"], status)
        actions[status] = action["id"]
    orphan, _ = ledger.reserve_action("recovery", requester, "ren_files", {"op": "write"})
    ledger._transition(orphan["id"], "awaiting_approval")
    ledger.close()

    reopened = _ledger(tmp_path)
    assert reopened.recover() == 4
    assert reopened.get_action(actions["awaiting_approval"], requester)["status"] == "awaiting_approval"
    assert reopened.get_action(actions["approved"], requester)["status"] == "approved"
    assert reopened.get_action(actions["queued"], requester)["status"] == "interrupted"
    assert reopened.get_action(actions["running"], requester)["status"] == "interrupted"
    assert reopened.get_action(actions["executing"], requester)["status"] == "uncertain"
    assert reopened.get_action(orphan["id"], requester)["status"] == "interrupted"
    recovery_events = reopened.poll_events(requester, topics=["recovery"])
    assert len(recovery_events) == 4
    assert reopened.recover() == 0


def test_agentworkspace_execute_envelope_and_verify(tmp_path):
    class FakeWorkspace:
        def __init__(self):
            self.written = []

        def write(self, rel, content, confirm=False):
            self.written.append((rel, content))
            return {"type": "write_preview", "committed": confirm}

    class FakeController:
        def __init__(self):
            self.workspace = FakeWorkspace()

    ctrl = FakeController()
    ws = AgentWorkspace(ctrl, ledger=_ledger(tmp_path))
    requester = _principal("requester")
    approver = _principal("approver")
    sess = ws.begin("s3", requester)

    def _write():
        return ctrl.workspace.write("a.txt", "hello", confirm=True)

    out = ws.execute(
        sess["session_id"], requester, "ren_files", {"op": "write"},
        _write, require_approval=True, verify_fn=lambda: {"verified": True}, write=True,
    )
    assert out["type"] == "pending_approval"
    assert out["requires_confirm"] is True
    action_id = out["action_id"]

    ws.bridge.resolve(action_id, True, approver)
    final = ws.execute_after_approval(
        action_id, _write, verify_fn=lambda: {"verified": True}, principal=requester
    )
    assert final["status"] == "completed"
    assert final["schema"] == "agentwork.action.v1"
    assert final["verified"]["verified"] is True
    assert ctrl.workspace.written == [("a.txt", "hello")]


def test_execute_after_approval_rejects_unapproved_action(tmp_path):
    ws = AgentWorkspace(object(), ledger=_ledger(tmp_path))
    requester = _principal("requester")
    ws.begin("approval-unapproved", requester)
    action, _ = ws.ledger.reserve_action(
        "approval-unapproved", requester, "ren_files", {"op": "write", "path": "a.txt"}
    )
    ws.bridge.open(action["id"])
    mutate = MagicMock()

    out = ws.execute_after_approval(action["id"], mutate, principal=requester)

    assert out["status"] == "awaiting_approval"
    assert "approval" in out["error"]
    mutate.assert_not_called()


@pytest.mark.parametrize(
    "mismatch",
    [
        {"tool": "ren_browser"},
        {"args": {"op": "write", "path": "other.txt", "content": "hello"}},
        {"session_id": "other-session"},
    ],
)
def test_execute_after_approval_rejects_mismatched_binding(tmp_path, mismatch):
    ws = AgentWorkspace(object(), ledger=_ledger(tmp_path))
    requester = _principal("alice")
    ws.begin("approval-binding", requester)
    args = {"op": "write", "path": "a.txt", "content": "hello"}
    action = _approved_action(ws, "approval-binding", requester, "ren_files", args)
    mutate = MagicMock()
    binding = {
        "tool": "ren_files",
        "args": args,
        "principal": requester,
        "session_id": action["session_id"],
        **mismatch,
    }

    out = ws.execute_after_approval(action["id"], mutate, **binding)

    assert out["status"] == "approved"
    assert "denied" in out["error"]
    mutate.assert_not_called()
    assert ws.ledger.get_action(action["id"], requester)["status"] == "approved"


def test_execute_after_approval_hides_other_principal_actions(tmp_path):
    ws = AgentWorkspace(object(), ledger=_ledger(tmp_path))
    requester = _principal("alice")
    ws.begin("approval-private", requester)
    action = _approved_action(
        ws, "approval-private", requester, "ren_files", {"op": "write"}
    )
    mutate = MagicMock()
    with pytest.raises(ActionNotFound):
        ws.execute_after_approval(action["id"], mutate, principal=_principal("mallory"))
    mutate.assert_not_called()


def test_execute_after_approval_ignores_continuation_control_fields(tmp_path):
    ws = AgentWorkspace(object(), ledger=_ledger(tmp_path))
    requester = _principal("alice")
    ws.begin("approval-controls", requester)
    args = {"op": "write", "path": "a.txt", "content": "hello"}
    action = _approved_action(ws, "approval-controls", requester, "ren_files", args)
    mutate = MagicMock(return_value={"written": True})
    continuation = {
        **args,
        "work": True,
        "action_id": action["id"],
        "confirm": True,
        "approval_id": action["id"],
        "session_id": action["session_id"],
    }

    out = ws.execute_after_approval(
        action["id"], mutate, tool="ren_files", args=continuation, principal=requester
    )

    assert out["status"] == "completed"
    mutate.assert_called_once_with()


def test_execute_after_approval_completed_replay_rejects_tampered_digest(tmp_path):
    ws = AgentWorkspace(object(), ledger=_ledger(tmp_path))
    requester = _principal("alice")
    ws.begin("approval-tampered-replay", requester)
    args = {"op": "write", "path": "a.txt", "content": "hello"}
    action = _approved_action(ws, "approval-tampered-replay", requester, "ren_files", args)
    mutate = MagicMock(return_value={"written": True})
    first = ws.execute_after_approval(
        action["id"], mutate, tool="ren_files", args=args, principal=requester
    )
    assert first["status"] == "completed"
    ws.ledger._conn.execute(
        "UPDATE approvals SET digest_sha256=? WHERE action_id=?",
        ("0" * 64, action["id"]),
    )
    ws.ledger._conn.commit()

    replay = ws.execute_after_approval(
        action["id"], mutate, tool="ren_files", args=args, principal=requester
    )

    assert replay["status"] == "completed"
    assert "denied" in replay["error"]
    assert "data" not in replay
    mutate.assert_called_once_with()


def test_execute_after_approval_completed_replay_checks_binding_first(tmp_path):
    ws = AgentWorkspace(object(), ledger=_ledger(tmp_path))
    requester = _principal("alice")
    ws.begin("approval-replay", requester)
    args = {"op": "write", "path": "a.txt", "content": "hello"}
    action = _approved_action(ws, "approval-replay", requester, "ren_files", args)
    mutate = MagicMock(return_value={"written": True})

    first = ws.execute_after_approval(
        action["id"], mutate, tool="ren_files", args=args, principal=requester
    )
    replay = ws.execute_after_approval(
        action["id"], mutate, tool="ren_files", args=args, principal=requester
    )
    denied = ws.execute_after_approval(
        action["id"], mutate, tool="ren_browser", args=args, principal=requester
    )

    assert first["status"] == replay["status"] == "completed"
    assert replay["data"] == {"written": True}
    assert denied["status"] == "completed" and "denied" in denied["error"]
    mutate.assert_called_once_with()


def test_execute_after_approval_concurrent_replay_executes_once(tmp_path):
    ws = AgentWorkspace(object(), ledger=_ledger(tmp_path))
    requester = _principal("alice")
    ws.begin("approval-concurrent", requester)
    args = {"op": "write", "path": "a.txt", "content": "hello"}
    action = _approved_action(ws, "approval-concurrent", requester, "ren_files", args)
    barrier = threading.Barrier(2)
    calls = []
    calls_lock = threading.Lock()

    def mutate():
        with calls_lock:
            calls.append(action["id"])
        return {"written": True}

    def continue_action():
        barrier.wait()
        result = ws.execute_after_approval(
            action["id"], mutate, tool="ren_files", args=args, principal=requester
        )
        results.append(result)
        return result

    results = []
    threads = [threading.Thread(target=continue_action) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert all(not thread.is_alive() for thread in threads)
    assert calls == [action["id"]]
    assert any(result["status"] == "completed" for result in results)


def test_live_diff_tracks_changes(tmp_path):
    ledger = _ledger(tmp_path)
    principal = _principal("erin")
    ws = AgentWorkspace(object(), ledger=ledger)
    sess = ws.begin("s4", principal)
    diff = ws.live_diff(sess["session_id"], principal)

    snap1 = {"files": [{"path": "a.py", "size_bytes": 3, "truncated": False}],
             "desktop": {"active_window": {"title": "Zed"}, "open_windows": []},
             "has_screenshot": False}
    r1 = diff.update(snap1)
    assert r1["changed"] is True

    snap2 = {"files": [{"path": "a.py", "size_bytes": 99, "truncated": False}],
             "desktop": {"active_window": {"title": "Chrome"}, "open_windows": []},
             "has_screenshot": False}
    r2 = diff.update(snap2)
    assert r2["changed"] is True
    d = diff.diff(snap1, snap2)
    assert d["active_window_changed"] is True
    assert "a.py" in d["files_modified"]


def test_router_ranks_by_capability():
    class FakeMemory:
        def agents(self, fresh_s=None):
            return [
                {"name": "weak", "capabilities": ["shell"], "age_s": 5},
                {"name": "strong", "capabilities": ["shell", "browser"], "age_s": 2},
            ]

    class FakeController:
        memory = FakeMemory()

    candidates = Router(FakeController()).route("open a page", ["browser"])
    assert candidates and candidates[0]["name"] == "strong"


def test_work_actions_schema_includes_recovered_statuses():
    from wren.mcp.server import TOOLS

    schema = next(tool for tool in TOOLS if tool["name"] == "ren_work_actions")
    statuses = schema["inputSchema"]["properties"]["status"]["enum"]
    assert {"interrupted", "uncertain"} <= set(statuses)
