"""Ren-local skill proposal loop (Hermes MIT pattern).

All drafts live under ``$XDG_CONFIG_HOME/wren/skill-proposals/<slug>/SKILL.md`` and
promoted active skills live under ``$XDG_CONFIG_HOME/wren/skills/<slug>/SKILL.md``.
This module NEVER reads or writes the fleet shared skill store (``agents/shared/skills``).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from wren.core.audit_md import append_audit_entry, redact_text

MIN_RECEIPTED_STEPS = 3
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


class SkillProposalError(ValueError):
    """Raised on invalid skill slug, missing draft, or unsafe promotion."""


def _wren_config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "wren"


def slugify(title: str) -> str:
    raw = re.sub(r"[^a-z0-9]+", "-", (title or "").strip().lower()).strip("-")
    raw = raw[:64].rstrip("-")
    if not raw or not SLUG_RE.match(raw):
        raise SkillProposalError(f"Invalid skill title/slug: {title!r}")
    return raw


def validate_slug(slug: str) -> str:
    clean = (slug or "").strip().lower()
    if not SLUG_RE.match(clean):
        raise SkillProposalError(f"Invalid skill slug: {slug!r}")
    return clean


def _render_skill_md(action_id: str, title: str, slug: str, steps: list[dict]) -> str:
    ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    safe_title = redact_text(title)
    lines = [
        "---",
        f"name: {slug}",
        f"description: Drafted from completed action {redact_text(action_id)}",
        "status: draft",
        f"source_action: {redact_text(action_id)}",
        f"created_at: {ts}",
        "---",
        "",
        f"# {safe_title}",
        "",
        "## Verified Steps",
        "",
    ]
    for idx, step in enumerate(steps, start=1):
        tool = redact_text(str(step.get("tool") or "step"))
        summary = redact_text(str(step.get("summary") or ""))
        lines.append(f"{idx}. **{tool}** — {summary}")
    lines.append("")
    return "\n".join(lines)


class SkillProposalStore:
    """Drafts, promotes (approval-gated), and FTS5-recalls Ren-local skills."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else _wren_config_dir()
        self.proposals_dir = self.base_dir / "skill-proposals"
        self.active_dir = self.base_dir / "skills"
        self.index_db = self.active_dir / "index.db"
        self._lock = threading.Lock()

    def _safe_child(self, root: Path, slug: str) -> Path:
        clean = validate_slug(slug)
        resolved_root = root.resolve()
        candidate = (root / clean).resolve()
        if candidate.parent != resolved_root:
            raise SkillProposalError("Skill path escapes store root")
        return candidate / "SKILL.md"

    def _ensure_fts(self) -> sqlite3.Connection:
        self.active_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.index_db))
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS skills_fts USING fts5(slug, title, content)"
        )
        return conn

    def _index_active(self, slug: str, title: str, content: str) -> None:
        conn = self._ensure_fts()
        try:
            with conn:
                conn.execute("DELETE FROM skills_fts WHERE slug=?", (slug,))
                conn.execute(
                    "INSERT INTO skills_fts(slug, title, content) VALUES(?,?,?)",
                    (slug, title, content),
                )
        finally:
            conn.close()

    def propose_from_action(
        self,
        action_id: str,
        title: str,
        steps: list[dict],
        *,
        slug: str | None = None,
        draft_text: str | None = None,
    ) -> dict | None:
        """Create a DRAFT SKILL.md only when >= 3 steps carry receipts."""
        receipted = [s for s in (steps or []) if isinstance(s, dict) and s.get("receipt")]
        if len(receipted) < MIN_RECEIPTED_STEPS:
            return None
        clean_slug = validate_slug(slug) if slug else slugify(title)
        target = self._safe_child(self.proposals_dir, clean_slug)
        body = (
            redact_text(draft_text)
            if draft_text
            else _render_skill_md(action_id, title, clean_slug, receipted)
        )
        with self._lock:
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            target.write_text(body, encoding="utf-8")
            os.chmod(target, 0o600)
        return {
            "slug": clean_slug,
            "title": redact_text(title),
            "status": "draft",
            "step_count": len(receipted),
            "source_action": action_id,
        }

    def list_skills(self) -> list[dict]:
        items: list[dict] = []
        for status, root in (("active", self.active_dir), ("draft", self.proposals_dir)):
            if not root.is_dir():
                continue
            for entry in sorted(root.iterdir()):
                skill_md = entry / "SKILL.md"
                if not entry.is_dir() or not skill_md.is_file():
                    continue
                if not SLUG_RE.match(entry.name):
                    continue
                items.append({"slug": entry.name, "status": status})
        return items

    def read_skill(self, slug: str, *, kind: str = "active") -> dict:
        if kind not in {"active", "draft"}:
            raise SkillProposalError("kind must be 'active' or 'draft'")
        root = self.active_dir if kind == "active" else self.proposals_dir
        path = self._safe_child(root, slug)
        if not path.is_file():
            raise SkillProposalError(f"Skill '{slug}' ({kind}) not found")
        return {
            "slug": validate_slug(slug),
            "status": kind,
            "content": path.read_text(encoding="utf-8"),
        }

    def request_promotion(self, slug: str, requester: dict, workspace: Any) -> dict:
        clean_slug = validate_slug(slug)
        draft_path = self._safe_child(self.proposals_dir, clean_slug)
        if not draft_path.is_file():
            raise SkillProposalError(f"Draft skill '{clean_slug}' not found")
        draft_digest = hashlib.sha256(draft_path.read_bytes()).hexdigest()
        session_id = uuid.uuid4().hex
        workspace.begin(session_id, requester, None)
        action, _ = workspace.ledger.reserve_action(
            session_id,
            requester,
            "ren_skill_promote",
            {"slug": clean_slug, "draft_digest": draft_digest},
        )
        approval = workspace.bridge.open(
            action["id"],
            expected_postcondition={
                "type": "skill_promoted",
                "slug": clean_slug,
                "draft_digest": draft_digest,
            },
        )
        append_audit_entry(
            "skill.promote_request",
            principal_id=requester.get("principal_id") or "anonymous",
            actor_name=requester.get("name") or "agent",
            summary=f"slug={clean_slug} action_id={action['id']}",
        )
        return {
            "type": "skill_promotion_pending",
            "slug": clean_slug,
            "action_id": action["id"],
            "approval_id": approval.get("approval_id") or action["id"],
            "session_id": session_id,
        }

    def promote_with_approval(
        self,
        slug: str,
        action_id: str,
        approver: dict,
        workspace: Any,
        *,
        reason: str | None = None,
    ) -> dict:
        clean_slug = validate_slug(slug)
        draft_path = self._safe_child(self.proposals_dir, clean_slug)
        if not draft_path.is_file():
            raise SkillProposalError(f"Draft skill '{clean_slug}' not found")
        with workspace.ledger._lock:
            action_row = workspace.ledger._conn.execute(
                "SELECT * FROM actions WHERE id=?", (action_id,)
            ).fetchone()
            latest_approval = workspace.ledger._conn.execute(
                "SELECT * FROM approvals WHERE action_id=? ORDER BY approval_version DESC LIMIT 1",
                (action_id,),
            ).fetchone()
        if action_row is None:
            raise SkillProposalError(f"Promotion action '{action_id}' not found")
        if action_row["tool"] != "ren_skill_promote":
            raise SkillProposalError(
                f"Promotion action tool mismatch: expected 'ren_skill_promote', got {action_row['tool']!r}"
            )
        semantic_args = json.loads(action_row["semantic_args_json"] or "{}")
        if semantic_args.get("slug") != clean_slug:
            raise SkillProposalError(
                f"Promotion action slug mismatch: expected {clean_slug!r}, got {semantic_args.get('slug')!r}"
            )
        if action_row["status"] == "completed" or (
            latest_approval is not None and latest_approval["status"] == "consumed"
        ):
            raise SkillProposalError("Promotion approval already consumed")
        current_digest = hashlib.sha256(draft_path.read_bytes()).hexdigest()
        expected_digest = semantic_args.get("draft_digest")
        if expected_digest and current_digest != expected_digest:
            raise SkillProposalError("Promotion draft digest mismatch")
        resolved = workspace.bridge.resolve(action_id, True, approver, reason=reason)
        if resolved.get("status") != "approved":
            raise SkillProposalError(f"Promotion approval is {resolved.get('status')}")
        owner_principal = {
            "principal_id": action_row["principal_id"],
            "installation_id": action_row["installation_id"],
            "name": "requester",
            "scopes": ["approve"],
        }
        _, claimed = workspace.ledger.claim_approved(
            action_id,
            owner_principal,
            tool="ren_skill_promote",
            args=semantic_args,
        )
        if not claimed:
            raise SkillProposalError("Promotion approval already consumed or could not be claimed")
        active_path = self._safe_child(self.active_dir, clean_slug)
        raw = draft_path.read_text(encoding="utf-8")
        promoted_body = re.sub(
            r"(?mi)^status:\s*draft\s*$",
            "status: active",
            raw,
            count=1,
        )
        title_match = re.search(r"(?m)^#\s+(.+)$", promoted_body)
        title = title_match.group(1).strip() if title_match else clean_slug
        with self._lock:
            active_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            active_path.write_text(promoted_body, encoding="utf-8")
            os.chmod(active_path, 0o600)
            draft_path.unlink(missing_ok=True)
            try:
                draft_path.parent.rmdir()
            except OSError:
                pass
            self._index_active(clean_slug, title, promoted_body)
        workspace.ledger.complete(
            action_id,
            {"slug": clean_slug, "status": "active", "draft_digest": current_digest},
        )
        append_audit_entry(
            "skill.promote",
            principal_id=approver.get("principal_id") or "anonymous",
            actor_name=approver.get("name") or "approver",
            summary=f"slug={clean_slug} action_id={action_id} status=active",
        )
        return {"slug": clean_slug, "status": "active", "title": title, "action_id": action_id}

    def recall_active(self, query: str, limit: int = 3) -> list[dict]:
        tokens = [t for t in re.findall(r"[A-Za-z0-9]+", query or "") if len(t) >= 2]
        if not tokens or not self.index_db.is_file():
            return []
        fts_query = " OR ".join(tokens[:8])
        conn = self._ensure_fts()
        try:
            rows = conn.execute(
                "SELECT slug, title, content FROM skills_fts WHERE skills_fts MATCH ? "
                "ORDER BY bm25(skills_fts) LIMIT ?",
                (fts_query, max(1, min(10, int(limit)))),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        finally:
            conn.close()
        return [
            {"slug": r["slug"], "title": r["title"], "content": r["content"]}
            for r in rows
        ]
