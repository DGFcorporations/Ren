"""Durable, principal-owned action ledger and approval coordinator."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from wren.core.canonical import canonical_json

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS sessions (
        session_id TEXT PRIMARY KEY,
        principal_id TEXT NOT NULL CHECK(length(principal_id)=64),
        agent TEXT NOT NULL,
        installation_id TEXT NOT NULL CHECK(length(installation_id)=32),
        context_json TEXT NOT NULL DEFAULT '{}',
        created REAL NOT NULL,
        updated REAL NOT NULL,
        UNIQUE(session_id, principal_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS actions (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        principal_id TEXT NOT NULL CHECK(length(principal_id)=64),
        agent TEXT NOT NULL,
        installation_id TEXT NOT NULL CHECK(length(installation_id)=32),
        tool TEXT NOT NULL,
        args_json TEXT NOT NULL,
        semantic_args_json TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN
            ('queued','running','awaiting_approval','approved','executing',
             'completed','cancelled','failed','denied','expired','uncertain','interrupted')),
        progress REAL NOT NULL DEFAULT 0.0 CHECK(progress BETWEEN 0.0 AND 1.0),
        cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
        receipt_json TEXT,
        error TEXT,
        created REAL NOT NULL,
        updated REAL NOT NULL,
        UNIQUE(id, session_id, principal_id),
        UNIQUE(id, tool),
        FOREIGN KEY(session_id, principal_id) REFERENCES sessions(session_id, principal_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_actions_session ON actions(session_id, principal_id)",
    "CREATE INDEX IF NOT EXISTS idx_actions_status ON actions(status)",
    """
    CREATE TABLE IF NOT EXISTS approvals (
        action_id TEXT NOT NULL,
        approval_version INTEGER NOT NULL DEFAULT 1 CHECK(approval_version>=1),
        requester_principal_id TEXT NOT NULL CHECK(length(requester_principal_id)=64),
        session_id TEXT NOT NULL,
        tool TEXT NOT NULL,
        semantic_args_json TEXT NOT NULL,
        digest_sha256 TEXT NOT NULL CHECK(length(digest_sha256)=64),
        policy_version TEXT NOT NULL CHECK(length(policy_version)>0),
        adapter_version TEXT NOT NULL,
        expected_postcondition_json TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN (
            'pending','approved','denied','expired','consumed','superseded'
        )),
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        decided_at REAL,
        approver_principal_id TEXT CHECK(length(approver_principal_id)=64),
        decision_reason TEXT CHECK(decision_reason IS NULL OR length(decision_reason)<=2000),
        superseded_by_digest TEXT CHECK(
            superseded_by_digest IS NULL OR length(superseded_by_digest)=64
        ),
        PRIMARY KEY(action_id, approval_version),
        CHECK(approver_principal_id IS NULL OR approver_principal_id != requester_principal_id),
        CHECK(
            (status='pending' AND decided_at IS NULL AND approver_principal_id IS NULL) OR
            (status IN ('approved','denied','consumed','superseded')
                AND decided_at IS NOT NULL AND approver_principal_id IS NOT NULL) OR
            (status='expired' AND decided_at IS NOT NULL AND approver_principal_id IS NULL)
        ),
        FOREIGN KEY(action_id, session_id, requester_principal_id)
            REFERENCES actions(id, session_id, principal_id),
        FOREIGN KEY(action_id, tool) REFERENCES actions(id, tool)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_approvals_action_ver ON approvals(action_id, approval_version DESC)",
    """
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        principal_id TEXT NOT NULL,
        topic TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        ts REAL NOT NULL,
        FOREIGN KEY(session_id, principal_id) REFERENCES sessions(session_id, principal_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id, principal_id, id)",
    """
    CREATE TABLE IF NOT EXISTS policies (
        principal_id TEXT PRIMARY KEY CHECK(length(principal_id)=64),
        agent TEXT NOT NULL,
        installation_id TEXT NOT NULL CHECK(length(installation_id)=32),
        quota_per_min REAL NOT NULL DEFAULT 60.0,
        quota_per_day REAL NOT NULL DEFAULT 2000.0,
        write_allowed INTEGER NOT NULL DEFAULT 1 CHECK(write_allowed IN (0,1)),
        window_min INTEGER NOT NULL DEFAULT 1,
        window_day INTEGER NOT NULL DEFAULT 1440,
        used_min REAL NOT NULL DEFAULT 0.0,
        used_day REAL NOT NULL DEFAULT 0.0,
        reset_min REAL NOT NULL,
        reset_day REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
)

_ACTIVE_ACTION = {"queued", "running", "awaiting_approval", "approved", "executing"}
_TERMINAL_ACTION = {"completed", "cancelled", "failed", "denied", "expired", "uncertain", "interrupted"}
_ACTION_STATUSES = _ACTIVE_ACTION | _TERMINAL_ACTION
_CONTINUATION_FIELDS = {"work", "action_id", "confirm", "approval_id", "session_id"}
_APPROVAL_STATUSES = {"pending", "approved", "denied", "expired", "consumed", "superseded"}
_SCHEMA_VERSION = 2


class AgentWorkError(ValueError):
    pass


class LimitExceeded(AgentWorkError):
    pass


class ActionNotFound(AgentWorkError):
    pass


class ApprovalPending(AgentWorkError):
    pass


def default_db_path() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return os.environ.get("WREN_AGENTWORK_DB", str(Path(base) / "wren" / "agentwork.db"))


def _now() -> float:
    return time.time()


def _semantic_args(args: dict) -> dict:
    return {key: value for key, value in args.items() if key not in _CONTINUATION_FIELDS}


def _principal_fields(principal: dict) -> tuple[str, str, str]:
    if not isinstance(principal, dict):
        raise AgentWorkError("authenticated principal is required")
    principal_id = principal.get("principal_id")
    name = principal.get("name")
    installation_id = principal.get("installation_id")
    if (
        not isinstance(principal_id, str)
        or len(principal_id) != 64
        or any(char not in "0123456789abcdef" for char in principal_id)
        or not isinstance(name, str)
        or not name.strip()
        or not isinstance(installation_id, str)
        or len(installation_id) != 32
        or any(char not in "0123456789abcdef" for char in installation_id)
    ):
        raise AgentWorkError("invalid authenticated principal")
    return principal_id, name.strip().lower(), installation_id


def _legacy_principal(agent: str) -> tuple[str, str, str]:
    label = f"legacy:{agent}"
    principal_id = hashlib.sha256(f"wren-legacy-principal-v1\0{agent}".encode()).hexdigest()
    installation_id = hashlib.sha256(f"wren-legacy-installation-v1\0{agent}".encode()).hexdigest()[:32]
    return principal_id, label, installation_id


def _approval_digest(
    *,
    tool: str,
    semantic_args: dict,
    requester_principal_id: str,
    session_id: str,
    policy_version: str,
    adapter_version: str,
    expected_postcondition: dict,
) -> str:
    payload = {
        "tool": tool,
        "semantic_args": semantic_args,
        "requester_principal_id": requester_principal_id,
        "session_id": session_id,
        "policy_version": policy_version,
        "adapter_version": adapter_version,
        "expected_postcondition": expected_postcondition,
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


class AgentWorkLedger:
    def __init__(self, path: str | None = None, clock: Callable[[], float] = _now):
        self.path = Path(path or default_db_path())
        self._clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if version not in {0, 1, _SCHEMA_VERSION}:
                raise AgentWorkError(f"unsupported AgentWork schema version {version}")
            tables = {
                row["name"]
                for row in self._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if version == 0 and "sessions" in tables:
                self._migrate_legacy()
            elif version == 1 and "approvals" in tables:
                self._migrate_v1_to_v2()
            else:
                with self._conn:
                    self._create_schema()
                    self._conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")

    def _migrate_v1_to_v2(self) -> None:
        self._conn.execute("PRAGMA foreign_keys=OFF")
        try:
            with self._conn:
                self._conn.execute("ALTER TABLE approvals RENAME TO approvals_v1_backup")
                self._create_schema()
                self._conn.execute(
                    "INSERT INTO approvals("
                    "action_id,approval_version,requester_principal_id,session_id,tool,"
                    "semantic_args_json,digest_sha256,policy_version,adapter_version,"
                    "expected_postcondition_json,status,created_at,expires_at,decided_at,"
                    "approver_principal_id,decision_reason,superseded_by_digest"
                    ") SELECT action_id,1,requester_principal_id,session_id,tool,"
                    "semantic_args_json,digest_sha256,policy_version,adapter_version,"
                    "expected_postcondition_json,status,created_at,expires_at,decided_at,"
                    "approver_principal_id,decision_reason,NULL FROM approvals_v1_backup"
                )
                self._conn.execute("DROP TABLE approvals_v1_backup")
                self._conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
        finally:
            self._conn.execute("PRAGMA foreign_keys=ON")
        fk_errors = self._conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_errors:
            raise AgentWorkError(f"foreign key check failed after v2 migration: {fk_errors}")

    def _latest_approval_locked(self, action_id: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM approvals WHERE action_id=? ORDER BY approval_version DESC LIMIT 1",
            (action_id,),
        ).fetchone()

    def _create_schema(self) -> None:
        for statement in _SCHEMA_STATEMENTS:
            self._conn.execute(statement)
        self._conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key,value) VALUES('schema_version',?)",
            (str(_SCHEMA_VERSION),),
        )

    def _migrate_legacy(self) -> None:
        old: dict[str, list[dict]] = {}
        for table in ("sessions", "actions", "events", "policies"):
            old[table] = [dict(row) for row in self._conn.execute(f"SELECT * FROM {table}")]
        with self._conn:
            self._conn.execute("DROP INDEX IF EXISTS idx_actions_session")
            self._conn.execute("DROP INDEX IF EXISTS idx_actions_status")
            for table in ("sessions", "actions", "events", "policies"):
                self._conn.execute(f"ALTER TABLE {table} RENAME TO legacy_{table}_v0")
            self._create_schema()
            principals: dict[str, tuple[str, str, str]] = {}
            session_principals: dict[str, tuple[str, str, str]] = {}
            for row in old["sessions"]:
                fields = principals.setdefault(row["agent"], _legacy_principal(row["agent"]))
                session_principals[row["session_id"]] = fields
                principal_id, label, installation_id = fields
                self._conn.execute(
                    "INSERT INTO sessions(session_id,principal_id,agent,installation_id,"
                    "context_json,created,updated) VALUES(?,?,?,?,?,?,?)",
                    (row["session_id"], principal_id, label, installation_id,
                     row.get("context_json") or "{}", row["created"], row["updated"]),
                )
            for row in old["actions"]:
                fields = session_principals.setdefault(
                    row["session_id"], principals.setdefault(row["agent"], _legacy_principal(row["agent"]))
                )
                principal_id, label, installation_id = fields
                if not self._conn.execute(
                    "SELECT 1 FROM sessions WHERE session_id=?", (row["session_id"],)
                ).fetchone():
                    self._conn.execute(
                        "INSERT INTO sessions(session_id,principal_id,agent,installation_id,"
                        "context_json,created,updated) VALUES(?,?,?,?,'{}',?,?)",
                        (row["session_id"], principal_id, label, installation_id,
                         row["created"], row["updated"]),
                    )
                args = json.loads(row.get("args_json") or "{}")
                status = row.get("status")
                if status not in _ACTION_STATUSES:
                    status = "interrupted"
                self._conn.execute(
                    "INSERT INTO actions(id,session_id,principal_id,agent,installation_id,tool,"
                    "args_json,semantic_args_json,status,progress,cancel_requested,receipt_json,"
                    "error,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (row["id"], row["session_id"], principal_id, label, installation_id,
                     row["tool"], canonical_json(args), canonical_json(_semantic_args(args)), status,
                     row.get("progress", 0.0), row.get("cancel_requested", 0),
                     row.get("receipt_json"), row.get("error"), row["created"], row["updated"]),
                )
            for row in old["policies"]:
                principal_id, label, installation_id = principals.setdefault(
                    row["agent"], _legacy_principal(row["agent"])
                )
                self._conn.execute(
                    "INSERT OR IGNORE INTO policies(principal_id,agent,installation_id,quota_per_min,"
                    "quota_per_day,write_allowed,window_min,window_day,used_min,used_day,"
                    "reset_min,reset_day) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (principal_id, label, installation_id, row["quota_per_min"], row["quota_per_day"],
                     row["write_allowed"], row["window_min"], row["window_day"], row["used_min"],
                     row["used_day"], row["reset_min"], row["reset_day"]),
                )
            for row in old["events"]:
                fields = session_principals.get(row["session_id"])
                if fields is None:
                    continue
                self._conn.execute(
                    "INSERT INTO events(session_id,principal_id,topic,payload_json,ts) VALUES(?,?,?,?,?)",
                    (row["session_id"], fields[0], row["topic"], row["payload_json"], row["ts"]),
                )
            for session_id, fields in session_principals.items():
                self._insert_event(
                    session_id, fields[0], "migration",
                    {"schema_version": _SCHEMA_VERSION, "quarantined_agent": fields[1]},
                )
            self._conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")

    def has_principals(self) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT EXISTS(SELECT 1 FROM sessions) OR EXISTS(SELECT 1 FROM actions) "
                "OR EXISTS(SELECT 1 FROM policies)"
            ).fetchone()[0] == 1

    def _owned(self, row: sqlite3.Row, principal: dict) -> None:
        principal_id, _, _ = _principal_fields(principal)
        if row["principal_id"] != principal_id:
            raise ActionNotFound("not found")

    def ensure_session(self, session_id: str, principal: dict) -> dict:
        session_id = (session_id or "").strip() or uuid.uuid4().hex
        principal_id, name, installation_id = _principal_fields(principal)
        now = self._clock()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO sessions(session_id,principal_id,agent,installation_id,created,updated) "
                    "VALUES(?,?,?,?,?,?)",
                    (session_id, principal_id, name, installation_id, now, now),
                )
            else:
                self._owned(row, principal)
                self._conn.execute(
                    "UPDATE sessions SET updated=? WHERE session_id=?", (now, session_id)
                )
        return self.get_session(session_id, principal)

    def get_session(self, session_id: str, principal: dict) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            if row is None:
                raise ActionNotFound("session not found")
            self._owned(row, principal)
        return {
            "session_id": row["session_id"],
            "principal_id": row["principal_id"],
            "agent": row["agent"],
            "installation_id": row["installation_id"],
            "context": json.loads(row["context_json"] or "{}"),
            "created": row["created"],
            "updated": row["updated"],
        }

    def set_context(self, session_id: str, context: dict, principal: dict) -> dict:
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            if row is None:
                raise ActionNotFound("session not found")
            self._owned(row, principal)
            self._conn.execute(
                "UPDATE sessions SET context_json=?,updated=? WHERE session_id=?",
                (canonical_json(context), self._clock(), session_id),
            )
        return self.get_session(session_id, principal)

    def touch(self, session_id: str, principal: dict) -> None:
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            if row is None:
                raise ActionNotFound("session not found")
            self._owned(row, principal)
            self._conn.execute(
                "UPDATE sessions SET updated=? WHERE session_id=?", (self._clock(), session_id)
            )

    def list_sessions(self, principal: dict, limit: int = 20) -> list[dict]:
        principal_id, _, _ = _principal_fields(principal)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sessions WHERE principal_id=? ORDER BY updated DESC LIMIT ?",
                (principal_id, int(limit)),
            ).fetchall()
        return [
            {
                "session_id": row["session_id"],
                "principal_id": row["principal_id"],
                "agent": row["agent"],
                "created": row["created"],
                "updated": row["updated"],
            }
            for row in rows
        ]

    def reserve_action(
        self,
        session_id: str,
        principal: dict,
        tool: str,
        args: dict,
        idempotency_key: str | None = None,
    ) -> tuple[dict, bool]:
        principal_id, name, installation_id = _principal_fields(principal)
        action_id = idempotency_key or uuid.uuid4().hex
        if args.get("session_id") not in (None, "", session_id):
            raise AgentWorkError("session binding mismatch")
        if args.get("action_id") not in (None, "", action_id):
            raise AgentWorkError("action binding mismatch")
        if args.get("approval_id") not in (None, "", action_id):
            raise AgentWorkError("approval binding mismatch")
        semantic_json = canonical_json(_semantic_args(args))
        now = self._clock()
        with self._lock, self._conn:
            session = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            if session is None:
                raise ActionNotFound("session not found")
            self._owned(session, principal)
            if idempotency_key:
                row = self._conn.execute(
                    "SELECT * FROM actions WHERE id=?", (idempotency_key,)
                ).fetchone()
                if row is not None:
                    if (
                        row["session_id"] != session_id
                        or row["principal_id"] != principal_id
                        or row["tool"] != tool
                        or row["semantic_args_json"] != semantic_json
                    ):
                        raise AgentWorkError("idempotency binding mismatch")
                    return self._action_public(row), False
            self._conn.execute(
                "INSERT INTO actions(id,session_id,principal_id,agent,installation_id,tool,args_json,"
                "semantic_args_json,status,created,updated) VALUES(?,?,?,?,?,?,?,?,'running',?,?)",
                (action_id, session_id, principal_id, name, installation_id, tool,
                 canonical_json(args), semantic_json, now, now),
            )
            self._insert_event(
                session_id, principal_id, "action", {"id": action_id, "tool": tool, "status": "running"}
            )
        return self.get_action(action_id, principal), True

    def get_action(self, action_id: str, principal: dict) -> dict:
        with self._lock:
            row = self._conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
            if row is None:
                raise ActionNotFound("action not found")
            self._owned(row, principal)
        return self._action_public(row)

    @staticmethod
    def _action_public(row: sqlite3.Row) -> dict:
        if row["status"] not in _ACTION_STATUSES:
            raise AgentWorkError("corrupt action status")
        out = {
            "id": row["id"],
            "session_id": row["session_id"],
            "principal_id": row["principal_id"],
            "agent": row["agent"],
            "tool": row["tool"],
            "args": json.loads(row["args_json"] or "{}"),
            "status": row["status"],
            "progress": float(row["progress"]),
            "cancel_requested": bool(row["cancel_requested"]),
            "created": row["created"],
            "updated": row["updated"],
        }
        if row["receipt_json"] is not None:
            out["receipt"] = json.loads(row["receipt_json"])
        if row["error"]:
            out["error"] = row["error"]
        return out

    def list_actions(
        self,
        principal: dict,
        session_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        principal_id, _, _ = _principal_fields(principal)
        sql = "SELECT * FROM actions WHERE principal_id=?"
        args: list[Any] = [principal_id]
        if session_id:
            sql += " AND session_id=?"
            args.append(session_id)
        if status:
            sql += " AND status=?"
            args.append(status)
        sql += " ORDER BY updated DESC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [self._action_public(row) for row in rows]

    def update_progress(self, action_id: str, progress: float, note: str | None = None) -> dict:
        progress = max(0.0, min(1.0, float(progress)))
        with self._lock, self._conn:
            row = self._conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
            if row is None:
                raise ActionNotFound("action not found")
            self._conn.execute(
                "UPDATE actions SET progress=?,updated=? WHERE id=?",
                (progress, self._clock(), action_id),
            )
            self._insert_event(
                row["session_id"], row["principal_id"], "progress",
                {"id": action_id, "progress": progress, "note": note},
            )
            row = self._conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
        return self._action_public(row)

    def cancel_requested(self, action_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT cancel_requested FROM actions WHERE id=?", (action_id,)
            ).fetchone()
        return bool(row and row["cancel_requested"])

    def request_cancel(self, action_id: str, principal: dict) -> dict:
        with self._lock, self._conn:
            row = self._conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
            if row is None:
                raise ActionNotFound("action not found")
            self._owned(row, principal)
            self._conn.execute(
                "UPDATE actions SET cancel_requested=1,updated=? WHERE id=?",
                (self._clock(), action_id),
            )
            self._insert_event(
                row["session_id"], row["principal_id"], "action",
                {"id": action_id, "cancel_requested": True},
            )
            row = self._conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
        return self._action_public(row)

    def _transition(
        self, action_id: str, status: str, *, receipt: dict | None = None, error: str | None = None
    ) -> dict:
        if status not in _ACTION_STATUSES:
            raise AgentWorkError("invalid action status")
        with self._lock, self._conn:
            row = self._conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
            if row is None:
                raise ActionNotFound("action not found")
            self._conn.execute(
                "UPDATE actions SET status=?,receipt_json=COALESCE(?,receipt_json),"
                "error=COALESCE(?,error),updated=? WHERE id=?",
                (status, canonical_json(receipt) if receipt is not None else None,
                 error, self._clock(), action_id),
            )
            self._insert_event(
                row["session_id"], row["principal_id"], "action",
                {"id": action_id, "status": status},
            )
            row = self._conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
        return self._action_public(row)

    def deny(self, action_id: str) -> dict:
        return self._transition(action_id, "denied")

    def approve(self, action_id: str) -> dict:
        return self._transition(action_id, "approved")

    def _binding_matches_row(
        self,
        row: sqlite3.Row,
        *,
        tool: str | None,
        args: dict | None,
        session_id: str | None,
    ) -> bool:
        if tool is not None and row["tool"] != tool:
            return False
        if session_id is not None and row["session_id"] != session_id:
            return False
        if args is not None:
            if args.get("session_id") not in (None, "", row["session_id"]):
                return False
            if args.get("action_id") not in (None, "", row["id"]):
                return False
            if args.get("approval_id") not in (None, "", row["id"]):
                return False
            if canonical_json(_semantic_args(args)) != row["semantic_args_json"]:
                return False
        return True

    def _approval_matches_action(
        self, action: sqlite3.Row, approval: sqlite3.Row | None
    ) -> bool:
        if approval is None:
            return False
        if (
            approval["requester_principal_id"] != action["principal_id"]
            or approval["session_id"] != action["session_id"]
            or approval["tool"] != action["tool"]
            or approval["semantic_args_json"] != action["semantic_args_json"]
        ):
            return False
        try:
            semantic_args = json.loads(approval["semantic_args_json"])
            expected_postcondition = json.loads(approval["expected_postcondition_json"])
            if canonical_json(semantic_args) != approval["semantic_args_json"]:
                return False
            if canonical_json(expected_postcondition) != approval["expected_postcondition_json"]:
                return False
            digest = _approval_digest(
                tool=approval["tool"],
                semantic_args=semantic_args,
                requester_principal_id=approval["requester_principal_id"],
                session_id=approval["session_id"],
                policy_version=approval["policy_version"],
                adapter_version=approval["adapter_version"],
                expected_postcondition=expected_postcondition,
            )
        except (TypeError, ValueError):
            return False
        return digest == approval["digest_sha256"]

    def continuation_matches(
        self,
        action_id: str,
        principal: dict,
        *,
        tool: str | None = None,
        args: dict | None = None,
        session_id: str | None = None,
    ) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
            if row is None:
                raise ActionNotFound("action not found")
            self._owned(row, principal)
            if not self._binding_matches_row(
                row, tool=tool, args=args, session_id=session_id
            ):
                return False
            approval = self._latest_approval_locked(action_id)
            return self._approval_matches_action(row, approval)

    def claim_approved(
        self,
        action_id: str,
        principal: dict,
        *,
        tool: str | None = None,
        args: dict | None = None,
        session_id: str | None = None,
    ) -> tuple[dict, bool]:
        with self._lock, self._conn:
            row = self._conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
            if row is None:
                raise ActionNotFound("action not found")
            self._owned(row, principal)
            if not self._binding_matches_row(row, tool=tool, args=args, session_id=session_id):
                return self._action_public(row), False
            approval = self._latest_approval_locked(action_id)
            if not self._approval_matches_action(row, approval):
                return self._action_public(row), False
            if row["status"] in {"awaiting_approval", "approved"} and self._clock() >= approval["expires_at"]:
                self._expire_locked(row, approval)
                row = self._conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
                return self._action_public(row), False
            if row["status"] != "approved" or approval["status"] != "approved":
                return self._action_public(row), False
            claimed = self._conn.execute(
                "UPDATE actions SET status='executing',updated=? WHERE id=? AND status='approved'",
                (self._clock(), action_id),
            )
            if claimed.rowcount == 1:
                self._insert_event(
                    row["session_id"], row["principal_id"], "action",
                    {"id": action_id, "status": "executing"},
                )
            row = self._conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
            return self._action_public(row), claimed.rowcount == 1

    def complete(self, action_id: str, receipt: dict) -> dict:
        with self._lock, self._conn:
            row = self._conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
            if row is None:
                raise ActionNotFound("action not found")
            if row["status"] == "completed":
                return self._action_public(row)
            approval = self._latest_approval_locked(action_id)
            if approval is not None:
                if approval["status"] != "approved" or row["status"] != "executing":
                    raise AgentWorkError("approved execution is required before completion")
                self._conn.execute(
                    "UPDATE approvals SET status='consumed' "
                    "WHERE action_id=? AND approval_version=? AND status='approved'",
                    (action_id, approval["approval_version"]),
                )
            self._conn.execute(
                "UPDATE actions SET status='completed',receipt_json=?,progress=1.0,updated=? WHERE id=?",
                (canonical_json(receipt), self._clock(), action_id),
            )
            self._insert_event(
                row["session_id"], row["principal_id"], "action",
                {"id": action_id, "status": "completed",
                 **({"approval_status": "consumed"} if approval is not None else {})},
            )
            row = self._conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
        return self._action_public(row)

    def fail(self, action_id: str, error: str) -> dict:
        return self._transition(action_id, "failed", error=str(error)[:2000])

    def mark_cancelled(self, action_id: str) -> dict:
        return self._transition(action_id, "cancelled", error="cancelled")

    def expire(self, action_id: str) -> dict:
        with self._lock, self._conn:
            row = self._conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
            if row is None:
                raise ActionNotFound("action not found")
            approval = self._latest_approval_locked(action_id)
            if approval is not None:
                self._expire_locked(row, approval)
            else:
                self._transition(action_id, "expired", error="approval expired")
            row = self._conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
        return self._action_public(row)

    def _expire_locked(self, action: sqlite3.Row, approval: sqlite3.Row) -> None:
        if action["status"] not in {"awaiting_approval", "approved"}:
            return
        if approval["status"] not in {"pending", "approved"}:
            return
        now = self._clock()
        self._conn.execute(
            "UPDATE approvals SET status='expired',decided_at=?,decision_reason=?,"
            "approver_principal_id=NULL "
            "WHERE action_id=? AND approval_version=? AND status IN ('pending','approved')",
            (now, "approval expired", action["id"], approval["approval_version"]),
        )
        self._conn.execute(
            "UPDATE actions SET status='expired',error=?,updated=? WHERE id=? AND status IN "
            "('awaiting_approval','approved')",
            ("approval expired", now, action["id"]),
        )
        self._insert_event(
            action["session_id"], action["principal_id"], "approval",
            {"id": action["id"], "action_id": action["id"], "status": "expired"},
        )

    def _insert_event(
        self, session_id: str, principal_id: str, topic: str, payload: dict
    ) -> None:
        self._conn.execute(
            "INSERT INTO events(session_id,principal_id,topic,payload_json,ts) VALUES(?,?,?,?,?)",
            (session_id, principal_id, topic, canonical_json(payload), self._clock()),
        )

    def publish(self, session_id: str, principal: dict, topic: str, payload: dict) -> None:
        principal_id, _, _ = _principal_fields(principal)
        with self._lock, self._conn:
            session = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            if session is None:
                raise ActionNotFound("session not found")
            self._owned(session, principal)
            self._insert_event(session_id, principal_id, topic, payload)

    def poll_events(
        self,
        principal: dict,
        session_id: str | None = None,
        after_id: int = 0,
        limit: int = 100,
        topics: list[str] | None = None,
    ) -> list[dict]:
        principal_id, _, _ = _principal_fields(principal)
        sql = "SELECT * FROM events WHERE principal_id=? AND id>?"
        args: list[Any] = [principal_id, int(after_id)]
        if session_id:
            sql += " AND session_id=?"
            args.append(session_id)
        if topics:
            marks = ",".join("?" for _ in topics)
            sql += f" AND topic IN ({marks})"
            args.extend(topics)
        sql += " ORDER BY id LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [
            {
                "id": row["id"],
                "session_id": row["session_id"],
                "topic": row["topic"],
                "payload": json.loads(row["payload_json"] or "{}"),
                "ts": row["ts"],
            }
            for row in rows
        ]

    def _policy_row(
        self, principal_id: str, name: str, installation_id: str, now: float
    ) -> sqlite3.Row:
        row = self._conn.execute(
            "SELECT * FROM policies WHERE principal_id=?", (principal_id,)
        ).fetchone()
        if row is None:
            self._conn.execute(
                "INSERT INTO policies(principal_id,agent,installation_id,reset_min,reset_day) "
                "VALUES(?,?,?,?,?)",
                (principal_id, name, installation_id, now, now),
            )
            row = self._conn.execute(
                "SELECT * FROM policies WHERE principal_id=?", (principal_id,)
            ).fetchone()
        if now - row["reset_min"] >= row["window_min"] * 60:
            self._conn.execute(
                "UPDATE policies SET used_min=0,reset_min=? WHERE principal_id=?",
                (now, principal_id),
            )
        if now - row["reset_day"] >= row["window_day"] * 60:
            self._conn.execute(
                "UPDATE policies SET used_day=0,reset_day=? WHERE principal_id=?",
                (now, principal_id),
            )
        return self._conn.execute(
            "SELECT * FROM policies WHERE principal_id=?", (principal_id,)
        ).fetchone()

    def get_policy(self, principal: dict) -> dict:
        principal_id, name, installation_id = _principal_fields(principal)
        now = self._clock()
        with self._lock, self._conn:
            row = self._policy_row(principal_id, name, installation_id, now)
            if row["agent"] == "":
                self._conn.execute(
                    "UPDATE policies SET agent=?,installation_id=? WHERE principal_id=?",
                    (name, installation_id, principal_id),
                )
                row = self._conn.execute(
                    "SELECT * FROM policies WHERE principal_id=?", (principal_id,)
                ).fetchone()
        return {key: row[key] for key in (
            "principal_id", "agent", "quota_per_min", "quota_per_day", "write_allowed",
            "window_min", "window_day", "used_min", "used_day",
        )}

    def set_policy(self, principal: dict, **kwargs) -> dict:
        principal_id, name, installation_id = _principal_fields(principal)
        allowed = {"quota_per_min", "quota_per_day", "write_allowed"}
        sets: list[str] = []
        args: list[Any] = []
        for key, value in kwargs.items():
            if key not in allowed:
                raise AgentWorkError(f"unknown policy field {key}")
            sets.append(f"{key}=?")
            args.append(value)
        now = self._clock()
        with self._lock, self._conn:
            self._policy_row(principal_id, name, installation_id, now)
            self._conn.execute(
                "UPDATE policies SET agent=?,installation_id=? WHERE principal_id=?",
                (name, installation_id, principal_id),
            )
            if sets:
                self._conn.execute(
                    f"UPDATE policies SET {', '.join(sets)} WHERE principal_id=?",
                    (*args, principal_id),
                )
        return self.get_policy(principal)

    def check_limit(self, principal: dict, write: bool = False) -> None:
        principal_id, name, installation_id = _principal_fields(principal)
        now = self._clock()
        with self._lock, self._conn:
            row = self._policy_row(principal_id, name, installation_id, now)
            self._conn.execute(
                "UPDATE policies SET agent=?,installation_id=? WHERE principal_id=?",
                (name, installation_id, principal_id),
            )
            if write and not row["write_allowed"]:
                raise LimitExceeded(f"principal '{principal_id}' is read-only by policy")
            if row["used_min"] + 1 > row["quota_per_min"]:
                raise LimitExceeded(f"principal '{principal_id}' exceeded per-minute action quota")
            if row["used_day"] + 1 > row["quota_per_day"]:
                raise LimitExceeded(f"principal '{principal_id}' exceeded daily action quota")
            self._conn.execute(
                "UPDATE policies SET used_min=used_min+1,used_day=used_day+1 WHERE principal_id=?",
                (principal_id,),
            )

    def recover(self) -> int:
        changed = 0
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT * FROM actions WHERE status IN ('queued','running','awaiting_approval',"
                "'approved','executing')"
            ).fetchall()
            for row in rows:
                approval = self._conn.execute(
                    "SELECT * FROM approvals WHERE action_id=?", (row["id"],)
                ).fetchone()
                if (
                    row["status"] in {"awaiting_approval", "approved"}
                    and approval is not None
                    and self._clock() >= approval["expires_at"]
                ):
                    self._expire_locked(row, approval)
                    changed += 1
                    continue
                if row["status"] == "awaiting_approval" and approval is not None:
                    if approval["status"] == "pending":
                        continue
                if row["status"] == "approved" and approval is not None:
                    if approval["status"] == "approved":
                        continue
                status = "uncertain" if row["status"] == "executing" else "interrupted"
                self._conn.execute(
                    "UPDATE actions SET status=?,error=?,updated=? WHERE id=?",
                    (status, f"recovered as {status}", self._clock(), row["id"]),
                )
                self._insert_event(
                    row["session_id"], row["principal_id"], "recovery",
                    {"id": row["id"], "previous_status": row["status"], "status": status},
                )
                changed += 1
        return changed

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass


def _stable_key(snapshot: dict) -> str:
    files = [
        [file.get("path"), file.get("size_bytes"), file.get("truncated")]
        for file in snapshot.get("files", [])
    ]
    window = (snapshot.get("desktop") or {}).get("active_window", {})
    key = {
        "files": files,
        "active_window": [window.get("title"), window.get("window_id")],
        "open_windows": len((snapshot.get("desktop") or {}).get("open_windows", [])),
        "has_screenshot": snapshot.get("has_screenshot", False),
    }
    return hashlib.sha256(canonical_json(key).encode("utf-8")).hexdigest()


class LiveDiff:
    def __init__(self, ledger: AgentWorkLedger, session_id: str, principal: dict):
        self.ledger = ledger
        self.session_id = session_id
        self.principal = principal

    def update(self, snapshot: dict) -> dict:
        key = _stable_key(snapshot)
        changed = key != getattr(self, "_last_key", None)
        self._last_key = key
        self.ledger.set_context(
            self.session_id, {"live_last_key": key, "live_changed": changed}, self.principal
        )
        return {"changed": changed, "key": key}

    def diff(self, prev: dict, curr: dict) -> dict:
        prev_files = {f["path"]: f for f in prev.get("files", [])}
        curr_files = {f["path"]: f for f in curr.get("files", [])}
        added = [path for path in curr_files if path not in prev_files]
        removed = [path for path in prev_files if path not in curr_files]
        modified = [
            path for path in curr_files
            if path in prev_files and prev_files[path].get("size_bytes") != curr_files[path].get("size_bytes")
        ]
        prev_window = (prev.get("desktop") or {}).get("active_window", {})
        curr_window = (curr.get("desktop") or {}).get("active_window", {})
        window_changed = (prev_window.get("title"), prev_window.get("window_id")) != (
            curr_window.get("title"), curr_window.get("window_id")
        )
        return {
            "files_added": added,
            "files_removed": removed,
            "files_modified": modified,
            "active_window_changed": window_changed,
            "active_window": curr_window.get("title", ""),
        }


class Verify:
    def __init__(self, controller: Any):
        self.controller = controller

    def file_written(self, rel_path: str, expected_content: str | None = None) -> dict:
        try:
            info = self.controller.workspace.read(rel_path)
            content = info.get("content", "")
            ok = expected_content is None or expected_content in content
            return {"verified": ok, "path": rel_path, "bytes": len(content.encode("utf-8"))}
        except Exception as exc:
            return {"verified": False, "error": str(exc)}

    def browser_state(self) -> dict:
        try:
            browser = self.controller.browser
            if browser._page is None:
                return {"verified": False, "reason": "no_browser"}
            snapshot = browser.snapshot()
            return {
                "verified": True,
                "url": snapshot.get("url"),
                "title": snapshot.get("title"),
                "text_len": len(snapshot.get("text") or ""),
            }
        except Exception as exc:
            return {"verified": False, "error": str(exc)}

    def paste_receipt(self) -> dict:
        try:
            return {"verified": bool(self.controller.last_reply)}
        except Exception:
            return {"verified": False}


class Router:
    def __init__(self, controller: Any):
        self.controller = controller

    def route(self, task: str, requires: list[str] | None = None) -> list[dict]:
        candidates = self.controller.memory.agents(fresh_s=3600)
        if not candidates:
            return []
        required = set(requires or [])
        scored = []
        for agent in candidates:
            capabilities = set(agent.get("capabilities") or [])
            if required and not required.issubset(capabilities):
                continue
            scored.append((len(capabilities & required), -int(agent.get("age_s", 0)), agent))
        scored.sort(reverse=True)
        return [agent for _, _, agent in scored]


class Grounding:
    def __init__(self, controller: Any):
        self.controller = controller

    def browser_a11y(self) -> list[dict]:
        try:
            page = self.controller.browser._page
            if page is None:
                return []
            snapshot = page.accessibility.snapshot()
            out: list[dict] = []

            def walk(node):
                if not isinstance(node, dict):
                    return
                role = node.get("role")
                name = node.get("name")
                if role and name:
                    out.append({
                        "role": role,
                        "text": str(name)[:200],
                        "focused": bool(node.get("focused")),
                    })
                for child in node.get("children", []) if isinstance(node.get("children"), list) else []:
                    walk(child)

            walk(snapshot)
            return out[:100]
        except Exception:
            return []

    def visual_query(self, query: str, live_text: str = "") -> list[dict]:
        query = (query or "").lower()
        hits = []
        for element in self.browser_a11y():
            text = str(element.get("text", "")).lower()
            if query and query in text:
                hits.append({**element, "match": "accessibility"})
        if query and live_text:
            lines = [line.strip() for line in live_text.splitlines() if line.strip()]
            for line in lines[:50]:
                if query in line.lower():
                    hits.append({"role": "text", "text": line[:200], "match": "live_context"})
        return hits[:20]


class ApprovalBridge:
    def __init__(self, ledger: AgentWorkLedger):
        self.ledger = ledger

    @staticmethod
    def _public(row: sqlite3.Row) -> dict:
        approval = dict(row)
        approval["id"] = approval["action_id"]
        approval["semantic_args"] = json.loads(approval["semantic_args_json"])
        approval["expected_postcondition"] = json.loads(approval["expected_postcondition_json"])
        return approval

    def open(
        self,
        action_id: str,
        *,
        expected_postcondition: dict | None = None,
        ttl_s: float = 300.0,
        policy_version: str = "policy-v1",
        adapter_version: str = "workspace-v1",
    ) -> dict:
        expected_postcondition = expected_postcondition or {}
        if not isinstance(expected_postcondition, dict):
            raise AgentWorkError("expected postcondition must be an object")
        if not policy_version:
            raise AgentWorkError("policy version is required")
        now = self.ledger._clock()
        with self.ledger._lock, self.ledger._conn:
            action = self.ledger._conn.execute(
                "SELECT * FROM actions WHERE id=?", (action_id,)
            ).fetchone()
            if action is None:
                raise ActionNotFound("action not found")
            existing = self.ledger._latest_approval_locked(action_id)
            if existing is not None:
                return self._public(existing)
            if action["status"] not in {"running", "awaiting_approval"}:
                raise AgentWorkError("action is not awaiting approval")
            digest = _approval_digest(
                tool=action["tool"],
                semantic_args=json.loads(action["semantic_args_json"]),
                requester_principal_id=action["principal_id"],
                session_id=action["session_id"],
                policy_version=policy_version,
                adapter_version=adapter_version,
                expected_postcondition=expected_postcondition,
            )
            self.ledger._conn.execute(
                "INSERT INTO approvals(action_id,approval_version,requester_principal_id,session_id,tool,"
                "semantic_args_json,digest_sha256,policy_version,adapter_version,"
                "expected_postcondition_json,status,created_at,expires_at) "
                "VALUES(?,1,?,?,?,?,?,?,?,?,'pending',?,?)",
                (action_id, action["principal_id"], action["session_id"], action["tool"],
                 action["semantic_args_json"], digest, policy_version, adapter_version,
                 canonical_json(expected_postcondition), now, now + float(ttl_s)),
            )
            self.ledger._conn.execute(
                "UPDATE actions SET status='awaiting_approval',updated=? WHERE id=?",
                (now, action_id),
            )
            self.ledger._insert_event(
                action["session_id"], action["principal_id"], "approval",
                {"id": action_id, "action_id": action_id, "approval_version": 1, "status": "pending"},
            )
            row = self.ledger._latest_approval_locked(action_id)
        return self._public(row)

    def get(self, action_id: str, principal: dict) -> dict:
        principal_id, _, _ = _principal_fields(principal)
        scopes = set(principal.get("scopes") or [])
        with self.ledger._lock:
            row = self.ledger._latest_approval_locked(action_id)
            if row is None:
                raise ActionNotFound("approval not found")
            if row["requester_principal_id"] != principal_id and not scopes.intersection({"approve", "*"}):
                raise ActionNotFound("approval not found")
        return self._public(row)

    def list_versions(self, action_id: str, principal: dict) -> list[dict]:
        principal_id, _, _ = _principal_fields(principal)
        scopes = set(principal.get("scopes") or [])
        with self.ledger._lock:
            rows = self.ledger._conn.execute(
                "SELECT * FROM approvals WHERE action_id=? ORDER BY approval_version ASC",
                (action_id,),
            ).fetchall()
            if not rows:
                raise ActionNotFound("approval not found")
            if (
                rows[0]["requester_principal_id"] != principal_id
                and not scopes.intersection({"approve", "*"})
            ):
                raise ActionNotFound("approval not found")
        return [self._public(r) for r in rows]

    def revise(
        self,
        action_id: str,
        revised_args: dict,
        reviser: dict,
        *,
        approve: bool = False,
        reason: str | None = None,
        expected_digest: str | None = None,
    ) -> dict:
        reviser_id, _, _ = _principal_fields(reviser)
        if not set(reviser.get("scopes") or []).intersection({"approve", "*"}):
            raise AgentWorkError("approval scope required")
        if not isinstance(revised_args, dict):
            raise AgentWorkError("revised args must be an object")
        if reason is not None:
            reason = str(reason)[:2000]
        now = self.ledger._clock()
        with self.ledger._lock, self.ledger._conn:
            row = self.ledger._latest_approval_locked(action_id)
            if row is None:
                raise ActionNotFound("approval not found")
            if row["requester_principal_id"] == reviser_id:
                raise AgentWorkError("self approval is denied")
            if row["status"] != "pending":
                raise AgentWorkError(f"approval is {row['status']} and cannot be revised")
            if now >= row["expires_at"]:
                action = self.ledger._conn.execute(
                    "SELECT * FROM actions WHERE id=?", (action_id,)
                ).fetchone()
                self.ledger._expire_locked(action, row)
                raise AgentWorkError("approval expired")
            if expected_digest is not None and row["digest_sha256"] != expected_digest:
                raise AgentWorkError("approval digest mismatch (superseded)")
            new_semantic = _semantic_args(revised_args)
            new_semantic_json = canonical_json(new_semantic)
            if new_semantic_json == row["semantic_args_json"]:
                raise AgentWorkError("revised args must differ from current args")
            expected_postcondition = json.loads(row["expected_postcondition_json"])
            new_digest = _approval_digest(
                tool=row["tool"],
                semantic_args=new_semantic,
                requester_principal_id=row["requester_principal_id"],
                session_id=row["session_id"],
                policy_version=row["policy_version"],
                adapter_version=row["adapter_version"],
                expected_postcondition=expected_postcondition,
            )
            old_ver = int(row["approval_version"])
            new_ver = old_ver + 1
            old_digest = row["digest_sha256"]
            new_status = "approved" if approve else "pending"
            action_status = "approved" if approve else "awaiting_approval"
            self.ledger._conn.execute(
                "UPDATE approvals SET status='superseded',decided_at=?,approver_principal_id=?,"
                "decision_reason=?,superseded_by_digest=? "
                "WHERE action_id=? AND approval_version=? AND status='pending'",
                (now, reviser_id, reason or "superseded by revision", new_digest, action_id, old_ver),
            )
            self.ledger._conn.execute(
                "UPDATE actions SET args_json=?,semantic_args_json=?,status=?,updated=? WHERE id=?",
                (canonical_json(revised_args), new_semantic_json, action_status, now, action_id),
            )
            self.ledger._conn.execute(
                "INSERT INTO approvals(action_id,approval_version,requester_principal_id,session_id,tool,"
                "semantic_args_json,digest_sha256,policy_version,adapter_version,"
                "expected_postcondition_json,status,created_at,expires_at,decided_at,"
                "approver_principal_id,decision_reason,superseded_by_digest) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                (
                    action_id, new_ver, row["requester_principal_id"], row["session_id"], row["tool"],
                    new_semantic_json, new_digest, row["policy_version"], row["adapter_version"],
                    row["expected_postcondition_json"], new_status, now, row["expires_at"],
                    now if approve else None, reviser_id if approve else None,
                    reason if approve else None,
                ),
            )
            self.ledger._insert_event(
                row["session_id"], row["requester_principal_id"], "approval",
                {
                    "id": action_id, "action_id": action_id, "status": new_status,
                    "old_version": old_ver, "approval_version": new_ver,
                    "old_digest": old_digest, "digest_sha256": new_digest,
                    "approver_principal_id": reviser_id, "revised": True, "reason": reason,
                },
            )
            new_row = self.ledger._latest_approval_locked(action_id)
        out = self._public(new_row)
        out["superseded_digest"] = old_digest
        return out

    def list_pending(self, principal: dict) -> list[dict]:
        principal_id, _, _ = _principal_fields(principal)
        scopes = set(principal.get("scopes") or [])
        now = self.ledger._clock()
        with self.ledger._lock, self.ledger._conn:
            rows = self.ledger._conn.execute(
                "SELECT * FROM approvals WHERE status IN ('pending','approved') AND expires_at<=?",
                (now,),
            ).fetchall()
            for approval in rows:
                action = self.ledger._conn.execute(
                    "SELECT * FROM actions WHERE id=?", (approval["action_id"],)
                ).fetchone()
                self.ledger._expire_locked(action, approval)
            sql = "SELECT * FROM approvals WHERE status='pending'"
            args: list[Any] = []
            if not scopes.intersection({"approve", "*"}):
                sql += " AND requester_principal_id=?"
                args.append(principal_id)
            sql += " ORDER BY created_at LIMIT 100"
            rows = self.ledger._conn.execute(sql, args).fetchall()
        return [self._public(row) for row in rows]

    def resolve(
        self,
        action_id: str,
        approved: bool,
        approver: dict,
        reason: str | None = None,
        *,
        expected_digest: str | None = None,
    ) -> dict:
        approver_id, _, _ = _principal_fields(approver)
        if not set(approver.get("scopes") or []).intersection({"approve", "*"}):
            raise AgentWorkError("approval scope required")
        if reason is not None:
            reason = str(reason)[:2000]
        now = self.ledger._clock()
        with self.ledger._lock, self.ledger._conn:
            row = self.ledger._latest_approval_locked(action_id)
            if row is None:
                raise ActionNotFound("approval not found")
            if row["requester_principal_id"] == approver_id:
                raise AgentWorkError("self approval is denied")
            if expected_digest is not None and row["digest_sha256"] != expected_digest:
                raise AgentWorkError("approval digest mismatch (superseded)")
            if row["status"] in {"expired", "consumed", "denied", "superseded"}:
                return self._public(row)
            if now >= row["expires_at"]:
                action = self.ledger._conn.execute(
                    "SELECT * FROM actions WHERE id=?", (action_id,)
                ).fetchone()
                self.ledger._expire_locked(action, row)
                return self._public(self.ledger._latest_approval_locked(action_id))
            if row["status"] == "approved":
                if not approved:
                    raise AgentWorkError("approved approval cannot be reversed")
                return self._public(row)
            status = "approved" if approved else "denied"
            self.ledger._conn.execute(
                "UPDATE approvals SET status=?,decided_at=?,approver_principal_id=?,decision_reason=? "
                "WHERE action_id=? AND approval_version=? AND status='pending'",
                (status, now, approver_id, reason, action_id, row["approval_version"]),
            )
            self.ledger._conn.execute(
                "UPDATE actions SET status=?,updated=? WHERE id=? AND status='awaiting_approval'",
                (status, now, action_id),
            )
            self.ledger._insert_event(
                row["session_id"], row["requester_principal_id"], "approval",
                {"id": action_id, "action_id": action_id, "status": status,
                 "approver_principal_id": approver_id, "reason": reason},
            )
            row = self.ledger._latest_approval_locked(action_id)
        return self._public(row)


class AgentWorkspace:
    def __init__(self, controller: Any, ledger: AgentWorkLedger | None = None):
        self.controller = controller
        self.ledger = ledger or AgentWorkLedger()
        self.bridge = ApprovalBridge(self.ledger)
        self.verify = Verify(controller)
        self.router = Router(controller)
        self.grounding = Grounding(controller)
        self._locks: dict[tuple[str, str], LiveDiff] = {}
        self._active: dict[tuple[str, str], str] = {}

    def begin(self, session_id: str, principal: dict, context: dict | None = None) -> dict:
        session = self.ledger.ensure_session(session_id, principal)
        if context:
            existing = session["context"]
            existing.update(context)
            session = self.ledger.set_context(session["session_id"], existing, principal)
        key = (principal["principal_id"], session["session_id"])
        self._locks[key] = LiveDiff(self.ledger, session["session_id"], principal)
        self._active.setdefault(key, "")
        return session

    def track(self, session_id: str, principal: dict, action_id: str) -> None:
        self._active[(principal["principal_id"], session_id)] = action_id

    def current_action(self, session_id: str, principal: dict) -> str:
        return self._active.get((principal["principal_id"], session_id), "")

    def live_diff(self, session_id: str, principal: dict) -> LiveDiff:
        key = (principal["principal_id"], session_id)
        if key not in self._locks:
            self._locks[key] = LiveDiff(self.ledger, session_id, principal)
        return self._locks[key]

    def publish(self, session_id: str, principal: dict, topic: str, payload: dict) -> None:
        self.ledger.publish(session_id, principal, topic, payload)

    def execute(
        self,
        session_id: str,
        principal: dict,
        tool: str,
        args: dict,
        fn: Callable[[], Any],
        *,
        idempotency_key: str | None = None,
        require_approval: bool = False,
        expected_postcondition: dict | None = None,
        policy_version: str = "policy-v1",
        adapter_version: str = "workspace-v1",
        verify_fn: Callable[[], dict] | None = None,
        write: bool = False,
    ) -> dict:
        self.ledger.check_limit(principal, write=write)
        action, is_new = self.ledger.reserve_action(
            session_id, principal, tool, args, idempotency_key=idempotency_key
        )
        self.track(session_id, principal, action["id"])
        if not is_new:
            if action["status"] in _TERMINAL_ACTION:
                return self._envelope(action)
            return self._envelope(action, error="action already exists")
        if require_approval:
            self.ledger.update_progress(action["id"], 0.05, "awaiting approval")
            pending = self.bridge.open(
                action["id"],
                expected_postcondition=expected_postcondition,
                policy_version=policy_version,
                adapter_version=adapter_version,
            )
            return {
                "type": "pending_approval",
                "action_id": action["id"],
                "requires_confirm": True,
                "approval": pending,
                "committed": False,
            }
        try:
            self.ledger.update_progress(action["id"], 0.2, "started")
            if self.ledger.cancel_requested(action["id"]):
                return self._envelope(self.ledger.mark_cancelled(action["id"]))
            result = fn()
            self.ledger.update_progress(action["id"], 0.8, "running")
            receipt = {"result": result}
            if verify_fn is not None:
                receipt["verified"] = verify_fn()
            return self._envelope(self.ledger.complete(action["id"], receipt))
        except ApprovalPending:
            pending = self.bridge.open(
                action["id"],
                expected_postcondition=expected_postcondition,
                policy_version=policy_version,
                adapter_version=adapter_version,
            )
            return {
                "type": "pending_approval",
                "action_id": action["id"],
                "requires_confirm": True,
                "approval": pending,
                "committed": False,
            }
        except Exception as exc:
            return self._envelope(self.ledger.fail(action["id"], str(exc)), error=str(exc))

    def execute_after_approval(
        self,
        action_id: str,
        fn: Callable[[], Any],
        verify_fn: Callable[[], dict] | None = None,
        *,
        principal: dict,
        tool: str | None = None,
        args: dict | None = None,
        session_id: str | None = None,
    ) -> dict:
        action = self.ledger.get_action(action_id, principal)
        if not self.ledger.continuation_matches(
            action_id, principal, tool=tool, args=args, session_id=session_id
        ):
            return self._envelope(action, error="approval continuation denied")
        if action["status"] == "completed":
            return self._envelope(action)
        if action["status"] in _TERMINAL_ACTION:
            return self._envelope(action, error=action["status"])
        if action["status"] != "approved":
            return self._envelope(action, error="approval required")
        action, claimed = self.ledger.claim_approved(
            action_id, principal, tool=tool, args=args, session_id=session_id
        )
        if action["status"] == "completed":
            return self._envelope(action)
        if not claimed:
            return self._envelope(action, error="approval continuation denied")
        try:
            if self.ledger.cancel_requested(action_id):
                return self._envelope(self.ledger.mark_cancelled(action_id), error="cancelled")
            self.ledger.update_progress(action_id, 0.2, "started")
            result = fn()
            self.ledger.update_progress(action_id, 0.8, "running")
            receipt = {"result": result}
            if verify_fn is not None:
                receipt["verified"] = verify_fn()
            return self._envelope(self.ledger.complete(action_id, receipt))
        except Exception as exc:
            return self._envelope(self.ledger.fail(action_id, str(exc)), error=str(exc))

    def _envelope(self, action: dict, error: str | None = None) -> dict:
        payload = {
            "type": "agentwork_result",
            "schema": "agentwork.action.v1",
            "action_id": action["id"],
            "session_id": action.get("session_id"),
            "tool": action.get("tool"),
            "status": action.get("status"),
            "progress": action.get("progress"),
        }
        if not error and not action.get("error") and action.get("receipt") is not None:
            payload["data"] = action["receipt"].get("result")
            if action["receipt"].get("verified") is not None:
                payload["verified"] = action["receipt"]["verified"]
        if error or action.get("error"):
            payload["error"] = error or action.get("error")
        return payload
