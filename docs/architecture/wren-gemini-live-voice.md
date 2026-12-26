# Subsystem Contract: WREN_GEMINI_LIVE_VOICE

> [!IMPORTANT]
> **User Review Required:** This contract routes Wren's voice conversations through Gemini Live (speech-to-speech, metered Google API) instead of the zero-LLM-cost cascaded pipeline as the preferred path, with deterministic fallback. Key custody never leaves the workstation bridge. LiveKit telephony is explicitly OUT of scope for v1 — see open question in §1.

## 0. Phase 1 Exploration Findings (7-Vector Diagnostic)
- **Architecture & Role:** Wren already owns a cascaded voice pipeline (faster-whisper STT → dgf-router LLM → NeuralTTS) assembled in `core/controller.py` with clean processor seams. The workstation bridge (`dgf-ops/workstation/gemini_live_ws.py`, port 8787) already implements the entire hard half: Google BidiGenerateContent session, server-side key custody, spend-cap/quota/auth error classification, barge-in events, tool execution with Dev-root guards. Ponytail verdict: reuse the bridge; Wren needs only a thin websocket voice backend — no new server, no new key custody, no provider framework.
- **Edge Cases:** (a) streaming mic audio to Live 24/7 would burn metered minutes — wake-word/PTT gating must arm Live exactly as it arms the cascaded pipeline today; (b) quota/spend-cap errors can arrive mid-turn as error frames; (c) barge-in arrives as `interrupted` and local playback must flush within one audio chunk; (d) bridge down = connection refused, must fail fast without hanging the voice loop; (e) empty/whisper-only turns must not open Live sessions.
- **Invariants:** (1) no Gemini key material ever enters Wren's process, env, logs, or repo — the bridge holds it; (2) exactly one voice backend speaks per turn — never cascaded and Live simultaneously; (3) all audio stays in RAM (existing zero-disk-write rule); (4) remote-session yield drops Live audio exactly as it drops cascaded audio.
- **Future Scalability:** the bridge is already multi-client (dashboard orbs use it today); Wren is one more ws client. The binding constraint is shared Live quota, so the circuit breaker and fallback ordering matter more than throughput.
- **Failure Modes:** classified bridge errors map to deterministic breaker states: `network` → retry next turn; `quota`/`spend_cap` → cooldown breaker (session-scoped); `auth` → disable Live until process restart; mid-stream socket close → abort turn silently, next turn uses cascaded. No flapping per-turn.
- **Neighbor Interactions (2nd Invocation Paths):** (a) dashboard orbs share the same bridge endpoint and the same Google quota — cost attribution stays visible in bridge logs; (b) `lv-bridge.service` (goose/DashScope) is a separate legacy path, untouched; (c) Wren's phone/telegram gateway is text-only and unaffected; (d) the cascaded pipeline must remain fully exercised as the fallback path — it is a neighbor that must not rot; (e) `remote_session_active` yield must gate Live streaming identically.
- **Six-Month Sanity:** one backend module (~350 lines), one breaker, controller seam, tests. No abstraction layers invented. If Google retires the Live model, only the bridge's model pin changes — Wren's client is model-agnostic.

## 1. Domain & Responsibilities
- Primary Responsibility: give Wren natural low-latency speech-to-speech conversation through Gemini Live, reached exclusively through the local workstation bridge, with the existing cascaded pipeline as deterministic fallback.
- Scope Boundary: mic-frame streaming to the bridge, 24 kHz PCM playback, transcript surfacing into Wren's existing conversation events, breaker-governed backend selection, cost telemetry logging.
- Out of Scope: dashboard UI changes, bridge internals, LiveKit server operations, any key provisioning, TTS archive-to-Drive behavior (cascaded-only, unchanged).
- Scope Expansion (owner decision 1B, 2026-12-26): LiveKit phone audio is IN scope — Wren's phone-companion orb UI gains a LiveKit voice client; the dgf-voice room agent gains a persona seam so the phone voice speaks as Wren.

## 2. Knowledge Boundaries (Encapsulation)
- Permitted Knowledge: bridge ws URL (`ws://127.0.0.1:8787/ws/voice/gemini-live`), bridge wire protocol (binary PCM16LE frames + JSON control events), Wren's own pipeline/turn state.
- Forbidden Knowledge: Gemini API keys or any secret material, bridge internals beyond the documented wire protocol, dashboard state, router seat keys (LLM fallback path already owns those).

## 3. Strict Prohibitions ("NEVER" Rules)
> [!CAUTION]
> - Wren must NEVER read, receive, log, or persist any Gemini/LiveKit credential — key custody stays on the bridge alone.
> - Wren must NEVER stream mic audio to the bridge before wake-word/PTT arming — no always-on Live burning.
> - Wren must NEVER run both voice backends in the same turn or overlap playback.
> - Wren must NEVER write Live audio to disk (RAM only, same as cascaded).
> - Wren must NEVER change the bridge, the router, or model pins — the Live model pin belongs to the bridge alone (Zero Argon law enforced there).
> - Implementation must NEVER touch files outside the §5 blast radius.

## 4. Boundary Schemas & Data Contracts
### Inputs
- Mic frames: PCM16LE mono 16 kHz, 512-sample chunks (existing `audio/capture.py` format — byte-identical to bridge input contract).
- Control events to bridge: `{"type":"audio_end"}`, `{"type":"close"}`, optional typed text turns.
### Outputs
- Bridge binary frames: PCM16LE mono 24 kHz model audio → playback via ffplay raw-pcm pipe (`-f s16le -ar 24000 -ac 1`), gapless per turn.
- Bridge JSON events consumed: `setup`, `input_transcript`, `output_transcript`, `interrupted`, `turn_complete`, `error` (classified: spend_cap/quota/auth/network/upstream).
- Surfaced to Wren conversation layer: user transcript, assistant transcript, turn-complete — identical shape to cascaded pipeline events.

## 5. File Blast Radius (`[MODIFY]` / `[NEW]` / `[DELETE]`)

### Voice backend layer
#### [NEW] [live_backend.py](file:///home/chandler/Dev/repos/Ren/src/wren/voice/live_backend.py)
- **Responsibility:** websocket client to the bridge — stream armed mic frames, receive/play 24 kHz audio, emit transcript/turn events, implement the error-class circuit breaker. Single responsibility, model-agnostic, zero key material.
### Controller integration
#### [MODIFY] [controller.py](file:///home/chandler/Dev/repos/Ren/src/wren/core/controller.py)
- **Boundary Change:** backend selection seam — Live preferred when breaker closed and bridge reachable; cascaded otherwise; identical arming/yield/interrupt semantics on both paths.
### Configuration
#### [MODIFY] [cli.py](file:///home/chandler/Dev/repos/Ren/src/wren/cli.py)
- **Boundary Change:** one operator flag/env surface (`WREN_VOICE_BACKEND=live|cascade|auto`, default `auto`) documented in `--help`; no other CLI change.
### Phone voice layer (owner 1B expansion)
#### [NEW] [livekit_relay.py](file:///home/chandler/Dev/repos/Ren/src/wren/voice/livekit_relay.py)
- **Responsibility:** relay loopback bridge `/api/voice/livekit-token` mints to authenticated phone clients; zero credential material in Wren — the JWT session token passes through untouched.
#### [MODIFY] [orb_preview.py](file:///home/chandler/Dev/repos/Ren/src/wren/ui/orb_preview.py)
- **Boundary Change:** phone orb HTML gains a push-to-talk voice control wired to a LiveKit room client; vendored client asset served locally; token fetched through the relay; voice state surfaced in the orb UI.
#### [NEW] [livekit-client.umd.js](file:///home/chandler/Dev/repos/Ren/src/wren/ui/assets/livekit-client.umd.js)
- **Responsibility:** vendored pinned LiveKit browser client (hash-pinned from dgf-ops node_modules); zero external CDN dependency on the Tailnet path.
### Voice persona seam (dgf-voice repo, owner 1B expansion)
#### [MODIFY] [config.py](file:///home/chandler/Dev/repos/dgf-voice/src/config.py)
- **Boundary Change:** optional `DGF_VOICE_PERSONA_FILE` env — path to a persona instructions file; absent means unchanged default behavior.
#### [MODIFY] [agent.py](file:///home/chandler/Dev/repos/dgf-voice/src/agent.py)
- **Boundary Change:** workstation-mode agent instructions load from the persona file when configured; no behavioral change when unset.
#### [NEW] [test_persona_seam.py](file:///home/chandler/Dev/repos/dgf-voice/test/test_persona_seam.py)
- **Responsibility:** prove persona file loading, default fallback, and empty/missing-file behavior.
### Tests
#### [NEW] [test_live_backend.py](file:///home/chandler/Dev/repos/Ren/tests/test_live_backend.py)
- **Responsibility:** hermetic fake-bridge ws server tests — frame round-trip, transcript parsing, interrupted flush, breaker state transitions per error class, fallback engagement, no-key invariant scan.
#### [MODIFY] [test_wave3_ren.py](file:///home/chandler/Dev/repos/Ren/tests/test_wave3_ren.py)
- **Boundary Change:** regression assertions that the cascaded path still assembles unchanged when Live is disabled (fallback neighbor does not rot).
#### [NEW] [test_livekit_relay.py](file:///home/chandler/Dev/repos/Ren/tests/test_livekit_relay.py)
- **Responsibility:** hermetic tests of the token relay — loopback-only upstream enforcement, pass-through fidelity, auth gating, bridge-down degradation.

## 6. System Invariants (Must ALWAYS Be True)
- Pre-condition: before a Live session opens, wake-word/PTT arming has fired AND the breaker is closed AND remote session is inactive.
- Post-condition: after every turn (ok, error, or aborted), playback buffers are empty and exactly one backend owns the next turn.
- Invariant: at all resting states, zero bytes of key material exist in the Wren process, and zero mic frames flow anywhere while disarmed.

## 7. Failure Modes & Degradation
- Bridge unreachable/refused → cascaded for the turn; breaker half-open retry next turn.
- `quota` / `spend_cap` error frame → breaker opens for the process session; all later turns cascaded; owner-visible log line.
- `auth` error → Live disabled until restart (key faults do not heal per-turn).
- Socket close mid-turn → abort turn, flush playback, cascaded next turn.
- `interrupted` → flush playback within one chunk; turn state resets exactly like cascaded barge-in.

## 8. Verification & Status Metadata
- **Automated Verification Commands:** `cd /home/chandler/Dev/repos/Ren && .venv/bin/python -m pytest tests/test_live_backend.py tests/test_wave3_ren.py -x -q` then full `.venv/bin/python -m pytest -x -q`
- **Manual / Live Verification:** with bridge healthy, one wake-word turn produces Live audio + transcripts in Wren logs; with bridge stopped, the same turn completes cascaded; `grep` of Wren process env and logs shows no key material.
- **Status:** APPROVED (owner decision 1B, 2026-12-26 — scope expanded to include LiveKit phone audio)
- **Downstream Consumers:** Wren native orb voice loop; fleet voice cost telemetry.

## 9. Deterministic ML & Cost
- **Baseline:** cascaded turn cost ≈ 0 LLM tokens (free lanes) + metered TTS characters (Deepgram/DashScope) per reply; quality metric = completed spoken turns with correct transcripts.
- **ML seam:** None — backend selection is a deterministic circuit-breaker rule over classified error strings; no model needed.
- **Determinism:** rule version pinned in `live_backend.py` (`BREAKER_RULE_V1`); same error class sequence → same breaker state, byte-for-byte in tests.
- **Data & eval:** hermetic fake-bridge fixtures labeled by hand; frozen test vectors in the test file; no production training data.
- **Cost target & measurement:** measure Live minutes + cascaded TTS characters per completed turn in Wren logs for 7 days post-launch; abort criterion — if Live cost per completed turn exceeds the cascaded baseline with no owner-visible quality benefit, flip default to `cascade` (one-line config revert).
- **Fallback:** deterministic cascaded pipeline on any breaker-open state; hard safety/seat/owner gates untouched.
- **Status:** off — shadow measurement begins at implementation.
