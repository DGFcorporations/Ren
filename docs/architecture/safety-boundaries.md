# Subsystem Contract: RIN Safety Boundaries

> [!IMPORTANT]
> **Approval and Audit:** Approved by explicit user sign-off on 2026-11-28; implementation and post-implementation audit completed on 2026-11-28.

## 0. Phase 1 Exploration Findings (7-Vector Diagnostic)

- **Architecture & Role:** Every fix is a boundary guard in an existing module. Reuse the existing MCP dispatcher, AgentWorkspace ledger, WorkspaceWriter path policy, FastAPI WebSocket handler, and Android accessibility service; no new service or dependency is required.
- **Edge Cases:** Missing Origin must remain compatible with native/mobile clients; unknown MCP tools must fail closed; dual-mode tools must classify by operation; completed approvals must replay without side effects; recovery must distinguish running versus executing actions; live context must filter both explicit and auto-discovered secret files; Android must fail closed when ACTION_SET_TEXT fails.
- **Invariants:** Cross-origin browser WebSockets are rejected; read-scoped agents cannot mutate; only an approved action with matching tool, arguments, and agent may execute; an approved action executes at most once; recovered statuses are valid; live context never returns refused secret filenames; Android never substitutes unrelated clipboard content for confirmed text.
- **Future Scalability:** An explicit tool-classification contract prevents newly registered tools from silently becoming read-allowed. An atomic SQLite approval claim prevents duplicate execution across concurrent requests. A shared workspace path policy prevents security drift between file surfaces.
- **Failure Modes:** Origin, scope, approval, and Android paste failures deny the operation. Recovery records interrupted/uncertain terminal states. No fallback may weaken the confirmed-text guarantee.
- **Neighbor Interactions (2nd Invocation Paths):** MCP scope checks cover both in-process HTTP dispatch and stdio forwarding. Approval continuation exists in paste, browser, and file branches. Live context is reachable through REST, WebSocket, and MCP. Android FloatingOrbService invokes WrenAccessibilityService directly. Existing tests use loopback WebSockets without Origin and call execute_after_approval directly.
- **Six-Month Sanity:** Keep helpers local and deterministic. Do not add a general shell, new browser subsystem, approval UI, or Android test framework. Record the boundaries so later capabilities cannot bypass them.

## 1. Domain & Responsibilities

- Primary Responsibility: Enforce the seven requested safety boundaries without changing RIN's feature surface.
- Scope Boundary: WebSocket origin validation, MCP scope classification, approval binding/replay/recovery, live-context file policy, and Android confirmed-text integrity.
- Out of Scope: REST CSRF work beyond WebSocket origin rejection, browser egress policy, planner/executor features, approval-principal UI, MCP schema documentation, production packaging, and unrestricted app control.

## 2. Knowledge Boundaries (Encapsulations)

- Permitted Knowledge: HTTP/WebSocket headers, MCP tool name and arguments, AgentWork action records, workspace-relative paths, Android accessibility action results.
- Forbidden Knowledge: No direct access to user secrets, external services, arbitrary processes, or unrelated application state.

## 3. Strict Prohibitions ("NEVER" Rules)

> [!CAUTION]
- WebSocket handling must NEVER accept a browser Origin that does not match the request's scheme and authority.
- MCP authorization must NEVER default an unknown tool or mutating operation to read access.
- Approval continuation must NEVER execute an action that is unapproved, terminal, owned by another agent, or bound to different tool/arguments.
- Replaying a completed approval must NEVER invoke the side-effecting function again.
- Recovery must NEVER persist a status outside the declared action-state set.
- Live context must NEVER return a path refused by the workspace file policy.
- Android paste must NEVER fall back to unrelated clipboard content after confirmed text fails ACTION_SET_TEXT.

## 4. Boundary Schemas & Data Contracts

### Inputs

- WebSocket handshake: optional `Origin`; when present it must match the request's HTTP(S) origin.
- MCP call: `name: str`, `arguments: dict`; read scope requires an explicitly read-classified tool and read-classified operation.
- Approval continuation: `action_id`, expected `tool`, normalized `arguments`, and executing `agent`.
- Live-context path: workspace-relative string accepted only by the shared workspace policy.
- Android paste: confirmed `text` and focused accessibility node; only ACTION_SET_TEXT may apply that text.

### Outputs

- Rejected WebSocket: close code `1008`.
- Denied MCP call: existing `MCPError` scope-denial contract.
- Rejected approval continuation: existing action envelope with an error and no side effect.
- Completed approval replay: existing completed envelope and receipt.
- Recovered action: `interrupted` or `uncertain`, both valid terminal statuses.
- Refused live-context file: omitted from returned file snapshots.
- Failed Android ACTION_SET_TEXT: `false`; no ACTION_PASTE fallback.

## 5. File Blast Radius (`[MODIFY]` / `[NEW]` / `[DELETE]`)

### Web boundary

#### [MODIFY] [orb_preview.py](../../src/wren/ui/orb_preview.py)
- Boundary Change: Reject mismatched browser Origin values before WebSocket acceptance.

### MCP authorization and approval execution

#### [MODIFY] [auth.py](../../src/wren/core/auth.py)
- Boundary Change: Replace read-by-default tool denial logic with explicit read classification and operation-level checks.

#### [MODIFY] [server.py](../../src/wren/mcp/server.py)
- Boundary Change: Pass expected tool/arguments/agent into approval continuation and expose valid recovered statuses in the action filter schema.

#### [MODIFY] [agentwork.py](../../src/wren/agentwork.py)
- Boundary Change: Add valid interrupted state, atomic approved-to-executing claim, binding checks, and terminal replay protection.

### Workspace file policy

#### [MODIFY] [workspace.py](../../src/wren/bridge/workspace.py)
- Boundary Change: Expose one reusable workspace path-policy function.

#### [MODIFY] [live_context.py](../../src/wren/core/live_context.py)
- Boundary Change: Apply the shared workspace policy to explicit and discovered live-context files.

### Android paste integrity

#### [MODIFY] [WrenAccessibilityService.kt](../../android/app/src/main/java/com/dgf/wren/service/WrenAccessibilityService.kt)
- Boundary Change: Fail closed when ACTION_SET_TEXT fails; remove ACTION_PASTE fallback.

### Tests and contract

#### [MODIFY] [test_connect_api.py](../../tests/wren/test_connect_api.py)
- Boundary Change: Add cross-origin rejection and same-origin compatibility tests.

#### [MODIFY] [test_delegation.py](../../tests/wren/test_delegation.py)
- Boundary Change: Verify every registered MCP tool and dual-mode operation is classified.

#### [MODIFY] [test_agentwork.py](../../tests/wren/test_agentwork.py)
- Boundary Change: Verify unapproved/mismatched denial, single replay execution, and valid recovery statuses.

#### [MODIFY] [test_live_context.py](../../tests/wren/test_live_context.py)
- Boundary Change: Verify explicit and discovered secret filenames are refused.

#### [NEW] [test_android_paste_contract.py](../../tests/wren/test_android_paste_contract.py)
- Responsibility: Guard the Android source contract that confirmed paste has no clipboard fallback.

#### [NEW] [safety-boundaries.md](../../docs/architecture/safety-boundaries.md)
- Responsibility: Preserve the approved boundary contract and verification evidence.

## 6. System Invariants (Must ALWAYS Be True)

- Pre-condition: A WebSocket with an Origin is accepted only when its origin matches the request authority and scheme.
- Pre-condition: A read-scoped MCP call names a read-classified tool and read-classified operation.
- Pre-condition: Approval execution starts only from `approved` state with matching tool, normalized arguments, and agent.
- Post-condition: A completed approval replay returns its receipt without invoking the mutation.
- Invariant: Every persisted action status belongs to `_ACTION_STATUSES`.
- Invariant: Live-context file snapshots obey the same path policy as workspace file tools.
- Invariant: Android confirmed text is applied only by ACTION_SET_TEXT or the operation fails.

## 7. Failure Modes & Degradation

- Cross-origin WebSocket: close `1008` before acceptance.
- Unknown or write-classified MCP tool under read scope: deny through existing MCPError.
- Unapproved, mismatched, active, or terminal non-completed action: return an action envelope error without mutation.
- Concurrent approval replay: one atomic claim executes; the other request does not invoke the mutation.
- Recovery (Stage 1A supersession of this section's earlier general rule): pending actions and approved-but-unclaimed actions, with their durable approvals, survive restart and remain exactly continuable. Any other non-executing active action recovers as `interrupted`; an action already claimed/executing recovers as `uncertain`. Each transition writes one durable recovery event in the same transaction, and no interrupted or uncertain action is retried automatically. This is an explicit Stage 1A change to the recovery rule only; the Stage 0 boundary findings and evidence above stand unchanged.
- Secret live-context path: skip the file; preserve other valid snapshots.
- Android ACTION_SET_TEXT failure: return `false`; never paste clipboard content.

## 8. Verification & Status Metadata

- Automated Verification Commands: targeted pytest modules under the network-isolated Bubblewrap sandbox, then the full Python suite and Ruff.
- Manual / Live Verification: Android debug build; optional device check that a failed ACTION_SET_TEXT reports failure and leaves the focused field unchanged.
- Python Verification: `461 passed, 143 subtests passed in 150.92s` in a network-isolated sandbox with loopback, Xvfb, non-root Chromium, read-only source, and private writable artifacts.
- Changed-File Lint: Ruff passed for every changed Python source and test file.
- Full-Repository Lint: the two pre-existing E501 violations in `src/wren/browser/session.py` were wrapped during Stage 1A, which brought that file inside its blast radius; `src/wren` and `tests/wren` now report only the unrelated `tests/wren/test_voice_pipeline.py` import-order finding.
- Android Verification Blocker: `./gradlew --offline --no-daemon :app:assembleDebug` could not start because Gradle 8.9 is not cached and the isolated sandbox cannot resolve `services.gradle.org`; no Android compilation was performed. Source-contract coverage passed.
- Post-Implementation Audit: PASS. Blast radius matched; all seven invariants have regression coverage; all three approval continuation call sites pass tool, arguments, and agent; no secret material or unrelated source changes were introduced.
- Status: AUDITED (2026-11-28)
- Downstream Consumers: FastAPI WebSocket clients, MCP clients and agent tokens, AgentWorkspace approval continuations, live-context REST/WebSocket/MCP consumers, Android floating orb.

## Deterministic ML & Cost
- Baseline: unmeasured — blocked-action correctness and false-allow incidents (target: 0 false allows).
- ML seam: None — deterministic allow/deny policy, hard safety stops, and explicit approval checks are sufficient because safety boundaries must never be learned or relaxed by a score; reopen only if never for boundary decisions; a separate non-safety classifier may be proposed elsewhere.
- Determinism: Fixed deterministic rules, ordered inputs, explicit tie-break, and versioned rule inputs; no model or learned parameter in this path.
- Data & eval: Not applicable (no model, no labels); any future seam follows the fleet policy with human labels only, frozen split hash, shadow mode, 95% Wilson interval + n.
- Cost target & measurement: No new LLM cost; measure blocked-action audit pass rate and reviewer minutes per 1,000 checks; abort on any false allow.
- Fallback: Deny and stop on unknown, missing, or conflicting state; hard boundaries stay first.
- Status: off (no ML active in this contract).
