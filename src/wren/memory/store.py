"""Ren persistent memory — one SQLite file, three tables, zero daemons.

  facts     — durable knowledge: glossary corrections, contacts, preferences.
              FTS5-indexed for recall; facts tagged 'correction' feed the
              deterministic STT correction layer (misspelling -> replacement).
  agents    — capability registry: which remote agents connected, what they
              can do, when they were last seen. Populated via ren_agent_hello.
  handoffs  — the task queue between Ren and remote agents:
              create -> claim -> complete.
  corrections — owner speech-correction log with cause classes and
              use counts (structured, inspectable, never opaque weights).
  correction_events — appended capture/apply/re-parse events for the
              weekly correction-recall metric.

Single file at ~/.config/wren/memory.db (env WREN_MEMORY_DB overrides).
Thread-safe via a write lock; safe for uvicorn worker threads and the MCP
transport's asyncio.to_thread dispatch.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from wren.core.audit_md import redact_text

SCHEMA_VERSION = 3

_SCHEMA = """
CREATE TABLE IF NOT EXISTS facts (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    key     TEXT NOT NULL,
    value   TEXT NOT NULL,
    tags    TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL,
    updated REAL NOT NULL,
    UNIQUE(key)
);
CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(key, value, tags);
CREATE TABLE IF NOT EXISTS agents (
    name         TEXT PRIMARY KEY,
    capabilities TEXT NOT NULL DEFAULT '[]',
    last_seen    REAL NOT NULL,
    principal_id TEXT
);
CREATE TABLE IF NOT EXISTS handoffs (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    task               TEXT NOT NULL,
    requires           TEXT NOT NULL DEFAULT '[]',
    status             TEXT NOT NULL DEFAULT 'open',  -- open | claimed | done | failed
    created_by         TEXT NOT NULL DEFAULT 'ren',
    creator_principal  TEXT,
    claimed_by         TEXT,
    claimant_principal TEXT,
    result             TEXT,
    created            REAL NOT NULL,
    updated            REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS corrections (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    heard     TEXT NOT NULL,
    intended  TEXT NOT NULL,
    cause     TEXT NOT NULL,
    context   TEXT NOT NULL DEFAULT '',
    owner     TEXT NOT NULL DEFAULT 'local',
    created   REAL NOT NULL,
    updated   REAL NOT NULL,
    use_count INTEGER NOT NULL DEFAULT 0,
    last_used REAL,
    UNIQUE(owner, heard)
);
CREATE TABLE IF NOT EXISTS correction_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    correction_id INTEGER,
    kind          TEXT NOT NULL,  -- captured | applied | reparse
    outcome       TEXT NOT NULL DEFAULT '',
    owner         TEXT NOT NULL DEFAULT 'local',
    at            REAL NOT NULL
);
"""


def _clean_correction_field(field: str, value: str, *, required: bool = True) -> str:
    """Scan with the shared redactor and fail closed on credential material."""
    raw = (value or "").strip()
    if not raw:
        if required:
            raise ValueError(f"correction requires non-empty {field}")
        return ""
    redacted = redact_text(raw)
    if "[REDACTED]" in redacted:
        raise ValueError(f"correction {field} contains credential material")
    return redacted


def default_db_path() -> str:
    return os.environ.get("WREN_MEMORY_DB", str(Path.home() / ".config" / "wren" / "memory.db"))


class MemoryStore:
    """Facts + agent registry + handoff queue. All times epoch seconds."""

    def __init__(self, path: str | None = None):
        self.path = path or default_db_path()
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._migrate()

    def _migrate(self) -> None:
        agent_cols = {
            r["name"] for r in self._conn.execute("PRAGMA table_info(agents)").fetchall()
        }
        if "principal_id" not in agent_cols:
            self._conn.execute("ALTER TABLE agents ADD COLUMN principal_id TEXT")
        handoff_cols = {
            r["name"] for r in self._conn.execute("PRAGMA table_info(handoffs)").fetchall()
        }
        if "creator_principal" not in handoff_cols:
            self._conn.execute("ALTER TABLE handoffs ADD COLUMN creator_principal TEXT")
        if "claimant_principal" not in handoff_cols:
            self._conn.execute("ALTER TABLE handoffs ADD COLUMN claimant_principal TEXT")
        self._conn.execute(
            "UPDATE handoffs "
            "SET creator_principal = 'legacy:' || COALESCE(NULLIF(created_by, ''), 'unknown') "
            "WHERE creator_principal IS NULL"
        )
        self._conn.execute(
            "UPDATE handoffs "
            "SET claimant_principal = 'legacy:' || claimed_by "
            "WHERE claimed_by IS NOT NULL AND claimant_principal IS NULL"
        )
        # Legacy 'spell:X' glossary facts move into the inspectable correction log.
        self._conn.execute(
            "INSERT OR IGNORE INTO corrections(heard,intended,cause,context,owner,created,updated) "
            "SELECT lower(replace(key,'spell:','')), value, 'homophone', 'legacy-glossary', "
            "'local', created, updated FROM facts "
            "WHERE key LIKE 'spell:%' AND tags LIKE '%correction%'"
        )
        self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self._conn.commit()

    # ---------------- facts ----------------

    def remember(self, key: str, value: str, tags: str = "") -> dict:
        key, value = (key or "").strip(), (value or "").strip()
        if not key or not value:
            raise ValueError("remember requires non-empty key and value")
        now = time.time()
        with self._lock:
            self._conn.execute(
                "INSERT INTO facts(key,value,tags,created,updated) VALUES(?,?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "tags=excluded.tags, updated=excluded.updated",
                (key.lower(), value, tags, now, now),
            )
            row_id = self._conn.execute(
                "SELECT id FROM facts WHERE key = ?", (key.lower(),)
            ).fetchone()["id"]
            self._conn.execute("DELETE FROM facts_fts WHERE rowid = ?", (row_id,))
            self._conn.execute(
                "INSERT INTO facts_fts(rowid,key,value,tags) VALUES(?,?,?,?)",
                (row_id, key.lower(), value, tags),
            )
            self._conn.commit()
        return {"key": key.lower(), "value": value, "tags": tags}

    def _fts_query(self, query: str) -> str:
        terms = [t for t in re.split(r"[^\w@.\-]+", query) if len(t) > 1]
        return " OR ".join(f'"{t}"' for t in terms) or '""'

    def recall(self, query: str, limit: int = 5) -> list[dict]:
        """FTS over key+value+tags; falls back to substring LIKE on odd input."""
        query = (query or "").strip()
        if not query:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT f.key, f.value, f.tags, f.updated FROM facts f "
                "JOIN facts_fts ON facts_fts.rowid = f.id "
                "WHERE facts_fts MATCH ? ORDER BY rank LIMIT ?",
                (self._fts_query(query), int(limit)),
            ).fetchall()
            if not rows:  # FTS is strict; LIKE is forgiving
                like = f"%{query[:80]}%"
                rows = self._conn.execute(
                    "SELECT key, value, tags, updated FROM facts "
                    "WHERE key LIKE ? OR value LIKE ? OR tags LIKE ? LIMIT ?",
                    (like, like, like, int(limit)),
                ).fetchall()
        return [dict(r) for r in rows]

    def forget(self, key: str) -> bool:
        key = (key or "").strip().lower()
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM facts WHERE key = ?", (key,)
            ).fetchone()
            cur = self._conn.execute("DELETE FROM facts WHERE key = ?", (key,))
            if row:
                self._conn.execute("DELETE FROM facts_fts WHERE rowid = ?", (row["id"],))
            self._conn.commit()
        return cur.rowcount > 0

    def glossary(self) -> dict[str, str]:
        """Facts tagged 'correction' as {misspelling: replacement} — merged into
        the STT correction table so a spoken 'remember X is spelled Y' becomes a
        permanent dictation fix."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, value FROM facts WHERE tags LIKE '%correction%'"
            ).fetchall()
        return {r["key"].removeprefix("spell:"): r["value"] for r in rows}

    def fact_count(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) c FROM facts").fetchone()["c"]

    # ---------------- corrections ----------------

    def add_correction(
        self,
        heard: str,
        intended: str,
        cause: str = "cadence",
        *,
        context: str = "",
        owner: str = "local",
        now: float | None = None,
    ) -> dict:
        """Store or update one owner correction in the inspectable table."""
        heard_clean = _clean_correction_field("heard", heard).lower()
        intended_clean = _clean_correction_field("intended", intended)
        cause_clean = _clean_correction_field("cause", cause).lower()
        context_clean = _clean_correction_field("context", context, required=False)
        owner_clean = _clean_correction_field("owner", owner).lower()
        ts = time.time() if now is None else float(now)
        with self._lock:
            row = self._conn.execute(
                "SELECT id, created FROM corrections WHERE owner=? AND heard=?",
                (owner_clean, heard_clean),
            ).fetchone()
            if row is None:
                cur = self._conn.execute(
                    "INSERT INTO corrections(heard,intended,cause,context,owner,created,updated) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (heard_clean, intended_clean, cause_clean, context_clean, owner_clean, ts, ts),
                )
                cid = int(cur.lastrowid)
                self._conn.execute(
                    "INSERT INTO correction_events(correction_id,kind,outcome,owner,at) "
                    "VALUES(?,?,?,?,?)",
                    (cid, "captured", cause_clean, owner_clean, ts),
                )
            else:
                cid = int(row["id"])
                self._conn.execute(
                    "UPDATE corrections SET intended=?, cause=?, context=?, updated=? WHERE id=?",
                    (intended_clean, cause_clean, context_clean, ts, cid),
                )
            self._conn.commit()
            out = self._conn.execute(
                "SELECT id, heard, intended, cause, context, owner, created, updated, "
                "use_count, last_used FROM corrections WHERE id=?",
                (cid,),
            ).fetchone()
        return dict(out)

    def corrections(self, owner: str = "local", cause: str | None = None) -> list[dict]:
        sql = (
            "SELECT id, heard, intended, cause, context, owner, created, updated, "
            "use_count, last_used FROM corrections WHERE owner=?"
        )
        args: list[Any] = [(owner or "local").lower()]
        if cause:
            sql += " AND cause=?"
            args.append(cause.strip().lower())
        sql += " ORDER BY use_count DESC, id ASC"
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def lookup_correction(self, heard: str, owner: str = "local") -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, heard, intended, cause, context, owner, created, updated, "
                "use_count, last_used FROM corrections WHERE owner=? AND heard=?",
                ((owner or "local").lower(), (heard or "").strip().lower()),
            ).fetchone()
        return dict(row) if row else None

    def update_correction(
        self,
        correction_id: int,
        *,
        intended: str | None = None,
        cause: str | None = None,
        context: str | None = None,
    ) -> dict:
        """Owner edit of one inspectable correction row."""
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM corrections WHERE id=?", (int(correction_id),)
            ).fetchone()
            if row is None:
                raise KeyError(f"correction {correction_id} not found")
            fields: list[str] = []
            args: list[Any] = []
            if intended is not None:
                fields.append("intended=?")
                args.append(_clean_correction_field("intended", intended))
            if cause is not None:
                fields.append("cause=?")
                args.append(_clean_correction_field("cause", cause).lower())
            if context is not None:
                fields.append("context=?")
                args.append(_clean_correction_field("context", context, required=False))
            if fields:
                fields.append("updated=?")
                args.append(time.time())
                args.append(int(correction_id))
                self._conn.execute(
                    f"UPDATE corrections SET {', '.join(fields)} WHERE id=?", args
                )
                self._conn.commit()
            out = self._conn.execute(
                "SELECT id, heard, intended, cause, context, owner, created, updated, "
                "use_count, last_used FROM corrections WHERE id=?",
                (int(correction_id),),
            ).fetchone()
        return dict(out)

    def remove_correction(self, correction_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM corrections WHERE id=?", (int(correction_id),)
            )
            self._conn.execute(
                "DELETE FROM correction_events WHERE correction_id=?", (int(correction_id),)
            )
            self._conn.commit()
        return cur.rowcount > 0

    def correction_table(self, owner: str = "local") -> dict[str, str]:
        """Active {heard: intended} table: legacy glossary facts plus log rows."""
        table = self.glossary()
        for row in self.corrections(owner=owner):
            table[row["heard"].lower()] = row["intended"]
        return table

    def record_correction_event(
        self,
        correction_id: int | None,
        kind: str,
        outcome: str = "",
        *,
        owner: str = "local",
        now: float | None = None,
    ) -> int:
        kind_clean = _clean_correction_field("kind", kind).lower()
        if kind_clean not in {"captured", "applied", "reparse"}:
            raise ValueError(f"unknown correction event kind: {kind}")
        if kind_clean == "applied" and correction_id is None:
            raise ValueError("applied event requires a correction id")
        outcome_clean = _clean_correction_field("outcome", outcome, required=False)[:240]
        owner_clean = _clean_correction_field("owner", owner).lower()
        ts = time.time() if now is None else float(now)
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO correction_events(correction_id,kind,outcome,owner,at) "
                "VALUES(?,?,?,?,?)",
                (correction_id, kind_clean, outcome_clean, owner_clean, ts),
            )
            if kind_clean == "applied" and correction_id is not None:
                self._conn.execute(
                    "UPDATE corrections SET use_count = use_count + 1, last_used=? WHERE id=?",
                    (ts, int(correction_id)),
                )
            self._conn.commit()
        return int(cur.lastrowid)

    def confidence_for(self, term: str, owner: str = "local") -> float:
        """Memory-backed confidence 0.0..1.0 for a critical term."""
        target = (term or "").strip().lower()
        if not target:
            return 0.0
        known: list[str] = []
        for row in self.corrections(owner=owner):
            known.extend([row["heard"].lower(), row["intended"].lower()])
        with self._lock:
            facts = self._conn.execute("SELECT key, value FROM facts").fetchall()
        for fact in facts:
            known.extend([str(fact["key"]).lower(), str(fact["value"]).lower()])
        if target in known:
            return 1.0
        fuzzy = max(
            (difflib.SequenceMatcher(None, target, item).ratio() for item in known),
            default=0.0,
        )
        return round(fuzzy, 3) if fuzzy >= 0.75 else 0.0

    def correction_metrics(
        self,
        *,
        since: float | None = None,
        until: float | None = None,
        owner: str = "local",
    ) -> dict:
        """Weekly correction-recall metric from the event log."""
        end = time.time() if until is None else float(until)
        start = end - 7 * 86400 if since is None else float(since)
        with self._lock:
            rows = self._conn.execute(
                "SELECT kind, COUNT(*) AS c FROM correction_events "
                "WHERE owner=? AND at>=? AND at<=? GROUP BY kind",
                ((owner or "local").lower(), start, end),
            ).fetchall()
        counts = {r["kind"]: int(r["c"]) for r in rows}
        applied = counts.get("applied", 0)
        captured = counts.get("captured", 0)
        reparsed = counts.get("reparse", 0)
        denom = applied + captured
        return {
            "window_start": start,
            "window_end": end,
            "applied": applied,
            "captured": captured,
            "reparsed": reparsed,
            "recall_rate": round(applied / denom, 4) if denom else 0.0,
        }

    # ---------------- agents ----------------

    def upsert_agent(
        self,
        name: str,
        capabilities: list[str] | None = None,
        *,
        principal_id: str | None = None,
    ) -> dict:
        name = (name or "").strip().lower()
        if not name:
            raise ValueError("agent name required")
        caps = capabilities or []
        with self._lock:
            self._conn.execute(
                "INSERT INTO agents(name,capabilities,last_seen,principal_id) VALUES(?,?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET capabilities=excluded.capabilities, "
                "last_seen=excluded.last_seen, "
                "principal_id=COALESCE(excluded.principal_id, agents.principal_id)",
                (name, json.dumps(caps), time.time(), principal_id),
            )
            self._conn.commit()
        return {"name": name, "capabilities": caps, "principal_id": principal_id}

    def capabilities_for_principal(self, principal_id: str) -> list[str]:
        if not principal_id:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT capabilities FROM agents WHERE principal_id = ?",
                (principal_id,),
            ).fetchall()
        caps: set[str] = set()
        for r in rows:
            try:
                items = json.loads(r["capabilities"] or "[]")
            except ValueError:
                continue
            if isinstance(items, list):
                caps.update(str(c) for c in items if isinstance(c, str))
        return sorted(caps)

    def agents(self, fresh_s: float | None = None) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT name, capabilities, last_seen FROM agents ORDER BY last_seen DESC"
            ).fetchall()
        now = time.time()
        out = []
        for r in rows:
            if fresh_s is not None and now - r["last_seen"] > fresh_s:
                continue
            out.append({
                "name": r["name"],
                "capabilities": json.loads(r["capabilities"] or "[]"),
                "age_s": round(now - r["last_seen"], 1),
            })
        return out

    # ---------------- handoffs ----------------

    def create_handoff(
        self,
        task: str,
        requires: list[str] | None = None,
        created_by: str = "ren",
        *,
        creator_principal: str | None = None,
    ) -> dict:
        task = (task or "").strip()
        if not task:
            raise ValueError("handoff requires a task")
        stored_principal = creator_principal or f"local:{created_by or 'ren'}"
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO handoffs("
                "task,requires,status,created_by,creator_principal,created,updated"
                ") VALUES(?,?,'open',?,?,?,?)",
                (task, json.dumps(requires or []), created_by, stored_principal, now, now),
            )
            self._conn.commit()
        return {
            "id": cur.lastrowid,
            "task": task,
            "status": "open",
            "created_by": created_by,
            "creator_principal": stored_principal,
        }

    def claim_handoff(
        self,
        agent: str,
        capabilities: list[str] | None = None,
        *,
        claimant_principal: str | None = None,
        allow_legacy: bool = False,
    ) -> dict | None:
        """Claim the oldest open handoff whose requires are satisfied by the
        agent's trusted capabilities (empty requires = any agent)."""
        agent = (agent or "").strip().lower()
        caps = set(capabilities or [])
        stored_principal = claimant_principal or f"local:{agent or 'agent'}"
        with self._lock:
            sql = (
                "SELECT id, task, requires, creator_principal "
                "FROM handoffs WHERE status='open'"
            )
            if claimant_principal is not None and not allow_legacy:
                sql += " AND (creator_principal IS NULL OR creator_principal NOT LIKE 'legacy:%')"
            sql += " ORDER BY id"
            rows = self._conn.execute(sql).fetchall()
            for r in rows:
                req = set(json.loads(r["requires"] or "[]"))
                if req and not req.issubset(caps):
                    continue
                self._conn.execute(
                    "UPDATE handoffs SET status='claimed', claimed_by=?, "
                    "claimant_principal=?, updated=? WHERE id=? AND status='open'",
                    (agent, stored_principal, time.time(), r["id"]),
                )
                self._conn.commit()
                return {
                    "id": r["id"],
                    "task": r["task"],
                    "requires": sorted(req),
                    "claimed_by": agent,
                    "claimant_principal": stored_principal,
                }
        return None

    def complete_handoff(
        self,
        handoff_id: int,
        result: str,
        ok: bool = True,
        *,
        claimant_principal: str | None = None,
    ) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT status, claimant_principal FROM handoffs WHERE id=?",
                (int(handoff_id),),
            ).fetchone()
            if row is None or row["status"] != "claimed":
                raise ValueError(f"handoff {handoff_id} is not claimed")
            if claimant_principal is not None and row["claimant_principal"] != claimant_principal:
                raise PermissionError(
                    f"handoff {handoff_id} may only be completed by its claimant"
                )
            self._conn.execute(
                "UPDATE handoffs SET status=?, result=?, updated=? "
                "WHERE id=? AND status='claimed'",
                ("done" if ok else "failed", result or "", time.time(), int(handoff_id)),
            )
            self._conn.commit()
        return {"id": int(handoff_id), "status": "done" if ok else "failed"}

    def list_handoffs(
        self,
        status: str | None = None,
        limit: int = 25,
        *,
        principal: dict | None = None,
    ) -> list[dict]:
        is_privileged = (
            principal is None
            or bool(principal.get("local_operator"))
            or ("*" in set(principal.get("scopes") or []))
        )
        sql = (
            "SELECT id, task, requires, status, created_by, creator_principal, "
            "claimed_by, claimant_principal, result, created, updated FROM handoffs"
        )
        clauses: list[str] = []
        args: list[Any] = []
        if status:
            clauses.append("status = ?")
            args.append(status)
        if not is_privileged:
            clauses.append(
                "(creator_principal IS NULL OR creator_principal NOT LIKE 'legacy:%')"
            )
            clauses.append(
                "(claimant_principal IS NULL OR claimant_principal NOT LIKE 'legacy:%')"
            )
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        keys = (
            "id",
            "task",
            "status",
            "created_by",
            "creator_principal",
            "claimed_by",
            "claimant_principal",
            "result",
        )
        return [
            {
                **{k: r[k] for k in keys},
                "requires": json.loads(r["requires"] or "[]"),
                "age_s": round(time.time() - r["created"], 1),
            }
            for r in rows
        ]

    def open_handoff_count(self) -> int:
        with self._lock:
            return self._conn.execute(
                "SELECT COUNT(*) c FROM handoffs WHERE status IN ('open','claimed')"
            ).fetchone()["c"]
