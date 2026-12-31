# Subsystem Contract: WREN-CONCIERGE (native shell + tower touch + SWE hands)

> [!IMPORTANT]
> **STATUS: APPROVED by owner 2026-12-29** — all three embedded decisions accepted as recommended: minimal 6-verb set, irreversible list (delete/send/purchase/publish/credentials/system-config), sideloaded signed APK. Memory implementation source: VAAC Hermes learning-loop pattern (owner 1B). Implementation authorized per slice plan.

Lifecycle: ~~DRAFT~~ → ~~UNDER_REVIEW~~ → **APPROVED** → IMPLEMENTED → AUDITED
Upstream: docs/architecture/2026-12-29-wren-concierge-design.md (owner-approved design)
Downstream: OPS/queue order contract (delegation), dgf-ops workstation bridge (voice transport)

## 0. Phase 1 Exploration Findings (7-Vector Diagnostic)

- **Architecture & Role:** agentwork.py is already a 1573-line governed action framework (principals, per-minute/day quotas, write_allowed flags). The touch plane MUST register verbs inside it — building any parallel action system duplicates a solved problem (Ponytail rung 2: reuse).
- **Edge Cases:** X11 verified on the tower (`XDG_SESSION_TYPE=x11`), so xdotool input injection works — but xdotool targets the wrong window silently if focus races; every consequential verb needs focus verification at actuation time, not at decision time. Zero-state: no Android device enrolled → shell plane simply inactive, never blocking desk operation.
- **Invariants:** (1) irreversible-class verbs (delete/send/purchase/publish/credential-touch) NEVER execute without a fresh owner voice-confirmation token; (2) every actuation writes an agentwork ledger row BEFORE execution so a crash never loses the audit trail; (3) Wren never holds seat or provider credentials — delegation is orders-only.
- **Future Scalability:** screenshot-diff perception at action cadence (not continuous video) scales to multi-minute sessions; 10x action volume only multiplies disk ledger rows, already indexed by agentwork.
- **Failure Modes:** input injection failure is detectable by post-action screenshot-diff absence — fail closed, narrate to owner, never blind-retry consequential verbs. Phone shell background kill → degraded push-to-talk mode, never silent death.
- **Neighbor Interactions (2nd Invocation Paths):** TWO paths exist to the same muscles: (a) the desktop orb UI and (b) the phone shell — both must drive the SAME verb dispatcher, or phone-issued actions would bypass agentwork quotas. Also: delegated seats could theoretically re-delegate through Wren — one-level delegation rule enforced in the hands bridge.
- **Six-Month Sanity:** no new vendor dependencies; Android SDK already installed on the tower (build-tools + cmdline-tools verified); xdotool/ydotool already installed; pyautogui absent and unnecessary (rung 3/4 hold).
- **Deterministic ML & Cost:** perception verification uses structural checks (window focus, X11 tree) before any vision model call; Gemini Live vision reserved for consequential-action verification only. Baseline cost per concierge session target: voice minutes as today + ≤2 vision frames per consequential verb. Shadow-measure first week.

## 1. Domain & Responsibilities

- Primary: one concierge loop — owner voice in, Wren answers/acts/delegates with ledgered accountability.
- IN scope: Android native shell (overlay orb + background audio + reconnect), tower X11 touch verb dispatcher inside agentwork, hands bridge minting OPS queue orders, voice-narrated status, AND the evolving memory plane (owner amendment 1B 2026-12-29): permanent per-owner learning memory — spelling corrections, speech-pattern adaptation, articulation improvement — treated as load-bearing safety infrastructure, not a feature.
- OUT of scope: iPhone anything, phone-as-touch-target, continuous video perception, new credential custody, delegated-seat internals, multi-machine control.

## 2. File Blast Radius (initial — plan-mode slices refine per step)

### Ren repo
- [MODIFY] src/wren/agentwork.py — register touch verb classes + irreversible-class marker
- [MODIFY] src/wren/screen/inspector.py — expose focus-verification + diff primitives for actuation
- [NEW] src/wren/touch/dispatcher.py — typed verb execution through xdotool, ledger-first
- [NEW] src/wren/touch/perception.py — screenshot-diff verification loop
- [NEW] src/wren/hands/bridge.py — OPS queue order minting + tracking + voice summaries
- [MODIFY] src/wren/ui/native_orb.py — touch-status surface (reuse existing 216-line orb)
- [NEW] tests/test_touch_dispatcher.py, tests/test_touch_perception.py, tests/test_hands_bridge.py
- Shell: [NEW] shell/android/ — Kotlin or hybrid project (decision recorded after capability spike, itself part of slice 1)

### OPS repo
- [NEW] docs/architecture/wren-hands-order-contract.md — the order schema Wren may mint (bounded subset of queue order format)
- No changes to ops-queue-runner.py — Wren consumes the existing contract.

### NEVER files (blast-radius exclusions)
- No systemd units, no router source/config, no vault/secrets paths, no peer seat repos, no dgf-ops workstation bridge internals (transport already stable).

## 3. Invariants (enforced by tests)

1. Irreversible verbs refuse execution without a confirmation token ≤30s old bound to the exact action hash.
2. Every actuation writes its ledger row first; a dispatcher crash mid-verb still leaves complete evidence.
3. Touch dispatcher refuses actuation when target-window focus verification fails.
4. Hands bridge mints orders only in the bounded schema; anything outside fails validation before file creation.
5. All tests hermetic: Xvfb virtual display for touch; zero live model calls; zero real queue mutation.

## 4. Slice plan (each TDD, 2-5 min loops, atomic commits)

1. Shell capability spike: Android overlay-window + foreground-service audio proof on owner device — decides shell technology with evidence. GO/NO-GO gate for the shell plane.
2. Touch dispatcher + perception in Xvfb with the minimal verb set (click/type/key/scroll/focus-open).
3. Agentwork integration: irreversible-class guard + voice-confirmation token flow.
4. Hands bridge + bounded order schema + one end-to-end delegation to a test lane.
5. Voice-loop wiring: act/delegate decisions narrated through the existing Gemini Live session.
6. Memory plane slice 0: inventory existing src/wren/memory/store.py; then correction tables + taxonomy + re-parse loop with the measurable-improvement harness (weekly correction-recall rate metric).
7. Phone shell full build on the proven spike technology; owner device acceptance.


## 4a. Evolving Memory Plane (owner amendment — load-bearing for safety)

Owner directive: "Without the learning memory, Wren cannot fully be capable." Misheard or
misunderstood speech is the root cause of incorrect irreversible actions, so memory is a
safety system here, not a convenience.

### Requirements
- Permanent, evolving, per-owner memory: Ren must get better over time at how his owner talks — vocabulary, cadence, names, spellings, domain terms.
- Correction capture: every time the owner corrects Wren ("no, I said X"), that correction is durably stored and applied to future transcription interpretation and action parsing.
- Pre-action verification: before any irreversible-class verb, ambiguous speech resolves AGAINST execution — memory-backed confidence scoring decides whether to act, ask, or refuse.
- Memory travels with the concierge: the same memory serves desk voice, phone shell, and touch decisions — one brain, all surfaces.

### Ground truth verified
- Ren already has src/wren/memory/store.py (existing memory store — extent unassessed, slice 0 must inventory before any new build; Ponytail rung-2 reuse applies).
- Fleet memory infrastructure exists (Qdrant + FastEmbed, already mounted as MCP) — shared/private memory pattern proven across seats.

### OWNER DECISION 2026-12-29 — implementation source: the VAAC Hermes pipeline learning loop (1B)
Verified on disk: backend/app/hermes/ is a guardrailed extraction pipeline — structured
domain knowledge as inspectable tables (fee_patterns.py, treatment_mapping.py), guardrail
checks before commit (guardrails.py), source reverification, and a SQL-backed reattempt
queue (migrations 0002/0021) where failures are classified and retried with corrections.
Adapted pattern for Wren:
- speech-correction knowledge as structured inspectable tables (never opaque weights) — owner can read and edit exactly what Wren has learned
- mishearing taxonomy mirroring Hermes failure classification: correction entries carry cause-classes (homophone, name, number, domain-term, cadence)
- re-parse-with-correction loop mirroring the reattempt queue: failed or corrected utterances re-enter interpretation with the correction applied, outcome recorded — measurable improvement over time, same as the clinic pipeline
- guardrail position identical: verification before commit — memory confidence checked before irreversible verbs, exactly as Hermes guardrails gate extraction commits

### Invariants added
6. Memory writes never contain credential material — correction entries are scanned by the existing redactor before persistence.
7. Irreversible verbs check memory-backed confidence; unrecognized or first-heard critical nouns (names, file paths, numbers) trigger voice confirmation even in full-concierge mode.
8. Memory is per-owner private — never synced to shared fleet memory without explicit classification.

### Blast radius additions
- [MODIFY] src/wren/memory/store.py — extend (not replace) with correction-log + confidence layers after slice-0 inventory
- [NEW] src/wren/memory/corrections.py — correction capture + application at transcription-parse time
- [NEW] tests/test_memory_corrections.py — hermetic learning-loop proof: correction stored, recalled, applied, never credentials

## 5. Open decisions for owner (embedded in approval)

- 1. Verb-set v1: minimal 6-verb set (recommended) vs broad 15-verb set.
- 2. Irreversible list membership: propose delete/send/purchase/publish/credentials/system-config — amendable.
- 3. Shell distribution: sideloaded signed APK (recommended v1) vs Play-internal-track.
- 4. Memory implementation source: RESOLVED — VAAC Hermes pipeline learning-loop pattern (owner decision 1B, see 4a).

## 8. Implementation Entrypoint (for executing sessions)

Start here, in order, strictly inside the File Blast Radius:
1. Slice 1 — Android capability spike: minimal Kotlin APK proving SYSTEM_ALERT_WINDOW overlay + foreground-service audio + reconnect on the owner's device. GO/NO-GO gate for the shell plane; record evidence in the spike receipt.
2. Slice 2 — touch dispatcher + perception in Xvfb (tests first, hermetic, per plan-mode TDD loop).
3. Memory slice 0 (inventory src/wren/memory/store.py) may run in parallel with slice 2 — it is independent.
Per-slice discipline: failing test first, RED for the expected reason, minimal implementation inside blast radius, GREEN + zero regressions, atomic commit per slice. Contract amendments require owner approval — decline scope creep and note it.

## Deterministic ML & Cost

- **Baseline:** Deterministic X11 focus/tree checks and existing Gemini Live voice session; vision frames capped at ≤2 per consequential verb.
- **ML seam:** None — action gating, focus verification, quota enforcement, and speech-correction lookup tables are deterministic inspectable rules (no new local ML model in this contract; voice/vision remain behind existing approved session APIs).
- **Determinism:** Identical verb payload, focus-window ID, confirmation-token hash, and ordered correction table always yield the exact same ALLOW/ASK/REFUSE decision with zero random sampling.
- **Data & eval:** Hermetic Xvfb unit suites (`test_touch_dispatcher.py`, `test_touch_perception.py`, `test_hands_bridge.py`, `test_memory_corrections.py`) with zero live model calls; weekly owner-correction recall tracked in shadow mode first.
- **Cost target & measurement:** Zero extra LLM cost for non-consequential verbs (structural X11 checks only); measure voice minutes and vision-frame count per concierge session during week-1 shadow run with no unmeasured savings claims.
- **Fallback:** If focus verification, screenshot-diff perception, or confirmation token check fails or times out, fail closed (no actuation) and narrate the block to the owner.
- **Status:** Contract approved; deterministic rules active before any optional model check.
