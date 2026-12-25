"""Local read/handoff-only scheduler (default OFF, contract S7)."""

from __future__ import annotations

import json
import math
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from wren.core.audit_md import append_audit_entry

ALLOWED_SCHEDULER_ACTIONS = frozenset(
    {"ren_status", "ren_memory_recall", "ren_handoff_list", "ren_handoff_create"}
)


class SchedulerError(ValueError):
    """Raised when a scheduled job definition violates safety rules."""


def default_schedules_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "wren" / "schedules.json"


class LocalScheduler:
    """Runs periodic local jobs strictly restricted to read or handoff-create."""

    def __init__(
        self,
        *,
        schedules_path: Path | None = None,
        memory: Any = None,
        status_fn: Callable[[], dict] | None = None,
        enabled: bool = False,
    ) -> None:
        self.schedules_path = Path(schedules_path) if schedules_path else default_schedules_path()
        self.memory = memory
        self.status_fn = status_fn
        self.enabled = bool(enabled)
        self._last_run: dict[str, float] = {}
        self.principal = {
            "principal_id": "scheduler:local",
            "name": "local-scheduler",
            "scopes": ["read"],
        }

    def validate_job(self, job: dict) -> dict:
        if not isinstance(job, dict):
            raise SchedulerError("Scheduled job must be an object")
        job_id = str(job.get("id") or "").strip()
        action = str(job.get("action") or "").strip()
        raw_interval = job.get("interval_s")
        try:
            interval_s = float(raw_interval) if raw_interval not in (None, "") else 0.0
        except (TypeError, ValueError) as exc:
            raise SchedulerError(
                f"Scheduled job interval_s must be numeric: {raw_interval!r}"
            ) from exc
        args = job.get("args") if isinstance(job.get("args"), dict) else {}
        if not job_id:
            raise SchedulerError("Scheduled job requires an id")
        if action not in ALLOWED_SCHEDULER_ACTIONS:
            raise SchedulerError(f"Scheduled action '{action}' is not allowed")
        if not math.isfinite(interval_s) or interval_s <= 0:
            raise SchedulerError("Scheduled job interval_s must be positive")
        return {"id": job_id, "action": action, "interval_s": interval_s, "args": args}

    def load_jobs(self) -> list[dict]:
        try:
            payload = json.loads(self.schedules_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        jobs = payload.get("jobs") if isinstance(payload, dict) else None
        return jobs if isinstance(jobs, list) else []

    def _run_job(self, job: dict) -> Any:
        action = job["action"]
        args = job["args"]
        if action == "ren_status":
            return self.status_fn() if self.status_fn else {"status": "ready"}
        if action == "ren_memory_recall":
            return self.memory.recall(str(args.get("query") or ""), int(args.get("limit") or 5))
        if action == "ren_handoff_list":
            return self.memory.list_handoffs(args.get("status"), principal=self.principal)
        if action == "ren_handoff_create":
            task = str(args.get("task") or "").strip()
            created = self.memory.create_handoff(
                task,
                args.get("requires") if isinstance(args.get("requires"), list) else [],
                created_by=self.principal["name"],
                creator_principal=self.principal["principal_id"],
            )
            append_audit_entry(
                "scheduler.handoff_create",
                principal_id=self.principal["principal_id"],
                actor_name=self.principal["name"],
                summary=f"job={job['id']} handoff_id={created.get('id')}",
            )
            return created
        raise SchedulerError(f"Scheduled action '{action}' is not allowed")

    def tick(self, now: float | None = None) -> list[dict]:
        if not self.enabled:
            return []
        ts = time.time() if now is None else float(now)
        results: list[dict] = []
        for raw_job in self.load_jobs():
            job_id = str(raw_job.get("id") or "unknown") if isinstance(raw_job, dict) else "unknown"
            try:
                job = self.validate_job(raw_job)
            except SchedulerError as exc:
                last_err = self._last_run.get(job_id)
                if last_err is not None and (ts - last_err) < 60.0:
                    continue
                self._last_run[job_id] = ts
                results.append({"id": job_id, "ok": False, "error": str(exc)})
                continue
            last = self._last_run.get(job["id"])
            if last is not None and (ts - last) < job["interval_s"]:
                continue
            self._last_run[job["id"]] = ts
            try:
                out = self._run_job(job)
                results.append({"id": job["id"], "ok": True, "result": out})
            except Exception as exc:
                results.append({"id": job["id"], "ok": False, "error": str(exc)})
        return results
