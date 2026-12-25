# Subsystem Contract: Ren 8-Slice Upgrade Roadmap (S1–S8)

> [!IMPORTANT]
> **Owner Decisions Locked (`1B, 2A, 3A` — `2026-12-20`) | Status: `APPROVED` (`2026-12-20`, owner: `1A`):**
> - **1B:** Build custom E2EE device pairing (**S4**, Workstation + Android, native P-256 ECDH/ECDSA + HKDF-SHA256 + AES-256-GCM, zero new dependencies).
> - **2A:** Telegram-only gateway (**S7**, default OFF).
> - **3A:** Antigravity implements, Devin reviews, `qoder-cli` gates (PAX shadow).
> - **Breaking migrations / expanded scope:** SQLite schema migrations in **S2** and **S5**; Android app scope added in **S4**. Press **Proceed** to move status to `APPROVED` and authorize **S1 (Trace Wiring)**. **No implementation slice starts until `APPROVED`.**

## 0. Phase 1 Exploration Findings (7-Vector Diagnostic)

- **Architecture & Role:** Reuse `wave3/telemetry.py`, `core/auth.py` HMAC principals/scopes, `agentwork.py` durable approvals, and already-installed `cryptography 50.0.2` + Android API 26 native JCA/`AndroidKeyStore` (P-256 ECDH/ECDSA + HKDF-SHA256 + AES-256-GCM — zero new Gradle or Python dependencies).
- **Edge Cases:** Legacy pre-S2 handoffs marked `legacy:<created_by>` (local/master read-only, never claimable remotely); S4 pairing codes are single-use, 120-second TTL, and rejected on replay or clock skew > 60s.
- **Invariants:** Executed action always matches latest approved digest; secret values and raw pairing private keys never appear in any API response, log, trace, audit file, LLM prompt, or handoff; every paired device envelope carries a monotonic counter + AEAD tag bound to device ID and key generation.
- **Future Scalability:** Single shared controller is not multi-tenant (`rin-operational-readiness-design.md` §7.2) — gateway, scheduler, and paired phone actions still route through handoffs/approvals and never bypass confirmation gates.
- **Failure Modes:** Gateway network loss degrades to queued with zero resend storms; unreadable secret store or invalid/revoked device signature/nonce fails closed with HTTP 401/403; S4 unpair immediately revokes device key generation so stolen phones cannot decrypt or submit envelopes.
- **Neighbor Interactions (2nd Invocation Paths):** Every handoff, approval, and trace change covers all three paths (MCP local dispatch, stdio→HTTP proxy, REST in `orb_preview.py`); S4 paired device auth sits alongside existing bearer-token auth in `orb_preview.py` middleware without weakening loopback/proxy-header trust rules (`x-forwarded-for`, `cf-connecting-ip` still strip loopback trust) and maps each paired device to a deterministic `principal_id`.
- **Six-Month Sanity:** Zero external Android crypto libraries (`minSdk = 26` native JCA + `AndroidKeyStore` avoids native JNI rot); clean-room protocol (never copy GPL-3.0 Lorca source); static opt-in talk tone only (JPAF dynamic evolution deferred).

## 1. Domain & Responsibilities

- **Primary Responsibility:** Add observability, principal-bound accountable handoffs, sealed browser secrets, E2EE device pairing (Workstation + Android), version-bound editable approval cards, an owner-approved skill-proposal loop, one default-off Telegram gateway with a local scheduler, and an isolated opt-in talk persona to `DGFcorporations/Ren`.
- **Scope Boundary (IN scope):** Slices **S1–S8** (including Android pairing client in **S4**).
- **Out of Scope:** Readiness Stage 1B research ledger, Stage 2 AT-SPI cross-app control, shared-controller lease (§7.2), outbound MCP client calls, Discord/Slack gateways (locked out by `2A`).

## 2. Knowledge Boundaries (Encapsulation)

- **Permitted Knowledge:** Authenticated principal metadata from `core/auth.py`; Ren's own data directory (`traces.jsonl`, daily Markdown audit, `secrets` store, `pairing` identity/device registry, `skill-proposals/`, `skills/`, `persona.json`, local schedules file); `AgentWorkLedger` / `ApprovalBridge` public methods; `MemoryStore` public methods.
- **Forbidden Knowledge:** shared workstation `.env` files and secret vaults; fleet-shared skill stores; GPL-3.0 Lorca source code (clean-room architecture only); raw secret values or private pairing keys inside LLM prompts, traces, logs, audit files, or handoffs.

## 3. Strict Prohibitions ("NEVER" Rules)

> [!CAUTION]
> - Ren must **NEVER** read a shared workstation `.env` or secret vault; Ren's secrets are owner-entered via the local Orb only.
> - Ren must **NEVER** return, log, trace, audit, prompt, or hand off a secret value; only secret names and bound origins may be exposed.
> - Ren must **NEVER** expose or export the workstation's pairing private key, nor issue a pairing challenge outside the trusted-local Orb cookie lane.
> - Ren must **NEVER** accept an unsigned, replayed, expired, or revoked-generation device envelope, nor copy GPL-3.0 Lorca code (clean-room only).
> - Ren must **NEVER** write into a shared fleet skill store; Ren skills live strictly in Ren's own data directory and activate only by owner approval.
> - Ren must **NEVER** let the gateway or scheduler execute a mutation; they may only converse, read, create handoffs, or open approval cards resolved on the Orb.
> - Ren must **NEVER** let persona text reach `agent` or `revise` mode, approval summaries, or any security decision.
> - Ren must **NEVER** trust caller-supplied agent names for handoff creator or claimant identity.
> - Ren must **NEVER** send to any network host other than `api.telegram.org` from the gateway; gateway defaults **OFF**.

## 4. Staged Slices & File Blast Radius (`[MODIFY]` / `[NEW]`)

Each slice runs as its own TDD loop, own atomic commit, Devin review, and `qoder-cli` gate (PAX shadow); push only after gate PASS. **Any file not listed below is strictly out of scope.**

### S1 — Trace Wiring (Inkeep pattern)
- `[MODIFY]` `src/wren/ui/orb_preview.py` — HTTP middleware span (`route`, `principal_id`, `status`, `duration`); `GET /api/traces` master/local only.
- `[MODIFY]` `src/wren/mcp/server.py` — span per tool in server-side dispatch only (`tool`, `principal_id`, `status`, `duration`; never args).
- `[MODIFY]` `src/wren/wave3/telemetry.py` — 5 MB rotation on `traces.jsonl` in Wren's data dir (only if needed).
- `[MODIFY]` `src/wren/core/auth.py` — register `ren_trace_list` under `admin` scope.
- `[NEW]` `tests/wren/test_trace_wiring.py`.
- `[MODIFY]` `tests/wren/test_delegation.py` + `tests/wren/test_live_context.py` — classify `ren_trace_list` and separate test workspace from `XDG_CONFIG_HOME`.

### S2 — Accountable Handoffs + Daily Markdown Audit (KLEX pattern; Readiness Stage 3 §7.1 subset)
- `[MODIFY]` `src/wren/memory/store.py` — add `creator_principal`, `claimant_principal`; versioned migration; legacy rows marked `legacy:<created_by>`.
- `[MODIFY]` `src/wren/mcp/server.py` + `src/wren/ui/orb_preview.py` — derive identity from authenticated principal and capabilities from token metadata across all 3 paths; only claimant may complete.
- `[NEW]` `src/wren/core/audit_md.py` — append-only daily redacted Markdown audit log.
- `[NEW]` `tests/wren/test_handoff_ownership.py`.
- `[MODIFY]` `tests/wren/test_delegation.py` — only if existing assertions expect caller-supplied identity.

### S3 — Sealed Secrets (Lorca clean-room)
- `[NEW]` `src/wren/core/secrets.py` — mode-`0600` store in Wren data dir; exposes names and bound origin only.
- `[MODIFY]` `src/wren/browser/session.py` — resolve `{{secret:NAME}}` strictly at type-time, strictly on bound origin, inside owned Chromium.
- `[MODIFY]` `src/wren/mcp/server.py` — `ren_secret_request` (approval card) and `ren_secret_list` (names only).
- `[MODIFY]` `src/wren/ui/orb_preview.py` — trusted-local Orb entry form (cookie lane only).
- `[MODIFY]` `src/wren/core/auth.py` — scope registration for secret tools.
- `[NEW]` `tests/wren/test_sealed_secrets.py`.
- `[MODIFY]` `tests/wren/test_delegation.py` — classify `ren_secret_list` and `ren_secret_request`.

### S4 — E2EE Device Pairing — Workstation + Android (Lorca clean-room, owner `1B`; depends on S3)
- `[NEW]` `src/wren/core/pairing.py` — Workstation P-256 identity keypair (mode `0600` in Wren data dir), single-use 120s pairing challenge generator, ECDH P-256 + HKDF-SHA256 + AES-256-GCM envelope open/seal, ECDSA signature verification, per-device registry (`device_id`, `public_key`, `key_generation`, `last_counter`, `revoked_at`), deterministic `principal_id` binding.
- `[MODIFY]` `src/wren/ui/orb_preview.py` — Trusted-local Orb cookie-lane endpoints (`POST /api/pair/challenge`, `GET /api/pair/devices`, `POST /api/pair/revoke`), public handshake completion (`POST /api/pair/complete`), and E2EE envelope middleware/unwrap route for paired mobile clients.
- `[MODIFY]` `src/wren/core/auth.py` — Map verified paired device to scoped `principal_id` (read/converse/handoff; mutations still require confirmation/approval).
- `[NEW]` `android/app/src/main/java/com/dgf/wren/net/WrenE2eeCrypto.kt` — Native Android API 26+ `AndroidKeyStore` P-256 keypair + ECDH + HKDF-SHA256 + AES-256-GCM envelope sealer/verifier (zero new Gradle deps).
- `[MODIFY]` `android/app/src/main/java/com/dgf/wren/net/WrenApiClient.kt` — Pairing handshake call + E2EE envelope transport & monotonic counter header when paired.
- `[MODIFY]` `android/app/src/main/java/com/dgf/wren/MainActivity.kt` + `android/app/src/main/res/layout/activity_main.xml` — Pairing code input, paired device status, and unpair button.
- `[NEW]` `tests/wren/test_device_pairing.py` — Full round-trip encryption/decryption, challenge expiry/single-use, replay rejection, tamper rejection, unpair revocation, and loopback/cookie-lane enforcement tests.

### S5 — Editable Review Cards (Lorca clean-room)
- `[MODIFY]` `src/wren/agentwork.py` — `ApprovalBridge.revise` (new args → new digest version, old approval → `superseded`; CHECK-constraint migration; requester cannot self-approve revision).
- `[MODIFY]` `src/wren/ui/orb_preview.py` — editable field on Orb approval card.
- `[MODIFY]` `src/wren/mcp/server.py` — `ren_approval_revise` under `approve` scope.
- `[NEW]` `tests/wren/test_approval_revise.py`.
- `[MODIFY]` `src/wren/core/auth.py` + `tests/wren/test_delegation.py` + `tests/wren/test_agentwork.py` — register/classify `ren_approval_revise` and update legacy migration `PRAGMA user_version` assertion to `2`.

### S6 — Skill Proposal Loop (Hermes MIT pattern)
- `[NEW]` `src/wren/skills/__init__.py`
- `[NEW]` `src/wren/skills/proposals.py` — after completed action with ≥ 3 receipted steps, draft `SKILL.md` into Wren data dir `skill-proposals/<slug>/` as `DRAFT`; owner approval via S5 card promotes to `skills/`; active skills recalled by FTS keyword into `agent`-mode context.
- `[MODIFY]` `src/wren/llm/elevate.py` — skill-draft prompt template.
- `[MODIFY]` `src/wren/mcp/server.py` + `src/wren/core/auth.py` — list/read = `read`, promote = `approve`.
- `[NEW]` `tests/wren/test_skill_proposals.py`.
- `[MODIFY]` `tests/wren/test_delegation.py` — classify `ren_skill_list`, `ren_skill_read`, `ren_skill_promote`.

### S7 — Telegram Gateway + Local Scheduler (Hermes pattern, Telegram-only per `2A`, default OFF)
- `[NEW]` `src/wren/gateway/__init__.py`
- `[NEW]` `src/wren/gateway/telegram.py` — long-poll `api.telegram.org` only, allowlisted `chat_id`, dedicated `read` principal, converse/read/handoff-create only, bot token fetched via S3 secret.
- `[NEW]` `src/wren/gateway/scheduler.py` — local schedules file; jobs may only call read tools or create handoffs.
- `[MODIFY]` `src/wren/cli.py` — opt-in flags, default **OFF**.
- `[NEW]` `tests/wren/test_gateway.py` — mocked HTTP only, zero live network calls in tests.

### S8 — Opt-In Talk Persona (JPAF static concept)
- `[MODIFY]` `src/wren/llm/elevate.py` — optional static tone profile from Wren data dir `persona.json`, applied strictly to `talk` / `brainstorm` modes.
- `[NEW]` `tests/wren/test_persona_isolation.py` — `agent` and `revise` prompts byte-identical with persona ON vs OFF.

### Documentation
- `[NEW]` `docs/architecture/ren-upgrade-roadmap.md` — canonical repo contract.

## 5. System Invariants

- All **331** baseline tests remain green after every slice.
- `ruff check src tests` passes cleanly after every slice.
- Every slice adds negative assertions verifying fail-closed boundaries.
- No slice reads another slice's private internal state.

## 6. Failure Modes & Degradation

- Migration failure (S2 or S5) → process marks itself `not_ready` per existing startup ordering.
- Telemetry write failure (S1) → drop span silently, never block tool execution.
- Unreadable secret store or origin mismatch (S3) → fail closed, action denied.
- Invalid, replayed, expired, or revoked device envelope (S4) → fail closed with HTTP 401/403.
- Gateway network loss (S7) → degrade to queued with no resend retry storms.

## 7. Verification & Status Metadata

- **Automated Verification Commands:** `pytest -q tests/wren` (capture `PIPESTATUS[0]`, no `timeout` wrapper due to pre-existing interpreter exit teardown) and `ruff check src tests`.
- **Android Build Verification (S4):** Debug APK verified locally with `./gradlew assembleDebug` (Android SDK present; AGP 8.5.0, Kotlin 2.0.0, compileSdk 34; one pre-existing deprecation warning in `WrenAccessibilityService.kt`). GitHub Actions (`.github/workflows/android-apk.yml`) builds the APK in CI. Python↔wire-format crypto contract tests run locally under `pytest`.
- **Review & Gate (`3A`):** Antigravity implements · Devin reviews · `qoder-cli` gates (PAX shadow).
- **Status:** `IMPLEMENTED` (`2026-12-23`, owner: `1A`) · S1–S8 implemented (S1–S6 on origin; S7–S8 local awaiting review/gate).
- **Branch / Baseline:** `pilot/voice-memory-browser` (`331 passed`)

## 8. Locked Owner Decisions (`2026-12-20`)

- **`1B`:** Build custom E2EE device pairing (**S4**, Workstation + Android, native P-256 + AES-256-GCM, zero new deps).
- **`2A`:** Telegram-only gateway (**S7**, default OFF).
- **`3A`:** Antigravity implements, Devin reviews, `qoder-cli` gates (PAX shadow).
- **Final Approval Gate:** Press **Proceed** (or reply `1A`) to flip status to `APPROVED` and begin **S1 (Trace Wiring)**.

## Deterministic ML & Cost

- Baseline: unmeasured — slice completion, test pass rate, and reviewer minutes; no model cost in this contract.
- ML seam: None — encryption, pairing, trace, and slice gates are deterministic security invariants; ML must not enter the security path. Reopen only for non-security triage with labels and a separate approved contract.
- Determinism: fixed slice gates, crypto parameters, and deterministic test checks; no learned model.
- Data & eval: not applicable (no model; keys and envelopes are never features or logs).
- Cost target & measurement: no LLM cost added; quality = slice tests and independent gate pass.
- Fallback: any failed invariant or test blocks the slice; hard security/owner gates stay first.
- Status: off (no ML active in this roadmap).
