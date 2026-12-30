# Wren Concierge — Native Shell + Computer-Use Design (DRAFT v0.1 for owner review)

Owner vision 2026-12-29: elevate Wren into the true concierge — voice + vision + touch,
with headless SWE-agent hands underneath, shipped as one coherent product.
Owner decisions: touch targets tower first / phone later; "SwayAgent" means a headless
software-engineering agent Wren delegates build work to; native shell + touch contracted
together; autonomy = full concierge within scope.

## 1. Ground truth already on disk (verified, not assumed)

- `src/wren/screen/inspector.py` — screen vision/inspection already exists.
- `src/wren/browser/session.py` — browser control session already exists.
- `src/wren/agentwork.py` — an action/approval ledger already exists (ApprovalPending, ActionNotFound, LimitExceeded classes).
- `src/wren/ui/native_orb.py` — a native orb surface already exists on desktop.
- Voice loop live: Gemini Live desk voice + LiveKit phone voice (released 2026-12-29).
- Fleet queue seats (devin/antigravity/qoder/brock/etc.) already execute headless orders through OPS/queue — proven machinery, zero new invention needed for delegation.

## 2. Architecture — three planes

### A. Native phone shell (owner-approved 1B)
- Thin native Android wrapper (Kotlin shell or Capacitor-class webview-native hybrid — decision in plan-mode after capability test) holding the same HTTPS+WSS transport already live.
- Background audio session like a phone call: foreground-service audio, wake-lock while conversation active, reconnection logic.
- Floating orb overlay (Android SYSTEM_ALERT_WINDOW) — the orb persists over other apps, collapsible, tap-to-talk.
- No app-store dependency required for v1: sideloaded signed APK on owner devices.
- iPhone honestly out of scope for v1 (iOS forbids exactly what the design needs).

### B. Touch plane — tower computer-use (first target)
- Input actuator: X11/Wayland input injection (xdotool/pyautogui-class) + screenshot perception loop through the existing screen inspector.
- Action grammar: bounded verb set — click/type/scroll/open/focus/key/drag — each a typed action in the existing agentwork ledger.
- Perception: screenshot-diff loop at action cadence, not continuous video; Gemini Live native vision for verification of consequential actions.
- Scope confinement: allowed application set + filesystem write-scope, enforced in the actuator, not in the prompt.
- Blast-radius guardrails (engineering necessity, not permission gating): irreversible classes — delete, send, purchase, publish, credentials — are architecturally separated verbs that require the owner's voice confirmation token even in full-concierge mode. Everything else: autonomous.

### C. Hands plane — headless SWE delegation
- Wren mints OPS queue orders to fleet seats for build work — using the existing proven queue contract, not a new runtime.
- The invisible layer: a small Python bridge ("hands bridge") translating Wren's intentions into order format, tracking state, reporting back in voice-appropriate summaries.
- Wren never holds seat credentials — orders only, exactly as every other seat does.

## 3. The concierge loop (one voice interaction)

1. Owner speaks → Gemini Live session.
2. Wren decides: answer / act / delegate.
3. Act = touch verbs on tower with live verification; delegate = minted order with status tracking; both narrated naturally.
4. Completion + failures surface in voice and in the agentwork ledger.

## 4. Failure-mode honesty (designed, not discovered)

- Input injection on the wrong window → focus-verification before every consequential verb.
- Vision misread → no irreversible verb executes on vision confidence alone; structural confirmation (UI tree or app-level API) required where available.
- Phone shell battery/background kills → foreground-service + reconnect; degraded mode = push-to-talk instead of always-on.
- Delegation loops → one-level delegation only: Wren may mint orders, delegated seats may not mint further orders through Wren.

## 5. Explicitly out of scope for v1

- iPhone shell, phone-as-touch-target (Android accessibility service — later phase).
- Continuous video perception, multi-machine control, third-party computer-use vendor APIs.
- Any new credential custody.

## 6. Open decisions for plan-mode

- Shell technology: native Kotlin vs hybrid webview wrapper (decided by a 1-day capability spike on overlay + background audio).
- Input injection backend for the tower's exact display server (X11 vs Wayland verified on the tower).
- Verb-set v1 size (small+proven vs broad).

## 7. Verification posture

- Touch verbs: hermetic virtual-display tests (Xvfb) with screenshot assertion.
- Shell: device-in-hand acceptance by owner, exact latency + reconnection measurements.
- Delegation: existing queue test harness, zero new secrets.
