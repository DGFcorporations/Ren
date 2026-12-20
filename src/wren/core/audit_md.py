"""Append-only daily redacted Markdown audit log for Ren handoffs and governance events."""

from __future__ import annotations

import os
import re
import threading
from datetime import UTC, datetime
from pathlib import Path

_LOCK = threading.Lock()

_BEARER_RE = re.compile(r"(?i)\bBearer\s+\S+")
_KV_SECRET_RE = re.compile(r"(?i)\b(?:api[_-]?key|token|secret|password)\s*[:=]\s*\S+")
_PREFIX_SECRET_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{10,}|xox[bpas]-[A-Za-z0-9-]{10,})\b"
)


def default_audit_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "wren" / "audit"


def redact_text(text: str) -> str:
    """Redact credential-shaped substrings and neutralize Markdown table injection."""
    s = str(text or "")
    s = _BEARER_RE.sub("Bearer [REDACTED]", s)
    s = _KV_SECRET_RE.sub("[REDACTED]", s)
    s = _PREFIX_SECRET_RE.sub("[REDACTED]", s)
    s = s.replace("\r", " ").replace("\n", " ").replace("|", "/")
    return s.strip()


def _short_principal(principal_id: str) -> str:
    pid = (principal_id or "anonymous").strip()
    if pid.startswith(("local:", "legacy:")):
        return redact_text(pid[:24])
    return redact_text(pid[:12])


def append_audit_entry(
    event: str,
    *,
    principal_id: str,
    actor_name: str,
    summary: str,
    audit_dir: Path | None = None,
    now: datetime | None = None,
) -> Path | None:
    """Append one redacted Markdown table row to today's UTC audit log.

    Fail-open on OSError so audit disk errors never block handoff execution.
    """
    ts = now or datetime.now(UTC)
    target_dir = Path(audit_dir) if audit_dir is not None else default_audit_dir()
    path = target_dir / f"{ts.strftime('%Y-%m-%d')}.md"
    line = (
        f"| {ts.strftime('%H:%M:%SZ')} | {redact_text(event)} "
        f"| {_short_principal(principal_id)} | {redact_text(actor_name)} "
        f"| {redact_text(summary)} |\n"
    )
    with _LOCK:
        try:
            target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            existed = path.exists()
            with path.open("a", encoding="utf-8") as fh:
                if not existed:
                    header = (
                        f"# Wren Audit Log — {ts.strftime('%Y-%m-%d')} (UTC)\n\n"
                        "| Time (UTC) | Event | Principal | Actor | Summary |\n"
                        "|---|---|---|---|---|\n"
                    )
                    fh.write(header)
                fh.write(line)
                fh.flush()
            if not existed:
                os.chmod(path, 0o600)
            return path
        except OSError:
            return None
