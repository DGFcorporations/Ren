ArtifactMetadata: { RequestFeedback: true, UserFacing: true }

# Subsystem Contract: Stage 1A Trust, Recovery, and Concurrent Conversation

- Status: UNDER_REVIEW
- Date: 2026-11-29
- Parent design: [RIN Operational Readiness Design](../../docs/architecture/rin-operational-readiness-design.md)
- Stage: 1A only
- Authorization boundary: no implementation, commit, or push until this contract is explicitly approved.

> [!IMPORTANT]
> This stage makes remote authority durable and conversation session-isolated. It does not implement research orchestration, egress filtering, AT-SPI, a multi-worker service, or the full Stage 3 fencing subsystem.
>
> **Breaking behavior:** remote `confirm=true` stops being authorization; every remote browser mutation, workspace write, and paste uses a durable independently approved action. Missing/invalid credentials fail closed. Existing name-keyed work and legacy agent credentials are quarantined, not silently reassigned.
>
> **Narrow parent-design amendment included in this contract's blast radius:** the bundled Orb retains a direct local-operator lane over loopback HTTP/WebSocket using a per-process server-issued HttpOnly cookie, exact Host/Origin checks and explicit human confirmation. Stage 1A replaces parent §4.3's blanket “trusted-local control unavailable over HTTP” sentence with this one exception and clarifies §4.6 so anonymous access is limited to the stateless Orb document/static assets and cookie issuance; every state or mutation request requires the local-operator cookie or an authenticated principal. Approving this contract approves that explicit parent amendment; it does not create general loopback trust.

## 0. Phase 1 Exploration Findings (7-Vector Diagnostic)

- **Architecture & Role:** the lowest sufficient rung is four focused modules reused by existing controller/transports: immutable principal derivation, an OS-backed single-Wren lock, pure canonical JSON, and per-principal conversation sessions. Existing AgentWork remains the sole remote action/approval authority; no parallel broker or service is introduced.
- **Edge Cases:** missing/empty Origin, malformed proxy headers, missing or invalid bearer tokens, legacy database rows, approvals expired before restart, approved-unclaimed versus executing actions, replay after completion, same-session concurrent turns, generation failure, duplicate transport calls, and self-approval all require explicit outcomes.
- **Invariants:** rotating a token creates a new principal and never transfers ownership of existing sessions, actions, approvals, policies or handoffs; a session/action has one immutable requester; approval binds requester, semantic arguments, target/postcondition and policy; approval cannot be consumed twice; conversation history is ordered by reserved turn sequence and never shared across principals; generation holds no workstation mutation lease or browser lock.
- **Future Scalability:** one OS-locked Wren process remains the Stage 1A scale boundary. Conversation state is partitioned by principal/session and fenced by per-session locks; no multi-process or multi-worker claim is made. SQLite WAL, busy timeout and schema versioning support the later single-service design.
- **Failure Modes:** lock contention prevents startup; a missing installation key after principals exist is a startup error and never causes silent re-keying; unsafe legacy work cannot continue; failed generation releases only its conversation reservation without corrupting history; expired/denied/consumed approvals fail closed; restart preserves pending and approved-unclaimed work, interrupts other non-executing active work and marks physically executing work `uncertain`; startup never logs credentials.
- **Neighbor Interactions (2nd Invocation Paths):** bypasses exist in REST `/api/paste`, browser/workspace local preview stores, MCP stdio local dispatch, WebSocket direct copy/paste/elevate/live calls, global policy/resolve/status handlers, and two independently created live engines. These paths must converge before any bypass is considered closed. Loopback is not itself trust: anonymous HTTP/WebSocket and global UI endpoints also require a server-issued local capability or authenticated principal.
- **Six-Month Sanity:** retain display names only for presentation; keep one action ledger, one conversation manager and one shared physical-workstation execution domain. Stage 1A does not pretend that separate in-memory draft/browser/workspace locks provide Stage 3 fencing.

### Source evidence anchors

- Name-derived identity and coarse scope gate: `src/wren/core/auth.py:55`, `src/wren/core/auth.py:71`.
- Name-keyed schema, session takeover, early completed replay and recovery: `src/wren/agentwork.py:34`, `src/wren/agentwork.py` (`ensure_session`, `execute_after_approval`, `recover`).
- Global status/cancel/policy/approval handlers: `src/wren/mcp/server.py` (`_handle_work_status`, `_handle_work_cancel`, `_handle_work_approvals`, `_handle_work_resolve`).
- Invalid-token local fallback and lease extension: `src/wren/mcp/http.py`.
- Global conversation/history and remote lease: `src/wren/core/controller.py:54`, `src/wren/core/controller.py:64`, `src/wren/core/controller.py:581`, `src/wren/core/controller.py:612`.
- Separate live engine/history: `src/wren/core/live_context.py`; duplicate construction in `src/wren/ui/orb_preview.py:1259`.
- Direct REST/WebSocket mutations and remote-yield conversation: `src/wren/ui/orb_preview.py:1289`, `src/wren/ui/orb_preview.py:1511`, `src/wren/ui/orb_preview.py:1805`, `src/wren/ui/orb_preview.py:1902`.
- Separate browser/workspace approval stores: `src/wren/browser/session.py:85`, `src/wren/bridge/workspace.py:77`.
- Self-created paste approval: `src/wren/core/controller.py:406`; global unlocked draft store: `src/wren/core/buffer.py:66`.
- Startup token printing and unlocked controller construction: `src/wren/cli.py`.

## 1. Domain & Responsibilities

### Primary responsibility

Establish authenticated, durable and recoverable authority for remote work while allowing isolated conversations to proceed concurrently with one serialized physical-workstation execution domain.

### In scope

- Immutable principal IDs and scope classification (`read`, `write`, `research`, `approve`, `admin`, master `*`).
- Protected installation key, fail-closed token resolution, legacy quarantine and scope tests for every registered MCP tool.
- Principal/session/action ownership and policy isolation in AgentWork.
- Durable approval records, JCS semantic digest, independent decision, atomic claim/decision/event transitions and restart recovery.
- HTTP MCP, REST, WebSocket and stdio trust-boundary enforcement.
- One Wren process/data-directory lock and startup-before-controller/recovery ordering.
- One conversation manager shared by controller, live conversation, REST, MCP, WebSocket and stdio fallback paths.
- Ordered, isolated, concurrent conversation turns with immutable generation context and without implicit mutation intents.
- Routing remote browser mutation, workspace write and paste through AgentWork; a narrowly scoped local-operator capability preserves explicit human physical actions in the bundled Orb.
- Removing master-token printing from normal startup.

### Out of scope

- Research runs, web gateway/proxy, DNS pinning and citation drafting (Stage 1B).
- AT-SPI, Chromium/gedit/Evolution certification and provider fencing (Stage 2).
- Full shared-controller generation fencing, handoff ownership, multi-agent scheduling, systemd/CI/observability certification (Stage 3).
- Conversation persistence across Wren restarts, outbound MCP, authenticated web accounts, form submission, purchases or sending.

## 2. Knowledge Boundaries (Encapsulation)

- `identity.py` may read the protected installation key and token metadata; it returns principal metadata and never raw tokens in logs/results.
- `runtime_lock.py` knows only the Wren data/config directory and OS advisory-lock primitive; it does not open AgentWork or mutate controller state.
- `canonical.py` is a pure RFC 8785 JCS serializer for JSON-compatible approval values; it performs no I/O and knows no authority.
- `conversation.py` knows principal/session identity, turn IDs, bounded history, TTL and a generation callback; it does not know browser, clipboard, targets, approval decisions or SQLite.
- AgentWork owns durable sessions/actions/approvals/events/policies. Transports authenticate and delegate; they do not implement alternate approval semantics.
- Controller owns generation and local operator workflows; conversation manager owns only conversation ordering/history.
- Browser/workspace/buffer providers expose capabilities and exact execution/readback; remote authority decisions remain in AgentWork.
- No module may infer identity from a request-body `agent`, a display name, loopback alone, or an exception fallback.

## 3. Strict Prohibitions ("NEVER" Rules)

> [!CAUTION]
> - NEVER resolve authority from caller-supplied names, capabilities or body identity.
> - NEVER reassign an existing session or action to another principal, including after token rotation.
> - NEVER mint a replacement installation key after any principal exists; missing or unreadable key material is a startup error.
> - NEVER store more than one approval row for an `action_id` or treat a second approval identifier as independent authority.
> - NEVER let a requester approve their own action, including through a second token with the same principal.
> - NEVER treat `confirm=true`, a browser/workspace preview ID, or a DraftBuffer approval ID as independent remote authority.
> - NEVER return completed replay data before checking requester, tool, semantic arguments, session and approval binding.
> - NEVER execute a browser/workspace approval ID directly from a provider's in-memory `_pending` store.
> - NEVER fall back to local/master authority after missing, malformed, unknown or invalid remote credentials.
- NEVER treat loopback, `--trusted-local`, or a successful HTTP self-call as identity; stdio also requires a resolved credential.
- NEVER construct an exception-driven local provider, snapshotter or conversation engine as an HTTP-failure fallback.
> - NEVER print the master token during startup/service operation; explicit TTY-only `ren auth show-token` is the sole reveal command.
> - NEVER construct controller/providers or start transports before the Wren lock is held and AgentWork migration/recovery completes.
> - NEVER hold the workstation lease or browser lock while generating a conversation reply.
> - NEVER execute a mutation merely because conversation text appears to request it; return guidance or an explicit preview/proposal path.
> - NEVER share conversation history, reservations, last reply or attachments across principal IDs.
> - NEVER claim Stage 3 full shared-state fencing from this stage's OS lock and browser lock alone.

## 4. Boundary Schemas & Data Contracts

### 4.1 Authenticated principal

```text
Principal = {
  principal_id: lowercase 64-char hex,
  name: non-empty lowercase display label,
  scopes: subset[read, write, research, approve, admin, *],
  installation_id: lowercase 32-char hex
}
```

- Derivation: `HMAC-SHA256(installation_key, "wren-principal-v1\0" || token)`.
- Installation key: 32 random bytes, mode `0600`, stable under Wren's config/data directory. A fresh installation may create it atomically only when no principal records exist. Failure to create/read it safely prevents authenticated remote startup. If any principal record exists, a missing, malformed, wrong-permission or unreadable key is a startup error; the process MUST NOT generate a replacement key or silently re-key existing principals.
- Token rotation is credential issuance, not principal migration: a different token resolves to a different principal ID and receives no ownership of the prior principal's sessions, actions, approvals, policies or handoffs. Ownership transfer, if ever required, is a separate explicit audited admin operation outside Stage 1A.
- Display labels may repeat; principal IDs may not be treated as display labels.
- Existing agent-token files without an explicit schema version, installation binding, principal ID and scopes are quarantined. Those credentials cannot authenticate until an administrator explicitly reissues them with fresh scopes; no missing-scope `*` fallback is permitted. The master token remains valid and resolves to master `*`.
- `read` permits only explicitly classified reads, including pure `ren_converse`/`ren_live_converse` after remote mutation intents are denied. `write` permits approved writes but not approval/admin operations. `research` is reserved for Stage 1B coordinator policy and cannot invoke raw mutations. `approve` permits decisions but grants no mutation execution by itself. `admin` permits administration but not implicit self-approval. Master `*` remains subject to ownership, replay and self-approval invariants.
- Anonymous loopback requests without credentials are denied, except `GET /` and static Orb assets on an exact allowed Host, which contain no user state and set the local cookie. A per-process local-operator capability is generated server-side and delivered only as an HttpOnly, SameSite=Strict, host-only cookie when the bundled Orb document is served on loopback. Browser API and WebSocket requests send it automatically; JavaScript cannot read it. It is accepted only on loopback with an exact allowed Host, no proxy headers and an exact same-origin Origin on state-changing requests, never from a body/query/header or non-loopback client. It authorizes only the local-operator lane and cannot approve an agent's action.
- A request with proxy headers is remote and must authenticate. Stdio requires both explicit `--trusted-local` and a resolved credential supplied through `WREN_STDIO_TOKEN`; the launch assertion alone grants no authority. The token is propagated to HTTP or in-process dispatch, never logged, and never uses the Orb local lane. Untrusted stdio or missing/invalid credentials are denied.

### 4.2 Conversation turn

```text
StartTurn = {
  principal_id: lowercase hex64,
  session_id: non-empty string,
  text: non-empty string,
  source: orb | voice | mcp | live | stdio,
  speak: bool = false,
  attachments: bounded metadata list = []
}
TurnResult = {
  turn_id: lowercase hex32,
  sequence: positive integer,
  text: non-empty string,
  history: bounded list,
  requires_confirm: bool
}
TurnBusy = { code: "conversation_busy", session_id, active_turn_id }
```

- Session key is `(principal_id, session_id)`; missing session IDs receive a generated ID and are returned.
- One generation per session is allowed. A second same-session turn fails immediately with `conversation_busy`; distinct sessions run concurrently.
- Reserve monotonically increasing sequence and turn ID before generation. Commit user/assistant pair by turn ID only after success. On failure, reserve a failed outcome/release reservation and do not append an assistant turn; a later turn must not see a phantom reply.
- History is bounded to the existing 20-turn scale and prompt TTL remains 900 seconds. Expiration affects prompt inclusion, not ownership.
- No conversation durability across process restart is promised.
- Mutation-capable intents do not execute inside a remote turn. Memory/handoff/clipboard intents are denied remotely with guidance to the explicit scoped tool; the local-operator lane retains existing intent behavior under the controller state lock. Any browser/workspace/clipboard/paste mutation requires its normal execution path.

### 4.3 Durable approval

```text
Approval = {
  id: lowercase hex32,  // wire alias; always equals action_id
  action_id: lowercase hex32,  // sole primary key; exactly one row per action
  requester_principal_id: lowercase hex64,
  session_id: string,
  tool: registered tool name,
  semantic_args_json: canonical JSON object,
  digest_sha256: lowercase hex64,
  policy_version: non-empty string,
  adapter_version: string,
  expected_postcondition_json: canonical JSON object,
  status: pending | approved | denied | expired | consumed,
  created_at: epoch seconds,
  expires_at: epoch seconds,
  decided_at: epoch seconds | null,
  approver_principal_id: lowercase hex64 | null,
  decision_reason: bounded string | null
}
```

- The durable table has exactly one row per `action_id`; `action_id` is the primary key and foreign key to `actions.id`. The API's `id` is a compatibility alias equal to `action_id`, never an independent identifier.
- `status` is `pending | approved | denied | expired | consumed`. Stage 1A explicitly extends the parent §4.3 approval CHECK list with `consumed`; transition to `consumed` is atomic with the action's completed transition and receipt/event. Foreign keys and CHECK constraints enforce requester/action consistency, one row per action, distinct requester/approver, and legal decided-state combinations.
- Digest is SHA-256 over RFC 8785 JCS UTF-8 output of tool, semantic arguments, requester, session, policy/version, adapter version and expected postcondition.
- Continuation-only fields (`work`, `action_id`, `confirm`, `approval_id`, `session_id`) are excluded from semantic arguments only after their required bindings are checked.
- Requester and approver must differ. Decision requires authenticated `approve` or `*`.
- Approval never expands execution authority. Remote execution requires the original requester principal/session, exact tool/digest, the tool's own scope and `approved` state. `write` alone cannot approve; the parent design's `research` artifact-save exception belongs to Stage 1B and is not added to raw tool policy in Stage 1A.
- Browser and workspace proposals returned to remote callers are AgentWork approval envelopes, not provider-local capabilities.

### 4.4 Transport outcomes

- Missing/invalid remote credential: HTTP 401; WebSocket close 1008; stdio/MCP structured authorization error. No authority fallback.
- Insufficient scope: HTTP 403 or MCP scope-denied result; no execution or state mutation.
- Non-owner status/cancel/poll/receipt/policy access: not-found-style denial without leaking another principal's data.
- Unknown/mismatched/replayed continuation: structured denial; exact completed idempotent replay returns the original receipt without re-execution.
- Local physical browser/file/paste actions require the local-operator capability and explicit human confirmation. The capability is limited to the bundled Orb's loopback/Host/Origin boundary and cannot be used over MCP/stdio or by an authenticated remote principal. Same-origin browser requests bearing only an agent token remain remote and require durable independent approval.

### 4.5 Remote mutation request changes

- Browser/workspace keep existing request fields but add `work: bool = false`, `action_id: string | null`, `session_id: string | null`; `approval_id` remains accepted as the durable AgentWork approval identifier.
- Paste adds a JSON body with `work`, `action_id`, `approval_id`, `session_id`; no-body local UI paste remains a local-operator action only.
- MCP tool schemas expose continuation fields with `additionalProperties: false` where schemas are declared.
- Existing local preview/commit APIs remain local-only; they are never selected by a remote authenticated principal.

### 4.6 Endpoint and generation-context classification

| Surface | Identity | Permitted state |
|---|---|---|
| `/api/status`, `/api/conversation/clear`, `/api/live/history`, `/api/screen/phone` | Local-operator capability only | Global draft/reply/history/phone state |
| Same endpoints with agent bearer token | Authenticated principal | Owner-scoped action/conversation summary only; global draft, reply, history and phone content are omitted; global clear/push is denied |
| `/api/converse`, `/api/live/converse` | Local capability or authenticated principal with `read` scope | Only that principal/session history and immutable allowed context |
| `/api/browser/act`, `/api/workspace/write`, `/api/paste` mutation | Local capability **or** authenticated remote principal | Local explicit-confirm lane **or** durable AgentWork lane, never both |
| WebSocket `/ws/connect` | Local-operator cookie or authenticated principal; same-origin Origin and Host checks remain mandatory | Owner-scoped commands/history; global commands require local capability |
| MCP HTTP/stdio | Authenticated principal; stdio local only with `--trusted-local` | Explicit tool scope plus ownership/approval checks |

- Remote conversation generation receives only its own session history and explicitly attached content. It must not read global `last_reply`, draft text, active target, phone screen, primary selection, persistent memory, connected-agent registry or clipboard.
- Remote live conversation rejects ambient screenshot/window/recent-file/discovery controls and server-side file paths. It accepts at most four caller-supplied attachments, each at most 64 KiB, 256 KiB total, with validated metadata and text content passed through the shared turn contract; no attachment path is opened by the server.
- Local-operator generation may receive desktop/phone/primary-selection/memory context, but those values are copied into an immutable snapshot under a short controller state lock before generation. The lock is released before LLM work and is not the workstation mutation lease.
- Remote memory, handoff, clipboard-edit and other mutating intents are denied with guidance to call the explicit scoped tool. Local-operator intents retain existing behavior and serialize shared-state mutation with the same short controller state lock.
- `last_reply`, global UI history and draft status remain local-operator presentation state; remote clients receive turn results/history from their conversation session instead.

## 5. File Blast Radius (`[MODIFY]` / `[NEW]` / `[DELETE]`)

Any file not listed here is strictly out of scope. Any newly discovered required file stops implementation for a contract amendment.

### Trust and runtime primitives

#### [NEW] `src/wren/core/identity.py`
- Protected installation key, immutable principal derivation and safe principal serialization.

#### [NEW] `src/wren/core/runtime_lock.py`
- Single-process advisory lock for the Wren data/config directory, with deterministic acquire/release behavior.

#### [NEW] `src/wren/core/canonical.py`
- Pure RFC 8785 JSON Canonicalization Scheme serialization for approval digests, including number and Unicode edge cases.

#### [MODIFY] `src/wren/core/auth.py`
- Principal IDs, safe identity resolution, explicit scopes and exhaustive MCP tool/operation classification.

### Durable authority and local providers

#### [MODIFY] `src/wren/agentwork.py`
- Versioned migration, foreign keys/checks, principal ownership, durable approvals, JCS digest, atomic decisions/claims/events, replay binding and recovery.

#### [MODIFY] `src/wren/core/buffer.py`
- Lock shared draft state and prevent local draft approvals from authorizing remote paste.

#### [MODIFY] `src/wren/core/controller.py`
- Principal/session-aware conversation facade, local-versus-remote mutation separation, safe paste path and startup-compatible construction. Construction acquires or joins the process runtime lock before opening memory, AgentWork or providers, and exposes the owning lease for app verification.

#### [MODIFY] `src/wren/browser/session.py`
- Remove provider-local remote authority; expose durable proposal envelopes and exact action/readback capabilities.

#### [MODIFY] `src/wren/bridge/workspace.py`
- Remove provider-local remote authority; preserve confinement/secret policy while exposing durable proposal envelopes.

### Conversation and transports

#### [NEW] `src/wren/core/conversation.py`
- Per-principal/session ordered turn reservations, bounded history, generation failure cleanup and no workstation locking.

#### [MODIFY] `src/wren/core/live_context.py`
- Delegate history/turn ordering to the shared manager; preserve snapshot attachment behavior.

#### [MODIFY] `src/wren/mcp/server.py`
- Consume authenticated principal context, enforce ownership, route durable continuations, unify local live engine, implement `--trusted-local` plus `WREN_STDIO_TOKEN` at the actual stdio `main()` entry point, propagate that identity to HTTP/in-process dispatch, delete exception-driven local-provider/engine construction and remove self-confirming remote paths.

#### [MODIFY] `src/wren/mcp/http.py`
- Fail closed, principal-aware sessions and mutation-only lease handling; conversation/read requests do not acquire/extend the workstation lease.

#### [MODIFY] `src/wren/ui/orb_preview.py`
- Principal-aware REST/WebSocket authorization, durable remote mutation routing, async offloading of blocking work, one live engine and conversation concurrency during remote work. App creation verifies the supplied controller's owning runtime lease, or constructs a controller that acquires it before any state/provider initialization; it releases only a lease it owns at lifespan shutdown.

#### [MODIFY] `src/wren/cli.py`
- Lock/migrate/recover before controller/transports, integrate trusted-local mode where CLI launches MCP, and remove startup token printing.

### Architecture record

#### [MODIFY] `docs/architecture/rin-operational-readiness-design.md`
- Record this exact contract link, its review digest and owner approval status; do not expand later stages.
- Amend §4.1 only to restate that token rotation creates a new principal without ownership transfer and that a missing installation key after principals exist is a startup error, never silent re-keying.
- Amend §4.3 to make `action_id` the sole approval-row primary key, define API `id` as an equal alias, and add `consumed` to the approval status CHECK with an atomic approved-to-consumed/completed transition.
- Amend §4.3 and §4.6 together to retain exactly one direct local-operator HTTP/WebSocket exception: the bundled Orb's per-process HttpOnly loopback cookie, exact Host/Origin/no-proxy checks and explicit human confirmation. Anonymous requests may obtain only `GET /` and static Orb assets; every state/mutation request requires that cookie or an authenticated bearer principal. The cookie never authorizes agent approval and is unavailable to MCP/stdio.
- Retain §4.4's pending and approved-unclaimed restart semantics; Stage 1A supersedes the conflicting general recovery sentence in `safety-boundaries.md` as declared below.

#### [MODIFY] `docs/architecture/safety-boundaries.md`
- Preserve all Stage 0 boundary rules and evidence. Replace only §7's general recovery sentence with the Stage 1A rule: pending and approved-unclaimed actions survive restart; other non-executing active actions become `interrupted`; executing actions become `uncertain`; every transition emits a durable recovery event. Record that this is an explicit Stage 1A supersession, not a retroactive change to the Stage 0 audit.

### Automated tests

#### [NEW] `tests/wren/test_identity.py`
- Principal derivation and duplicate display names; a rotated token creates a different principal and cannot access or continue the old principal's work; missing/unsafe key after principals exist fails startup without creating a replacement; key permissions/failure, scope matrix and fail-closed resolution.

#### [NEW] `tests/wren/test_runtime_lock.py`
- Same-directory exclusion, release, crash/process-loss behavior and startup ordering integration.

#### [NEW] `tests/wren/test_conversation.py`
- Principal isolation, same-session busy, ordered turns, concurrent distinct sessions, generation failure, TTL/bounds and no workstation/browser lock.

#### [MODIFY] `tests/wren/test_auth_token.py`
- Updated identity assertions and credential edge cases.

#### [MODIFY] `tests/wren/test_agentwork.py`
- RFC 8785 vectors, migration/quarantine, ownership, approval lifecycle/digest, atomic replay, restart recovery and event invariants.

#### [MODIFY] `tests/wren/test_delegation.py`
- Principal-aware exact identity assertions and all registered MCP tool classifications.

#### [MODIFY] `tests/wren/test_mcp_http.py`
- Invalid-token denial, principal/session binding, stdio trust and no lease acquisition for conversation/read calls.

#### [MODIFY] `tests/wren/test_orb_ui.py`
- REST/WebSocket fail-closed identity, HttpOnly local-cookie issuance/use, browser WebSocket authentication, remote durable paste/browser/workspace paths, local UI compatibility and event-loop responsiveness.

#### [MODIFY] `tests/wren/test_connect_api.py`
- Anonymous loopback denial, authenticated connection behavior and local-cookie compatibility.

#### [MODIFY] `tests/wren/test_file_ingest_api.py`
- Local-cookie authentication for file APIs and remote denial without credentials.

#### [MODIFY] `tests/wren/test_remote_yield.py`
- Conversation remains available during remote work; only shared-state/physical operations contend.

#### [MODIFY] `tests/wren/test_live_context.py`
- Shared manager behavior, ordered history and failed-turn cleanup.

#### [MODIFY] `tests/wren/test_buffer.py`
- Draft concurrency and rejection of remote use of local approval capabilities.

#### [MODIFY] `tests/wren/test_ren_agent.py`
- Browser/workspace durable remote proposals and absence of provider-local remote execution.

#### [MODIFY] `tests/wren/test_cli_hotkey.py`
- Startup lock/recovery ordering, no token printing and trusted-local behavior.

### [DELETE]

None. Removal is limited to obsolete in-memory authority branches inside listed files; public local preview/commit behavior is retained with an explicit trust boundary.

## 6. System Invariants (Must ALWAYS Be True)

- **Pre-condition:** only one Wren process holds the data-directory lock before databases, providers or transports initialize.
- **Pre-condition:** every remote caller has a resolved immutable principal and required scope before handler dispatch.
- **Invariant:** session/action/approval requester identity and semantic digest never change after creation.
- **Invariant:** legacy name-keyed rows are quarantined as `legacy:<old-name>` and cannot be remotely continued.
- **Invariant:** pending and approved-unclaimed actions and their approvals survive restart and remain exactly continuable; other non-executing active actions recover as `interrupted`; executing actions recover as `uncertain`; recovery emits durable events in the same transaction.
- **Invariant:** action transition, approval transition and audit event commit atomically; no action executes from a merely in-memory decision.
- **Invariant:** exactly one execution occurs for a valid approved action, including repeated/replayed calls.
- **Invariant:** self-approval is denied even when the second token resolves to the same principal.
- **Invariant:** conversation state is keyed by immutable principal and session; turn sequence is monotonic and successful history commits are ordered.
- **Invariant:** generation holds neither the workstation lease nor browser lock, and conversation does not implicitly mutate browser, workspace, clipboard or targets.
- **Invariant:** remote generation reads no global desktop, draft, clipboard, phone, memory or agent-registry state; any local context is an immutable pre-generation snapshot.
- **Post-condition:** every remote physical mutation has a durable approval/receipt trail and exact readback or an explicit failed/uncertain outcome. URL/title, pointer motion, scroll position or a paste shortcut alone are not proof of an intended semantic effect.

## 7. Failure Modes & Degradation

- **Lock unavailable:** refuse startup with a clear single-instance error; do not run unlocked.
- **Unsafe/missing installation key:** refuse authenticated remote startup. On a fresh installation with no principal records, create the key atomically with mode `0600`; once any principal exists, missing/malformed/wrong-permission/unreadable key material is a startup error and MUST NOT cause replacement-key generation.
- **Migration or recovery failure:** leave the process `not_ready`, emit no readiness success, and do not construct the controller/providers or start HTTP/MCP transports. Startup order is lock → open/migrate both databases → rebuild approvals → recover → initialize controller/providers → start transports → mark ready.
- **Legacy database:** migrate supported rows, quarantine unsupported ownership, preserve source data, emit migration/recovery events; never guess ownership.
- **Expired approval:** persist `expired` once; deny continuation without execution.
- **Denied/consumed/self approval:** deny with structured reason; no provider fallback.
- **Mismatched continuation:** deny before returning action data or executing; preserve original action.
- **Restart recovery:** pending and approved-unclaimed actions survive with their durable approvals; other non-executing active actions become `interrupted`; already claimed/executing actions become `uncertain`. No interrupted/uncertain action is automatically retried. Later reconciliation uses exact readback and remains explicit.
- **Conversation generation exception/cancellation:** release reservation, retain sequence accounting, record failed turn outcome, expose no phantom assistant reply.
- **Same-session concurrent turn:** immediate `conversation_busy`; no queue growth or hidden reordering.
- **Remote mutation provider failure:** record failed/uncertain result; never claim success from proposal creation.
- **Insufficient semantic verification:** workspace writes compare exact bytes/hash; selector typing may compare the exact target value; click/navigation may use an explicit expected URL/DOM postcondition. Move, scroll, unverified click and paste without target readback complete as `uncertain`, not `done`.
- **Transport identity failure:** fail closed; never downgrade to local or master.

## 8. Verification & Status Metadata

### Mandatory execution method

Each slice follows test-first Red → Green → Refactor. Record the exact failing assertion/import and then terminal exit-0 output. No slice begins before this contract is `APPROVED`.

### Automated verification commands

Run from `<repo>`. The mandatory Python suite uses the established network-isolated Bubblewrap sandbox with loopback, Xvfb, non-root Chromium, read-only source and private writable temporary state; do not replace it with bare `python -m pytest` for Chromium/UI modules:

```bash
unshare -Urn -- /bin/bash -s <<'OUTER'
set -e
/usr/sbin/ip link set lo up
exec bwrap --unshare-ipc --unshare-pid --unshare-uts --unshare-cgroup-try \
  --die-with-parent --new-session --clearenv \
  --ro-bind /usr /usr --ro-bind /lib /lib --ro-bind /lib64 /lib64 \
  --ro-bind /bin /bin --ro-bind /etc /etc \
  --ro-bind <repo> /work \
  --ro-bind $HOME/.cache/ms-playwright /browsers \
  --tmpfs /tmp --proc /proc --dev /dev --chdir /work \
  --setenv PATH /usr/bin:/bin \
  --setenv HOME /tmp --setenv TMPDIR /tmp --setenv XDG_CONFIG_HOME /tmp/config \
  --setenv PYTHONPATH /work/src --setenv PYTHONDONTWRITEBYTECODE 1 \
  --setenv PYTEST_DISABLE_PLUGIN_AUTOLOAD 1 \
  --setenv PLAYWRIGHT_BROWSERS_PATH /browsers \
  /bin/bash -s <<'INNER'
set -e
Xvfb :99 -screen 0 1280x720x24 -nolisten tcp >/tmp/xvfb.log 2>&1 &
xvfb_pid=$!
trap 'kill "$xvfb_pid" 2>/dev/null || true' EXIT
export DISPLAY=:99
/work/.venv/bin/python -m pytest -p no:cacheprovider -q \
  tests/wren/test_identity.py tests/wren/test_runtime_lock.py tests/wren/test_conversation.py
/work/.venv/bin/python -m pytest -p no:cacheprovider -q \
  tests/wren/test_auth_token.py tests/wren/test_agentwork.py tests/wren/test_delegation.py tests/wren/test_buffer.py
/work/.venv/bin/python -m pytest -p no:cacheprovider -q \
  tests/wren/test_mcp_http.py tests/wren/test_orb_ui.py tests/wren/test_connect_api.py \
  tests/wren/test_file_ingest_api.py tests/wren/test_remote_yield.py tests/wren/test_live_context.py \
  tests/wren/test_ren_agent.py tests/wren/test_cli_hotkey.py
/work/.venv/bin/python -m pytest -p no:cacheprovider -q tests/wren
/work/.venv/bin/python -m ruff check \
  src/wren/core/identity.py src/wren/core/runtime_lock.py src/wren/core/canonical.py \
  src/wren/core/conversation.py src/wren/core/auth.py src/wren/agentwork.py \
  src/wren/core/controller.py src/wren/core/live_context.py src/wren/core/buffer.py \
  src/wren/mcp/server.py src/wren/mcp/http.py src/wren/ui/orb_preview.py src/wren/cli.py \
  src/wren/browser/session.py src/wren/bridge/workspace.py
INNER
OUTER
```

### Required adversarial acceptance cases

1. Two principals using the same display name cannot read, continue, cancel or approve each other's work. Rotating a token creates a new principal and transfers no ownership.
2. A write-only principal cannot approve; an approver cannot execute without the required execution scope; same-principal self-approval always fails. A second token resolving to the same principal is still self-approval.
3. Restart fixtures cover pending, approved-unclaimed, other non-executing active and executing actions. Pending and approved-unclaimed work survives and remains exactly continuable; other non-executing active work becomes `interrupted`; executing work becomes `uncertain`; every recovery transition has one durable event. A migration or recovery failure leaves startup `not_ready` with no controller/provider/transport initialization.
4. The approvals table rejects a second row for the same `action_id`; API approval `id` equals `action_id`; `consumed` is a CHECK-valid approval status committed atomically with completion. Repeated approval continuation and completed replay produce one execution and one receipt.
5. Invalid MCP HTTP token, missing REST token with proxy headers, anonymous loopback state/mutation HTTP/WebSocket, wrong Host, untrusted stdio and `--trusted-local` without `WREN_STDIO_TOKEN` all fail closed. Anonymous `GET /` and static Orb assets remain the only cookie-issuance exception.
6. The bundled browser obtains the HttpOnly local cookie from the Orb document and authenticates both REST and WebSocket without JavaScript reading the credential; hostile origins cannot obtain or send it.
7. Stdio propagates its resolved principal on every request and never constructs fallback providers/engines after HTTP failure.
8. Remote live conversation rejects ambient snapshot/discovery flags and server-side paths; bounded caller-supplied text attachments remain principal/session-local.
9. A controller constructed directly or through `create_app` holds a verified runtime lease before opening any state/provider.
10. Remote browser/file/paste `confirm=true` alone never mutates; provider-local approval IDs never execute remotely; the local cookie never crosses the loopback/Host boundary.
11. Remote status/history/conversation responses omit global draft, reply, phone, clipboard, memory and agent-registry state.
12. Two distinct conversation sessions generate concurrently while the same session's second turn gets `conversation_busy`.
13. Slow generation does not block a browser action, WebSocket heartbeat, local conversation or unrelated session.
14. Generation failure does not poison the session or append a phantom assistant response.
15. Workspace write and exact selector-value checks may return `done`; unverified click/move/scroll/paste returns `uncertain`.
16. Normal startup output contains no authentication token.

### Manual/live verification

- Run two Wren processes against the same data directory and verify the second refuses startup.
- Exercise local Orb conversation concurrently with a controlled remote browser workflow; verify ordered per-session history and no cross-session leakage.
- Verify the local Orb human confirmation path still works and remote requests receive durable approval envelopes.
- Restart between proposal, approval and execution; verify state survives according to the table above.

### Status

- **Status:** UNDER_REVIEW
- **Independent contract review:** Grok returned REVISE for predecessor digest `19c08e29fe6412eb376c6681221d4d9d11ae0f848d416fef04ef5d3e73746a2a` on 2026-11-29. This amended text has not yet received an independent verdict. Earlier producer/internal PASS records are historical evidence only and are not approval of this digest.
- **Approval required:** independent PASS on this exact amended digest, then explicit user approval of this exact contract and file blast radius.
- **No commits/pushes:** not authorized.
- **Downstream consumers:** Stage 1B research coordinator, Stage 2 adapters, Stage 3 service hardening/certification.
- **Completion definition:** all acceptance cases pass, full suite exit 0, changed-file Ruff clean, audit PASS, and live checks completed or explicitly blocked.

### Verification record 2026-12-14

- **Sandboxed suite:** network-isolated `unshare -Urn` + Bubblewrap, Xvfb `:99`, read-only `/work`, private `/tmp`, running from the repository root, exit `0`: `31 passed` (identity/runtime-lock/conversation), `122 passed` (auth-token/agentwork/delegation/buffer), `105 passed` (mcp-http/orb-ui/connect/file-ingest/remote-yield/live-context/ren-agent/cli-hotkey), `331 passed` (full `tests/wren`), `ruff --no-cache` clean for every file in §5.
- **Sandbox deviation:** the §8 command binds `$HOME/.cache/ms-playwright`, which does not exist on this host, so `bwrap` aborts before the first test. The run binds it only when present and sets `XDG_RUNTIME_DIR`; Chromium comes from `/usr`, and `--chdir /tmp` keeps the read-only checkout clean. `ruff` needs `--no-cache` because `/work` is read-only.
- **Blast-radius audit:** uncommitted changes also touch `src/wren/llm/elevate.py`, `src/wren/stt/engine.py` and `src/wren/tts/engine.py` (plus `tests/wren/test_elevate.py`, `tests/wren/test_tts_stt_cloud.py`), none of which appear in §5. They are converse-model default, STT timeout and Qwen TTS payload changes with no Stage 1A dependency, and must be split out of any Stage 1A commit or admitted by an explicit amendment.
- **Still open:** the §8 manual/live checks (two-process lock exclusion, Orb conversation during a controlled remote browser workflow, local human-confirmation path, restart matrix) and the independent PASS plus owner approval above. Status stays `UNDER_REVIEW`; the verification record is evidence, not approval.

## Deterministic ML & Cost
- Baseline: unmeasured — recovery completion, duplicate-send rate (target: 0), and reviewer minutes per 1,000 conversations.
- ML seam: None — deterministic consent, confirmation, recovery state machine, and idempotency keys are sufficient because trust and concurrent-conversation transitions require auditable hard rules; reopen only if an intent or duplicate-risk classifier is proposed with human-confirmed outcomes.
- Determinism: Fixed deterministic rules, ordered inputs, explicit tie-break, and versioned rule inputs; no model or learned parameter in this path.
- Data & eval: Not applicable (no model, no labels); any future seam follows the fleet policy with human labels only, frozen split hash, shadow mode, 95% Wilson interval + n.
- Cost target & measurement: No new LLM cost; measure recovery success and duplicate actions per 1,000 conversations; abort on any unconfirmed action.
- Fallback: Hold for explicit confirmation and fail closed to the deterministic recovery state; never replay an uncertain send.
- Status: off (no ML active in this contract).
