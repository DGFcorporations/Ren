# Subsystem Contract: Ren 6-Slice Upgrade Roadmap (S1–S7)

> [!IMPORTANT]
> **User Review Required (`UNDER_REVIEW`):** Three owner decisions remain open in **§9** (`Q1` device pairing, `Q2` gateway channels, `Q3` execution seats). **S2** and **S4** introduce breaking SQLite schema migrations. **No implementation slice starts until status moves to `APPROVED`.**

## 0. Phase 1 Exploration Findings (7-Vector Diagnostic)

- **Architecture & Role:** Reuse beats new — `src/wren/wave3/telemetry.py`, HMAC-SHA256 principal IDs, scoped tokens (`read/write/research/approve/admin/*`), and RFC 8785 JCS durable approvals (`agentwork.py`) already exist; only sealed secrets, skill proposals, Telegram gateway, local scheduler, and opt-in talk persona are genuinely new.
- **Edge Cases:** Handoff rows created before S2 migration have no principal — mark them `legacy:<created_by>`, readable by master/local only, and never claimable remotely.
- **Invariants:** An executed action always matches the latest approved digest; a secret value never appears in any API response, log, trace, audit file, LLM prompt, or handoff.
- **Future Scalability:** Ren's single shared controller is not multi-tenant (`rin-operational-readiness-design.md` §7.2) — the gateway and scheduler must create handoffs or approval cards and never drive the controller directly.
- **Failure Modes:** Gateway network loss degrades to queued with zero resend retries; an unreadable secret store fails closed and denies the action.
- **Neighbor Interactions (2nd Invocation Paths):** Every handoff, approval, and trace change must cover all **three** paths — MCP local dispatch, stdio-to-HTTP proxy, and REST endpoints in `orb_preview.py`; tracing lives server-side (HTTP middleware + server-side MCP dispatch) so proxied calls are never double-counted.
- **Six-Month Sanity:** Drop E2EE device pairing by default (Tailscale/WireGuard already encrypts phone↔workstation; duplicating it adds overengineering and Android blast radius) pending **§9 Q1**; defer JPAF dynamic evolution and ship static opt-in talk tone only.

## 1. Domain & Responsibilities

- **Primary Responsibility:** Add observability, principal-bound accountable handoffs, sealed browser secrets, version-bound editable approval cards, an owner-approved skill-proposal loop, one default-off Telegram gateway with a local scheduler, and an isolated opt-in talk persona to `DGFcorporations/Ren`.
- **Scope Boundary (IN scope):** Slices **S1** through **S7** defined in **§4**.
- **Out of Scope:** Readiness Stage 1B research ledger, Stage 2 AT-SPI cross-app control, shared-controller lease (§7.2), Android APK changes, and outbound MCP client calls.

## 2. Knowledge Boundaries (Encapsulation)

- **Permitted Knowledge:** Authenticated principal metadata from `core/auth.py`; Ren's own data directory (`traces.jsonl`, daily Markdown audit, `secrets` store, `skill-proposals/`, `skills/`, `persona.json`, local schedules file); `AgentWorkLedger` / `ApprovalBridge` public methods; `MemoryStore` public methods.
- **Forbidden Knowledge:** `/home/chandler/Dev/.env` and the OPS vault; the fleet shared skill store (`agents/shared/skills`); GPL-3.0 Lorca source code (clean-room architecture only); raw secret values inside LLM prompts, traces, logs, audit files, or handoffs.

## 3. Strict Prohibitions ("NEVER" Rules)

> [!CAUTION]
> - Ren must **NEVER** read `/home/chandler/Dev/.env` or the vault; Ren's secrets are owner-entered via the local Orb only.
> - Ren must **NEVER** return, log, trace, audit, prompt, or hand off a secret value; only secret names and bound origins may be exposed.
> - Ren must **NEVER** write into `agents/shared/skills` (fleet skill store); Ren skills live strictly in Ren's own data directory and activate only by owner approval.
> - Ren must **NEVER** let the gateway or scheduler execute a mutation; they may only converse, read, create handoffs, or open approval cards resolved on the Orb.
> - Ren must **NEVER** let persona text reach `agent` or `revise` mode, approval summaries, or any security decision.
> - Ren must **NEVER** trust caller-supplied agent names for handoff creator or claimant identity.
> - Ren must **NEVER** send to any network host other than `api.telegram.org` from the gateway; gateway defaults **OFF**.

## 4. Staged Slices & File Blast Radius (`[MODIFY]` / `[NEW]`)

Each slice runs as its own TDD loop, own atomic commit, independent review, and gate check; push only after gate PASS. **Any file not listed below is strictly out of scope.**

### S1 — Trace Wiring (Inkeep pattern, U6a)
- `[MODIFY]` `src/wren/ui/orb_preview.py` — HTTP middleware emitting span (`route`, `principal_id`, `status`, `duration`); `GET /api/traces` restricted to master/local only.
- `[MODIFY]` `src/wren/mcp/server.py` — span per tool in server-side dispatch only (`tool`, `principal_id`, `status`, `duration`; never arguments).
- `[MODIFY]` `src/wren/wave3/telemetry.py` — only if needed for 5 MB log rotation on `traces.jsonl` in Wren's data dir.
- `[MODIFY]` `src/wren/core/auth.py` — register `ren_trace_list` under `admin` scope.
- `[NEW]` `tests/wren/test_trace_wiring.py` — span emission, no-args leakage, admin-only read, no double-counting on proxied calls.

### S2 — Accountable Handoffs + Markdown Audit (KLEX pattern, U4; Readiness Stage 3 §7.1 subset)
- `[MODIFY]` `src/wren/memory/store.py` — add `creator_principal` and `claimant_principal` columns; versioned migration; legacy rows marked `legacy:<created_by>`.
- `[MODIFY]` `src/wren/mcp/server.py` + `src/wren/ui/orb_preview.py` — derive creator/claimant from authenticated principal and capabilities from token metadata across all 3 paths; only claimant may complete.
- `[NEW]` `src/wren/core/audit_md.py` — append-only daily redacted Markdown audit log.
- `[NEW]` `tests/wren/test_handoff_ownership.py` — principal binding, legacy non-claimable remotely, cross-principal complete denied.
- `[MODIFY]` `tests/wren/test_delegation.py` — update only if existing assertions expect caller-supplied identity.

### S3 — Sealed Secrets (Lorca pattern, clean-room — do NOT open or copy GPL-3.0 Lorca source)
- `[NEW]` `src/wren/core/secrets.py` — mode-`0600` store in Wren data dir; exposes names and bound origin only.
- `[MODIFY]` `src/wren/browser/session.py` — resolve `{{secret:NAME}}` strictly at type-time, strictly on the bound origin, inside owned Chromium.
- `[MODIFY]` `src/wren/mcp/server.py` — `ren_secret_request` (opens approval card) and `ren_secret_list` (names only).
- `[MODIFY]` `src/wren/ui/orb_preview.py` — trusted-local Orb entry form (cookie lane only).
- `[MODIFY]` `src/wren/core/auth.py` — scope registration for secret tools.
- `[NEW]` `tests/wren/test_sealed_secrets.py` — negative tests proving secret value is absent from every response, trace, audit line, and log, and wrong-origin resolution fails closed.

### S4 — Editable Review Cards (Lorca pattern, clean-room)
- `[MODIFY]` `src/wren/agentwork.py` — add `ApprovalBridge.revise` (new args → new digest version, old approval → `superseded`); CHECK-constraint migration; requester cannot self-approve revision.
- `[MODIFY]` `src/wren/ui/orb_preview.py` — editable field on Orb approval card.
- `[MODIFY]` `src/wren/mcp/server.py` — `ren_approval_revise` under `approve` scope.
- `[NEW]` `tests/wren/test_approval_revise.py` — digest invalidation, superseded replay rejection, self-approval denial.

### S5 — Skill Proposal Loop (Hermes pattern, MIT)
- `[NEW]` `src/wren/skills/__init__.py`
- `[NEW]` `src/wren/skills/proposals.py` — after a completed action with ≥ 3 receipted steps, draft `SKILL.md` into Wren data dir `skill-proposals/<slug>/` as `DRAFT`; owner approval via S4 card promotes to `skills/`; active skills recalled by FTS keyword into `agent`-mode context.
- `[MODIFY]` `src/wren/llm/elevate.py` — add skill-draft prompt template.
- `[MODIFY]` `src/wren/mcp/server.py` + `src/wren/core/auth.py` — list/read = `read` scope, promote = `approve` scope.
- `[NEW]` `tests/wren/test_skill_proposals.py` — draft-only default, promote requires owner approval, zero writes to `agents/shared/skills`.

### S6 — Telegram Gateway + Local Scheduler (Hermes pattern)
- `[NEW]` `src/wren/gateway/__init__.py`
- `[NEW]` `src/wren/gateway/telegram.py` — long-poll `api.telegram.org` only, allowlisted `chat_id`, dedicated `read` principal, converse/read/handoff-create only, bot token fetched via S3 secret.
- `[NEW]` `src/wren/gateway/scheduler.py` — local schedules file; jobs may only call read tools or create handoffs.
- `[MODIFY]` `src/wren/cli.py` — opt-in flags, default **OFF**.
- `[NEW]` `tests/wren/test_gateway.py` — mocked HTTP only, zero live network calls in tests.

### S7 — Opt-In Talk Persona (JPAF concept, static)
- `[MODIFY]` `src/wren/llm/elevate.py` — optional static tone profile loaded from Wren data dir `persona.json`, applied strictly to `talk` / `brainstorm` modes.
- `[NEW]` `tests/wren/test_persona_isolation.py` — `agent` and `revise` prompts verified byte-identical with persona ON vs OFF.

### Documentation
- `[NEW]` `docs/architecture/ren-upgrade-roadmap.md` — this contract.

## 5. System Invariants

- All **331** baseline tests remain green after every slice.
- `ruff check src tests` passes cleanly after every slice.
- Every slice adds negative assertions verifying fail-closed boundaries.
- No slice reads another slice's private internal state.

## 6. Failure Modes & Degradation

- Migration failure (S2 or S4) → process marks itself `not_ready` per existing startup ordering.
- Telemetry write failure (S1) → drop span silently, never block tool execution.
- Unreadable secret store or origin mismatch (S3) → fail closed, action denied.
- Gateway network loss (S6) → degrade to queued with no resend retry storms.

## 7. Verification & Status Metadata

- **Automated Verification Commands:**
  - `cd /home/chandler/Dev/repos/Ren && .venv/bin/python -m pytest -q tests/wren; echo "pytest_exit=${PIPESTATUS[0]}"` (do not wrap in `timeout`; interpreter emits a pre-existing exit teardown core-dump after pytest completes)
  - `cd /home/chandler/Dev/repos/Ren && .venv/bin/ruff check src tests`
- **Review & Gate:** Independent reviewer ≠ implementer; final gate = `qoder-cli` (PAX shadow).
- **Status:** `UNDER_REVIEW`
- **Branch / Baseline:** `pilot/voice-memory-browser` (`331 passed`)

## 8. Open Owner Decisions

- **Q1 — Device Pairing:** `1A` Drop E2EE pairing, keep sealed secrets *(Recommended)* · `1B` Build E2EE pairing too (adds Android work + new blast radius).
- **Q2 — Gateway Channels:** `2A` Telegram only *(Recommended)* · `2B` Telegram + Discord + Slack.
- **Q3 — Execution Seats:** `3A` Antigravity implements, Devin reviews, qoder-cli gates *(Recommended)* · `3B` Devin implements, Antigravity reviews, qoder-cli gates.
