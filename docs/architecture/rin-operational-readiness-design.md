# RIN Operational Readiness Design

- Status: SPEC REVIEW
- Date: 2026-11-28
- Revised: 2026-11-29
- Scope: Stage 1 browser-first task agent, Stage 2 Linux cross-app operation, Stage 3 multi-agent and production operations
- Stage 0 relationship: Builds on the seven implemented safety fixes without expanding their completed contract

## 1. Approved Product Decisions

- Stage 1 uses Ren's managed anonymous Chromium for read-only public HTTP(S) research.
- Stage 1 does not use authenticated accounts, persistent personal profiles, form submission, purchases, or sending.
- Stage 2 may install native test applications and operate them in a dedicated test profile/workspace.
- Stage 2 certifies Chromium, gedit, and Evolution. Evolution is draft-only; no message is sent.
- Stage 3 implements inbound MCP collaboration. Outbound MCP client calls are deferred.
- Implementation proceeds in dependency order, with a certification gate after each stage.

## 2. Ground Truth and Corrected Readiness Assessment

The current `src/wren` stack already contains durable AgentWork sessions, actions, receipts, events, quotas, cancellation flags, approval claims, workspace confinement, an owned Chromium controller, inbound stdio/HTTP MCP, memory, and handoffs.

The deeper audit found the following gaps that prevent a claim of full operational readiness:

- Browser navigation has no egress policy beyond HTTP(S) syntax and embedded-credential rejection.
- Browser proposals are in-memory and their lookup/removal is outside the browser lock.
- Browser verification proves only that a page can be snapshotted, not that the intended action landed.
- Raw MCP, REST, stdio, and controller paths can bypass a future research ledger.
- AgentWork pending approvals are in-memory and approval resolution records no approver.
- `ensure_session` reassigns an existing session to any caller.
- Action status/cancel/policy endpoints do not enforce owner checks.
- Handoff claim/complete trust caller-supplied identity instead of the authenticated principal.
- Startup does not invoke AgentWork recovery, and recovery emits no audit event.
- Action transitions and event publication use separate commits.
- Linux desktop perception is X11 identity/screenshot based; no AT-SPI action lane exists.
- There is no Python CI, user systemd unit, dependency-aware readiness, or metrics surface.

The seven explicit Stage 0 fixes remain complete. This design addresses the broader table-level acceptance gaps without rewriting those fixes.

## 3. Dependency Order

1. **Stage 1A — Identity, ownership, durable approval, and process-exclusion prerequisite**
   - Immutable authenticated principal IDs.
   - Immutable session ownership; `ensure_session()` may return an existing session only to its owner and must never reassign it.
   - Owner/approver checks on action status, cancellation, polling, receipts, and policy access.
   - Durable pending approvals and approver identity.
   - Separation of request, approval, and administration permissions.
   - Wren process/data-directory lock and startup recovery before durable approvals are trusted.
2. **Stage 1B — Browser-first research agent**
   - Durable research runs/steps/sources/artifacts.
   - Central browser egress and mutation gateway.
   - Citation-backed drafting and verified save.
3. **Stage 2 — Linux semantic app operation**
   - AT-SPI provider, app allowlist, three focused adapters, target-bound approvals, readback.
4. **Stage 3 — Multi-agent and production hardening**
   - Handoff/lease ownership, shared-controller fencing, broader audit/recovery hardening, packaging, health, metrics, CI, and two-agent certification.

Stage 1A is pulled forward because a research agent must not approve its own mutations, read or cancel another agent's work, or take over another agent's session. Handoff ownership and the shared-controller lease remain Stage 3 work.

## 4. Stage 1A: Identity and Durable Approval Prerequisite

### 4.1 Principal identity

`resolve_agent` returns an immutable `principal_id` in addition to `name` and `scopes`.

- `resolve_agent` returns `principal_id`, `name`, and `scopes`; callers must not synthesize identity from request fields.
- The principal ID is `HMAC-SHA256(installation_key, "wren-principal-v1\\0" || token)`, encoded as lowercase hex. Raw tokens are never stored in SQLite or logs.
- The installation key is 32 random bytes created atomically with mode `0600` at `~/.config/wren/principal-hmac-key` (or the Wren data directory configured by the installer), never generated per process, and never included in backups intended for remote agents. A missing key after principals exist is a startup error, not an invitation to silently re-key.
- The master token resolves to a distinct master principal with `*` scope; token rotation creates a new principal and does not transfer ownership of existing sessions, actions, approvals, policies, or handoffs.
- Agent names remain display/routing labels, may repeat, and are never authorization identifiers. Principal IDs are unique; duplicate display names are allowed.
- Migration to principal-keyed records is schema-versioned and preserves historical rows. Existing sessions/actions/approvals/policies/handoffs without a principal are marked `legacy:<old-name>`, remain readable only to local/master administration, and cannot be continued remotely. Reassignment requires an explicit audited admin operation after proving the new principal's token out of band.
- Startup never prints the master or agent token. It may print the token-file path only. A separate explicit `ren auth show-token` command may reveal the master token only when both stdin and stdout are TTYs, after an interactive warning; non-interactive/service invocation is refused. The user systemd unit never invokes that command, and journal/log redaction treats bearer-token-shaped values as secrets.

### 4.2 Authorization matrix

| Capability | Required authority |
|---|---|
| Read own session/actions/events | Authenticated principal; ownership filter applied |
| Create/continue own session | Authenticated principal |
| Create/read/cancel own research run | `research` scope; ownership filter applied |
| Request research artifact save | `research` scope; creates a pending action but cannot execute it |
| Request non-research mutation | `write` scope and policy budget |
| Approve/deny pending action | `approve` scope or master; approver differs from requester |
| Execute an approved research artifact save | Original requester with `research` scope; `write` is not additionally required; exact ledger continuation only |
| Execute another approved mutation | Original requester with the tool's required scope (`write` for remote browser/workspace mutation); exact ledger continuation only |
| Change policy | `admin` scope or master; target principal explicit |
| Claim handoff | Authenticated principal; capabilities resolved from registry/token metadata |
| Complete handoff | Same principal that claimed it |

`write` no longer implies approval or administration.

### 4.3 Durable approval schema

Add an `approvals` table with one row per `action_id`:

- `action_id` primary key and foreign key to `actions.id`
- `requester_principal`, nullable `approver_principal`
- `status`: `pending`, `approved`, `denied`, `expired`, `consumed`, constrained by `CHECK`
- `digest`, `summary_json`, `created_at`, `expires_at`, nullable `decided_at`
- Foreign keys and `CHECK` constraints enforce requester/action consistency and legal decided-state combinations.

The digest is SHA-256 over RFC 8785 JSON Canonicalization Scheme (JCS) output encoded as UTF-8. JCS removes ambiguity for values such as `1`, `1.0`, `-0`, exponents, Unicode, and object-key ordering. It covers the tool, semantic arguments, requester principal, session ID, policy/version, adapter version where applicable, and expected postcondition. Display text such as `summary_json` is never an authorization input.

`ApprovalBridge` becomes a ledger-backed facade. Pending approvals are rebuilt from SQLite after restart. Expiry and decisions use conditional SQL transitions; expiry is persisted exactly once, including when observed lazily by status/list/resolve. Resolution records the authenticated approver. The action transition, approval decision, and audit event commit in one SQLite transaction. Transition to `consumed` is committed in the same transaction as the action's `completed` transition, its receipt, and its event, so a consumed approval can never be replayed into a second execution.

Every remote browser and workspace write uses this ledger and always creates a pending approval before execution. For a remote principal, `confirm=true`, an in-memory `approval_id`, or `write` scope never satisfies approval; only a distinct authorized approver followed by the original requester's exact `action_id`/`approval_id`/`session_id` continuation can execute it. A research artifact save is the explicit exception to the scope rule: its action tool identity is `ren_research_continue`, and the original requester's `research` scope is sufficient after approval; `write` is not additionally required. Their separate in-memory proposal dictionaries and remote `approval_id` paths are retired. Direct trusted-local control remains a separate audited lane for explicit human actions taken in the bundled Orb: it is reachable only over loopback with an exact allowed Host, no proxy headers, and a same-origin `Origin` on state-changing requests, and it is carried by a per-process HttpOnly, SameSite=Strict, host-only cookie that the server issues when it serves the Orb document. The cookie is never read by page JavaScript, never accepted from a body, query, or header, never available to MCP or stdio, and never authorizes an agent's approval. Every mutation in that lane still requires explicit human confirmation.

### 4.4 Failure semantics

- Self-approval is denied without changing action state.
- Missing `approve` authority is denied before lookup details are returned.
- Expired approvals transition to `expired` exactly once.
- Restart preserves pending approvals and approved-but-unclaimed actions. The latter may be continued exactly once after restart if the approval, session, policy version, and semantic binding remain valid.
- An action already claimed/executing when the process stops is never resurrected; recovery marks it interrupted or uncertain and records a recovery event.

### 4.5 Process exclusion and startup recovery

Stage 1A adds a Wren-owned advisory lock in the Wren data directory and holds it for the process lifetime. Acquisition is non-blocking; a second Wren process exits before opening or migrating either database. The lock is not the `workbench_pilot` lock.

Startup ordering is: acquire Wren lock → open/migrate AgentWork and memory databases → rebuild durable approvals → run AgentWork recovery → initialize the controller/providers → start HTTP/MCP transports → mark readiness. A migration or recovery failure leaves the process `not_ready`. Stage 1 certification therefore cannot precede this prerequisite.

### 4.6 Transport identity and fail-closed authentication

- HTTP MCP and remote REST bearers use `resolve_agent`; an invalid, malformed, unknown, or unresolvable token is rejected and never replaced with local/master authority.
- Anonymous access from a direct loopback client with no forwarding/proxy headers is limited to `GET /` and the static Orb assets, which carry no user state and are the only path that issues the local-operator cookie. Every request that reads state or causes a mutation requires that cookie or an authenticated bearer principal; loopback by itself grants nothing. Every non-loopback request requires a valid bearer token.
- Standalone stdio has no ambient authority. It must be launched with an explicit `--trusted-local` flag to receive the local principal; otherwise missing identity is denied. The flag is a local-launch assertion, not an MCP argument or remotely configurable setting.
- The authenticated principal is carried in a context variable through dispatch and into every ledger/controller call. Request-body agent names, session IDs, and capability lists cannot establish identity.

## 5. Stage 1B: Browser-First Research Agent

### 5.1 Research state model

Add durable tables:

- `research_runs`: `run_id`, `session_id`, `requester_principal`, `coordinator_id`, `fencing_generation`, `goal`, `status`, `output_path`, `created_at`, `updated_at`
- `research_steps`: `step_id`, `run_id`, `ordinal`, `kind`, `state`, `attempt`, `max_attempts`, `input_json`, `output_json`, `error_code`, `error`, timestamps
- `research_sources`: `source_id`, `run_id`, `query`, `requested_url`, `final_url`, `retrieved_at`, `http_status`, `content_hash`, `title`, `excerpt`, `status`, `failure_reason`
- `research_artifacts`: `artifact_id`, `run_id`, `approval_id`, `approval_digest`, `artifact_version`, `path`, `content_hash`, `citation_ids_json`, `verified_at`

Run states:

`planned → searching → fetching → drafting → awaiting_save_approval → saving → saved`

Terminal states:

`failed`, `denied`, `cancelled`, `uncertain`, `interrupted`

A policy or authorization denial, including denial of the save approval, transitions the run directly to `denied`; it is never retried. Cancellation wins over pending work, while an already-started save whose result cannot be proven becomes `uncertain`.

A run reaches `saved` only when all of the following are true:

- At least three distinct source records are verified. A distinct source is a unique normalized final URL after lowercase scheme/host, default-port removal, fragment removal, and removal of known tracking parameters; redirect aliases and duplicate content hashes do not increase the count.
- Each material claim in the draft maps to one or more verified source IDs.
- The artifact is inside `WREN_WORKSPACE`, passes the shared secret/path policy, and is bound to the exact approved digest and artifact version.
- The saved file is read back and its content hash matches the approved artifact.

### 5.2 Coordinator

Add one `ResearchCoordinator` module with explicit step handlers:

- `plan`: convert the goal into a bounded search plan and optional seed-fetch requests. It cannot predict final redirect URLs or page content for sources that have not yet been discovered.
- `search`: execute read-only search queries.
- `fetch`: bind a selected candidate to an exact requested URL and evidence markers, retrieve it through the gateway, follow only policy-approved redirects, and store a citation record.
- `draft`: produce a machine-checkable claim/citation object and render Markdown from it.
- `save`: route a workspace write through AgentWork approval and verify readback.

Provider boundaries are explicit and constructor-injected:

- `Planner.plan(goal, limits) -> ResearchPlan` returns an ordered, bounded list of search/fetch steps.
- `SearchProvider.search(query, limit) -> list[SearchCandidate]` returns candidate URLs. The live default is a gateway-mediated GET to `https://html.duckduckgo.com/html/` with the query encoded as `q`; result links are parsed as data, never executed. Tests inject a fixture provider.
- `TextGenerator.generate(schema, prompt, context) -> dict` returns schema-valid JSON or raises. The live default uses the configured OpenAI-compatible `WREN_LLM_BASE_URL` with JSON-schema response validation; provider failure produces no draft and never invokes the existing free-text fallback. The default provider is loopback-only and is a trusted local service boundary, not public-browser egress; any non-loopback provider requires explicit owner configuration and a separate provider policy. Tests inject deterministic generators.
- `EgressGateway.fetch(request) -> FetchResult` is the only network path used by search, fetch, and browser navigation.

The coordinator owns step transitions and retry budgets. It does not call browser mutation methods directly. Budgets are fixed: at most 12 steps, 10 search requests, 12 source requests, two attempts per network step, two attempts for drafting, one save attempt, 15 seconds per network request, and 180 seconds per run.

### 5.3 Browser egress gateway

All Stage 1 browser and search/fetch access goes through one gateway:

- Anonymous managed context; no persistent profile, cookies carried between runs, or authenticated storage.
- HTTP(S) only; refuse embedded credentials, file URLs, JavaScript URLs, and non-public address ranges.
- Enforce policy through per-request interception for documents, redirects, fetch/XHR, images, stylesheets, scripts, fonts, and other subresources; a navigation-only check is insufficient.
- The gateway starts a per-run loopback-only filtering proxy and configures Chromium to use only that proxy. For plain HTTP and HTTPS CONNECT, it resolves the requested hostname, validates every address, and opens the upstream connection to the pinned validated IP while preserving the intended Host/SNI. This prevents DNS rebinding and forces browser connections through the transport gate. The proxy does not terminate TLS; per-request browser interception separately enforces URL, method, and resource-type policy for documents and subresources.
- Normalize IPv4-mapped IPv6 (`::ffff:a.b.c.d`) to IPv4 before range checks. Reject loopback, link-local, private, multicast, unspecified, and metadata-service destinations for public research, and reject mixed public/private resolution results. The proxy's own loopback listener is not a research destination.
- Revalidate every redirect and subresource. No redirect may cross from public to a prohibited address range.
- Environment proxies are ignored. No external proxy, proxy authentication, or `NO_PROXY` bypass is permitted in the research lane; only the gateway's loopback proxy is configured.
- Block popups, downloads, service workers, persistent storage, and all WebSocket traffic.
- Disable Chromium QUIC/HTTP3 and WebRTC so research browser traffic is TCP-only through the gateway. Automated launch-contract tests assert the required flags and proxy-only configuration; live certification must observe zero UDP egress. If the target Chromium/platform cannot enforce or verify this, Stage 1 remains `not_ready`.
- Permit only GET/HEAD document requests in the research lane. The page/runtime policy blocks form submission, login, purchase, payment, account creation, and destructive controls; scripts and state-changing public GET endpoints may still have remote side effects, so the guarantee is limited to Ren initiating none of those operations and to the enforced request/action policy, not to claims about every remote site's behavior.
- Bound page count, navigation time, response size, and total research duration.
- Record requested URL, final URL, HTTP status, timestamp, and content hash.

Automated tests inject a fixture transport into the gateway constructor; there is no runtime test-only mode and no MCP-exposed fixture switch. Live certification uses public read-only pages and does not require credentials.

### 5.4 Citation contract

Each source record contains:

- Stable source ID and originating query.
- Requested and final URL.
- Retrieval timestamp and HTTP status.
- Title and bounded excerpt.
- SHA-256 content hash.
- Success/failure reason.

The machine-checkable draft schema is `{ "claims": [{ "claim_id": string, "text": string, "source_ids": [string] }] }`. Claim IDs are unique, text is non-empty, source IDs are non-empty and unique per claim, and every referenced source exists, belongs to the run, and has verified status. Validation rejects extra top-level fields and malformed JSON. Markdown is rendered deterministically from this object with inline source IDs and a Sources section mapping every ID to its final URL and retrieval date. A draft with an unresolved citation cannot be approved for save.

### 5.5 Verification and retries

- Search/fetch/draft steps retry only within the exact budgets in Section 5.2.
- A fetch postcondition is bound after candidate selection and before network access. It records the exact requested URL, GET method, response-size limit, allowed redirect policy, and one or more literal evidence phrases copied verbatim from the selected search candidate's title/snippet. Phrases are normalized only by Unicode NFKC, case folding, and whitespace collapse; every bound phrase must appear in extracted text. Candidate metadata is external evidence, not model-generated fact. A candidate without usable evidence phrases may be fetched for discovery but cannot become a verified citation.
- Redirect destinations are not guessed in advance. Every hop must pass egress policy, and the actual final URL is normalized and recorded after fetch; it need not equal a predicted URL.
- Navigation/source fetch is verified by HTTP success, policy-valid final URL, page title where available, all bound evidence phrases, non-empty extracted text, and stored hash. Any missing marker or policy failure rejects the source and records `failure_reason`; it is never cited.
- Save is verified by workspace readback and exact hash.
- Side-effecting steps are never automatically retried.
- Cancellation is checked between steps and cooperatively during bounded network operations.
- A failure after a mutation begins is `uncertain` unless readback proves the exact postcondition.

### 5.6 Research authorization and bypass closure

The research lane is a first-class authenticated MCP surface, not an informal use of raw browser tools. Stage 1 does not add public REST research endpoints; existing REST mutation routes still use the shared ledger rules:

- `ren_research_start`: `{goal: string[1..4000], output_path: string[1..512]}`; requires `research`, durably creates an owned run/session, starts one budgeted background coordinator, and returns `run_id` and initial state without waiting for completion.
- `ren_research_status`: `{run_id: string}`; requires `research` and run ownership.
- `ren_research_cancel`: `{run_id: string}`; requires `research` and run ownership; sets durable cancellation without external side effects.
- `ren_research_continue`: `{run_id: string, action_id: string, approval_id: string, session_id: string}`; requires `research`, original requester identity, and an exact approved save action; executes the save at most once.

All four research tools use strict JSON Schema with `additionalProperties: false`. `goal` is 1–4000 characters and `output_path` is 1–512 characters. Every ID is required and must match `^[0-9a-f]{32}$`. For `ren_research_continue`, the run, session, action, and approval must all belong to the same run and requester; the action's tool identity must be `ren_research_continue`; and the digest must bind the run ID, session ID, artifact version, output path, and content hash. A completed save returns its existing receipt without repeating the write.
- Approval/denial uses the existing `ren_work_resolve` authority path and requires `approve`; no research tool accepts an approval decision.

Research-scoped tokens are issued in agent-token metadata as `scopes: ["research"]`. They cannot call raw `ren_browser`, `ren_files` write, or other mutation tools. The coordinator/gateway is the only code path allowed to perform research GET/HEAD requests.

REST, MCP, stdio, and controller mutation paths share the same authenticated-principal, AgentWork authorization, approval, and receipt enforcement. Direct trusted-local browser/workspace control remains separate, audited, and unavailable through remote transports; it cannot impersonate a research run.

### 5.7 Research recovery and coordinator exclusion

- A run has one active coordinator, claimed atomically by `(run_id, coordinator_id, fencing_generation)`. Every step checks cancellation and fencing before work; a stale coordinator cannot commit a step or start a save.
- Startup never automatically resumes network/search/draft work. Under the Wren lock, runs in `planned`, `searching`, `fetching`, or `drafting` become `interrupted` with a recovery event. The requester may start a new run; the interrupted run is immutable.
- A run in `awaiting_save_approval` keeps its durable pending approval. No coordinator is restarted. After a distinct approver resolves it, the original requester may call `ren_research_continue` once.
- An approved save action that was never claimed remains continuable after restart under Section 4.4. A save already claimed/executing becomes `uncertain`; recovery first performs exact workspace readback. A matching hash marks the run/action complete, while a mismatch or unreadable file leaves it `uncertain` and requires explicit admin/user resolution. It is never retried automatically.
- Terminal runs are immutable. Duplicate coordinator starts, duplicate continuation calls, and stale fencing generations return the existing state/receipt or a denial without new side effects.

## 6. Stage 2: Linux Cross-App Semantic Operation

### 6.1 AT-SPI provider

Add a fixed, controller-only provider invoked through `/usr/bin/python3` using the installed system `pyatspi` package. Each invocation is a short-lived single-shot process using newline-delimited JSON on stdin/stdout, a restricted environment, and only the selected `DISPLAY`/`DBUS_SESSION_BUS_ADDRESS`; it opens no listening socket or IPC endpoint and exits after one operation.

Supported provider operations:

- `inspect`: return the focused app's bounded semantic tree.
- `act`: invoke one allowlisted action on a snapshot-scoped node.
- `readback`: return the bounded post-action state required by an adapter.

The provider accepts only structured arguments. It does not accept arbitrary shell commands, JavaScript, selectors, coordinates, or accessibility paths supplied by an MCP caller. Adapter operation/action/argument allowlists are enforced inside the provider as well as in the controller, so a compromised adapter cannot request an unlisted AT-SPI action.

`inspect` returns a serialized bounded snapshot with provider-local node indices. The controller stores that snapshot in its authenticated registry. `act` receives the registry-authorized snapshot payload and opaque node ID over stdin; the helper recomputes the snapshot digest, resolves the node by its provider-local index, and rejects missing or mismatched entries. MCP callers never supply or reconstruct accessibility paths.

Tree limits:

- Maximum 400 nodes and depth 12 per snapshot.
- Opaque node IDs scoped to one snapshot digest and a single-use snapshot nonce.
- The controller's authenticated snapshot registry binds each node handle to principal ID, session ID, app/window identity, adapter version, snapshot digest, and nonce. Node IDs are meaningless outside that registry entry.
- Roles, names, actions, states, and editable-text capabilities.
- Secure/password values omitted.
- No persistence of raw desktop content in logs.

### 6.2 App allowlist and adapters

Add an adapter registry keyed by stable application identity:

- Chromium: semantic page/element observation, navigation, bounded text entry, readback of URL/title/content.
- gedit: open/create a dedicated test document, replace its text through editable-text semantics, read back document content.
- Evolution: create a local test message, set recipient/subject/body through semantic nodes, read back all fields; sending is absent.

Each adapter implements:

`observe → propose → execute → verify`

No adapter falls back to coordinate clicking. If the semantic tree is missing, stale, ambiguous, or incomplete, the action fails closed.

### 6.3 Target-bound approval

Desktop approvals bind:

- Principal and session.
- Allowlisted app ID and adapter version.
- Window ID, PID, and focused-target identity.
- Semantic snapshot digest and node ID.
- Action name and normalized arguments.
- Expected readback postcondition.

Immediately before execution, Ren re-resolves the focused target and semantic node. Any mismatch rejects the action without mutation.

### 6.4 Disabled operations

- Send email/message.
- Delete or overwrite existing user files.
- Terminal commands.
- Payment, account, permission, or security-setting changes.
- Coordinate mouse/keyboard fallback.
- Actions on apps outside the allowlist.

### 6.5 Live certification

Use a dedicated X11 display/profile and synthetic workspace/account.

Acceptance tasks:

1. Chromium: navigate to a controlled public page and verify URL/title/text readback.
2. gedit: create a new test document, write known text, and verify exact document readback.
3. Evolution: create a local draft with synthetic recipient/subject/body and verify fields. The draft-only proof requires all of: no adapter/provider send invocation, no local Sent or Outbox record for the synthetic message, and no configured mail transport activity attributable to the test.

No personal account, real recipient, or existing user document is used.

## 7. Stage 3: Multi-Agent and Production Hardening

### 7.1 Ownership enforcement

Stage 1A already enforces immutable session ownership, action visibility/cancellation, and self-only policy reads. Stage 3 closes the remaining paths:

- Handoffs store creator/claimant principal IDs and derive capabilities from trusted registry data.
- A handoff can be completed only by its claimant.
- Every REST, MCP, stdio, WebSocket, and controller entry point uses the same authenticated principal context; caller-supplied names cannot override it.
- Lease records bind principal, session, action, and expiry and are visible only to their owner or an authorized approver.

### 7.2 Shared controller lease

The existing single draft/browser/conversation controller remains shared, so every operation that reads or changes shared controller state is serialized by the lease gate; it is not safe to fence only desktop mutations while other paths still touch the same draft, browser, conversation, mode, or phone context.

- A lease is bound to principal, session, action, and expiry.
- Only one remote shared-state lease is active at a time. Local user operations take the same gate or explicitly preempt remote work through the kill-switch.
- Read-only observations may run concurrently only when proven not to read mutable shared state; otherwise they take the gate.
- A fencing generation is checked immediately before every controller/provider call. A call rejected by stale fencing has no effect; a call already in flight when the lease expires or the kill-switch fires is recorded as `uncertain` until semantic readback proves its exact postcondition.
- Cancellation sets a durable flag, prevents new steps, and requests cooperative provider termination. If an in-flight provider does not stop within five seconds, it is terminated and the action remains `uncertain` pending readback/recovery; cancellation never guesses success.
- Lease expiry is audited and never silently transfers ownership.
- Local user kill-switch invalidates all remote leases.

This avoids pretending the current controller is safely multi-tenant while still allowing two agents to collaborate through isolated sessions and handoffs.

### 7.3 Atomic audit and recovery

Stage 1A establishes the Wren lock, startup ordering, durable approval rebuild, and per-action recovery events. Stage 3 hardens and certifies those guarantees across all transports and workloads:

- Action transitions and their event rows commit in one SQLite transaction.
- Events include actor principal, request/action ID, topic, payload hash, and timestamp.
- Approval decisions include requester, approver, digest, and decision.
- Recovery transitions each unfinished action and emits its own durable recovery event in the same transaction.
- SQLite uses WAL, busy timeout, schema versioning, and integrity checks.
- AgentWork and memory remain separate authorities with no cross-database transaction. Each operation mutates one database; correlated multi-domain work uses idempotent IDs/events rather than pretending to have distributed atomicity. Startup/recovery is serialized by the Wren lock, and no background worker may access either database before it is held.

### 7.4 Operations

Add:

- User systemd unit and installer; no root service.
- Dependency-aware readiness endpoint.
- Structured JSON logs with secret redaction.
- Minimal counters: active runs/actions, approvals pending, action outcomes, browser failures, lease conflicts.
- Health/log/metrics documentation.
- Python CI: Ruff, full hermetic tests, package build, and migration/recovery tests.

Readiness is stage-aware and dependency-aware. The endpoint has a five-second deadline and returns `ready`, `degraded`, or `not_ready` plus per-component states. Stage 1 requires SQLite, the Wren lock, and Chromium; it does not require AT-SPI. Stage 2 additionally requires AT-SPI on the dedicated display and the enabled adapters. Stage 3 requires configured operations dependencies. A missing required component is `not_ready`; an unavailable optional LLM/search provider is `degraded` with planning/drafting disabled. Health checks never report ready solely because the HTTP process is listening.

### 7.5 Two-agent certification

Using requester agent A, unrelated agent B, and a distinct human/service approver principal C:

1. Agent A creates a session and action.
2. Agent B attempts to read, cancel, approve, or change A's policy; every attempt is denied.
3. Approver principal C, distinct from requester A, approves A's action; B still cannot approve it.
4. Agent A continues the action and receives one verified receipt.
5. Agent B claims a handoff and Agent A cannot complete it.
6. Restart Ren; pending/executing actions recover into valid terminal states with audit events.
7. Completed receipts remain readable and replay does not repeat side effects.

## 8. Security Invariants

- No caller can mutate with read-only scope.
- No requester can approve their own action.
- No principal can take over another principal's session, action, policy, lease, or handoff.
- No remote caller can execute a browser/workspace mutation through self-confirmation, an in-memory approval ID, or `write` scope alone.
- No invalid or missing remote credential can acquire local/master authority.
- No research tool exposes or invokes form submission, authentication, purchase, payment, or sending.
- No research browser network connection targets a prohibited address range or uses direct UDP; public GET endpoints may still have remote side effects outside Ren's control.
- No desktop action can target an app outside the allowlist or a node outside the approved snapshot.
- No desktop action succeeds without action-specific readback.
- No side effect is automatically retried after an uncertain outcome.
- Every persisted action status belongs to the declared state set.
- Secret filenames and secure accessibility values never enter normal tool output or logs.
- Android confirmed text continues to fail closed without clipboard fallback.

## 9. Testing Strategy

### Hermetic automated tests

- Principal/scopes/ownership matrix.
- Invalid/missing HTTP and stdio identity fail closed; trusted-local launch is explicit.
- Remote `confirm=true` and in-memory approval IDs cannot execute browser/workspace writes.
- Research tool schema/scope tests, including denial of raw browser access and cross-owner run access.
- Durable approval restart, expiry, self-approval, and approver authority.
- Atomic transition/event failure injection.
- Wren lock contention and startup recovery ordering.
- Master/agent tokens never appear in startup, service, or journal output.
- Research state machine, retry bounds, cancellation, citation completeness, postcondition binding, and hash verification.
- Browser egress unit tests for DNS/IP/redirect/subresource policy, IPv4-mapped IPv6, proxy bypass, QUIC/WebRTC disabling, and pinned addresses.
- Local-fixture research acceptance test: three sources, cited draft, verified save, no submit.
- AT-SPI provider contract tests using a fake accessibility tree.
- Adapter tests for target mismatch, stale node, ambiguous node, missing tree, and readback failure.
- Two-agent collaboration and restart certification.
- Full existing suite remains green.

### Live certification

- Public read-only three-source research with evidence bundle and zero-UDP transport observation.
- Dedicated X11 display with Chromium/gedit/Evolution.
- Local synthetic Evolution account; draft-only assertion.
- Two-token/two-agent collaboration and restart receipts.
- User systemd start/stop/restart and health/log/metrics checks.

Live certification artifacts contain only synthetic or public data and are stored under an approved evidence directory.

## 10. Non-Goals

- Persistent personal browser profile or authenticated web automation.
- Form submission, purchasing, sending email/messages, or social posting.
- Arbitrary desktop control, terminal control, or coordinate fallback.
- Outbound MCP client calls.
- Windows/macOS semantic app control.
- Replacing the existing controller with a multi-tenant service.
- Unrelated UI redesign or packaging changes outside operational readiness.

## 11. Proposed File Blast Radius

Final exact blast radius is locked in the stage-specific plan-mode contract. Expected areas:

### Stage 1A/1B

- Modify: `src/wren/core/auth.py`, `src/wren/agentwork.py`, `src/wren/browser/session.py`, `src/wren/bridge/workspace.py`, `src/wren/mcp/server.py`, `src/wren/mcp/http.py`, `src/wren/core/controller.py`, `src/wren/ui/orb_preview.py`, `src/wren/cli.py`
- New: `src/wren/core/identity.py`, `src/wren/core/runtime_lock.py`, `src/wren/research.py`, `src/wren/browser/egress.py`, schema migration and focused research/egress/approval/ownership/authentication tests
- Modify tests: `tests/wren/test_delegation.py` exact-dictionary assertions and other affected identity/ownership fixtures

### Stage 2

- New: `src/wren/screen/atspi_provider.py`, `src/wren/screen/app_adapters.py`, provider CLI/helper, AT-SPI/adapter tests
- Modify: `src/wren/targets/x11.py`, `src/wren/core/controller.py`, `src/wren/agentwork.py`, `src/wren/mcp/server.py`, `src/wren/core/auth.py`
- New: live certification script and synthetic fixtures

### Stage 3

- Modify: `src/wren/core/auth.py`, `src/wren/agentwork.py`, `src/wren/memory/store.py`, `src/wren/mcp/server.py`, `src/wren/mcp/http.py`, `src/wren/core/controller.py`, `src/wren/ui/orb_preview.py`, `src/wren/cli.py`
- New: operations/health module, systemd unit/installer, Python CI workflow, two-agent certification tests, operations docs

The existing uncommitted Stage 0 changes remain preserved. No commit or push is authorized by this design.

## 12. Known Risks and Blockers

- Public-web research requires controlled live network access; hermetic tests remain local.
- AT-SPI behavior varies by application/version; adapter capability probes must fail closed.
- Evolution requires a dedicated local test account/profile and may expose different semantic roles across versions.
- The project venv does not include GI/pyatspi; the system-Python provider avoids changing that dependency boundary.
- Android compilation remains separately blocked until Gradle/dependencies are cached or network access is approved.
- A user systemd service cannot be fully certified without permission to install/start the user unit.

## 13. Approval Record

- Stage 1 architecture: approved, ledger-native research coordinator.
- Stage 1 network/profile policy: approved, anonymous public web.
- Stage 2 architecture: approved, system-Python AT-SPI provider and focused adapters.
- Stage 2 app certification: approved, Chromium/gedit/Evolution with test-app installation.
- Stage 3 architecture: approved, existing-service hardening with inbound MCP only.
- Written-spec approval: approved by the owner on 2026-11-29.
- Concurrent side-by-side conversation: approved on 2026-11-29. Conversation is isolated by authenticated principal and session, ordered per session, and may run concurrently with browser/work execution without holding the workstation mutation lease or browser lock.
- Stage 1A implementation contract: [Stage 1A Trust, Recovery, and Concurrent Conversation](stage1a-trust-recovery-conversation-contract.md), pending explicit contract approval. Review target digest `6d686506c8ce336c4b011cfc8c655a8d936dc3adfd5afb1dcbf9428c9a31f96f` (SHA-256 of the contract text on 2026-12-14); owner approval status: not granted, independent review not yet returned.
