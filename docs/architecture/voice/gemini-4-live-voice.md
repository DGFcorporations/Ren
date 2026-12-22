# Subsystem Contract: Ren Gemini 4 Live Bidirectional Voice (`wren.voice.live`)

> [!IMPORTANT]
> **User Review Required (Status: `DRAFT`):** This contract adds an owner-approved, opt-in Gemini 4 Live speech-to-speech backend beside Ren's existing Qwen TTS / Deepgram Aura / faster-whisper chain. It does **not** authorize implementation, activation, credential use, push, or replacement of the current voice stack. Critical review items: (1) Gemini Live is a non-repeatable cloud model, (2) native live mode cannot honestly preserve today's zero-provider-call fast-command guarantee unless a local pre-gate is added, and (3) the credential grant path is blocked until the owner releases the paused Snow lane.

- **Upstream contract:** [Ren Pipecat-Style Streaming Voice Pipeline](pipecat-voice-pipeline.md)
- **Parent roadmap:** [Ren upgrade roadmap](../ren-upgrade-roadmap.md)
- **Downstream consumers:** `WrenController`, Orb voice configuration, desktop hotkeys, MCP voice tools, Android companion transport
- **Contract lifecycle:** `DRAFT` — approver unavailable in the headless intake lane, so Phase 3 implementation is stopped.

## 0. Phase 1 Exploration Findings (7-Vector Diagnostic)

- **Architecture & Role:** Ren already has the correct transport-control plane in `src/wren/voice/`: typed frames, 512-sample/32 ms 16 kHz PCM capture, wake-word gating, Silero VAD, barge-in cancellation, and sentence TTS. Gemini 4 Live is a speech-to-speech backend, not a replacement for that frame pipeline: it accepts raw 16-bit little-endian PCM input at 16 kHz and returns raw 16-bit little-endian PCM output at 24 kHz over `BidiGenerateContent` WebSockets. `websockets 17.4` is already installed in Ren's virtual environment and `google-genai` is not, so the minimal seam is a raw-WebSocket adapter with no new dependency.
- **Edge Cases:** The API closes idle `BidiGenerateContent` sessions after 120 seconds without post-setup client input, ping/pong does not reset that timer, audio-only sessions are limited to 15 minutes without compression, and long connections receive `GoAway` before roughly 60 minutes. Ren must therefore not pre-warm idle Gemini sessions; it must open on speech/wake activation, send input promptly after `setupComplete`, close during long pauses, and use session resumption only when a resumption handle exists.
- **Invariants:** Current invariants that must remain true are: zero audio files on disk, no local wake/VAD/barge-in while `remote_session_active` is true, monotonic `turn_id` cancellation, no stale audio after `InterruptFrame`, no secret values in tracked files/logs/prompts, existing push-to-talk and MCP surfaces keep working, and the legacy Qwen/Deepgram/VoiceStudio/espeak chain remains available. The model identifier must be exactly `models/gemini-4-live`; retired Gemini 3.8 pins are forbidden.
- **Future Scalability:** A single controller-owned live coordinator can serve desktop hotkeys, Orb REST/WebSocket, MCP, and future Android PCM input without duplicating sessions. Bounded queues and one active upstream session per controller prevent unbounded memory, overlapping responses, and cost amplification if several clients connect at once.
- **Failure Modes:** Missing/disabled credentials, setup rejection, close codes `1008`/`1011`, network drop, `GoAway`, empty model audio, missing transcription, or a client interrupt must fail closed into the existing captured-WAV chain exactly once: local transcription (`CloudHybridSTT` then faster-whisper), existing text LLM path, then Qwen/Deepgram/VoiceStudio/espeak. Retry storms and duplicate audible replies are forbidden.
- **Neighbor Interactions (2nd Invocation Paths):** Voice enters through desktop hotkeys, Orb `/api/listen/*` and `/api/speak`, Orb/WebSocket `/ws/connect`, MCP tools, and controller-internal `speak_async`/`speak_stream_async`; all must converge on the same backend selector and interrupt semantics. `VoicePipeline._handle_utterance` currently executes STT/LLM/TTS synchronously inside the audio-reader callback path, which is incompatible with true bidirectional streaming; the implementation must move live turn execution to a bounded worker without changing the legacy synchronous fallback contract.
- **Six-Month Sanity:** A narrow adapter behind the existing frame pipeline avoids dependency and vendor lock-in, preserves the tested local chain, and allows Gemini Live to be removed or replaced by flipping one backend selector. The raw-WebSocket seam is larger than an SDK call but avoids adding the missing `google-genai` dependency and keeps the supply-chain surface unchanged.

## 1. Domain & Responsibilities

- **Primary Responsibility:** Manage Gemini 4 Live `BidiGenerateContent` sessions for Ren voice turns: authenticate server-side, stream microphone PCM, receive native audio/transcription/interruption events, play 24 kHz output incrementally, and fail back to the legacy voice chain without duplicate speech or unsafe action execution.
- **Scope Boundary (IN):**
  - Owner-approved opt-in backend selection and status reporting for `gemini-live` versus the existing legacy chain.
  - Low-level Gemini Live WebSocket session lifecycle, redacted logging, setup configuration, manual/automatic VAD boundary selection, resumption-handle handling, and close-code classification.
  - Streaming 24 kHz PCM playback with flush-on-interrupt behavior.
  - Conversion of Live events into Ren voice-pipeline concepts (`turn_id`, interrupt, transcript, reply completion, speaking level).
  - Hermetic fake-WebSocket tests and a separate owner-approved live verification procedure for latency, echo/VAD behavior, interruption, and fallback.
  - Runtime cost/latency instrumentation sufficient to compare Gemini Live against the legacy chain before any default activation.
- **Out of Scope (OUT):**
  - Implementation before this contract is explicitly approved.
  - Any use of the currently inherited `GEMINI_API_KEY` environment variable; the scoped vault-broker grant must be requested through Captain Snow after the owner releases `lane-paused-snow.flag`.
  - Direct browser/mobile use of the long-lived API key. Any future client-to-server integration must use ephemeral tokens under a separate contract.
  - Tool calling, Google Search grounding, video/screen streaming, proactive audio, voice replication, translation, or Android transport changes.
  - Reviewing, rewriting, or pushing the existing unpushed `pilot/voice-memory-browser` commit train; those commits require their own independent gate.
  - The `/agents/` or `/coding-agents/` website push.

## 2. Knowledge Boundaries (Encapsulation)

- **Permitted Knowledge:**
  - PCM frames and speech-boundary events from `wren.audio.capture` and `wren.voice`.
  - Public controller state needed for yield/interrupt decisions: `remote_session_active`, `is_speaking`, `tts.muted`, monotonic `turn_id`, and injected callbacks.
  - The presence and runtime value of exactly one broker-injected environment variable named `GEMINI_API_KEY`, used only in memory to form the WebSocket connection.
  - Redacted session metadata: state, close code, byte counts, token/usage metadata when returned by the API, latency timestamps, and whether a credential was present.
- **Forbidden Knowledge:**
  - No reads of shared workstation `.env` files, `/var/lib/ops-vault`, browser profiles, cookies, clipboard, memory database rows, or secret-store internals.
  - No raw user audio, raw transcripts, secret values, WebSocket URLs containing credentials, or resumption handles in logs, traces, tests, receipts, prompts, or persistent files.
  - No direct access to FastAPI request objects, MCP transport state, Android internals, or approval internals; integration happens through injected controller/pipeline interfaces.

## 3. Strict Prohibitions ("NEVER" Rules)

> [!CAUTION]
> - The subsystem must NEVER use, print, persist, embed, or test with a secret value that was not explicitly granted for this runtime scope; inherited environment variables are not evidence of a scoped grant.
> - The subsystem must NEVER write the API key, credential-bearing WebSocket URL, resumption handle, raw PCM, WAV, MP3, or Gemini output audio to disk, logs, traces, tests, receipts, prompts, or metrics labels.
> - The subsystem must NEVER use retired Gemini 3.8 model identifiers, unapproved newer models, or a model identifier from user input; the only allowed configured model is `models/gemini-4-live` unless the owner amends this contract.
> - The subsystem must NEVER activate Gemini Live by default, remove or demote the legacy Qwen/Deepgram/faster-whisper chain, or bypass the independent Qoder CLI gate/PAX shadow process.
> - The subsystem must NEVER stream microphone audio to Gemini while `remote_session_active` is true, while the microphone path is not explicitly armed for a voice turn, or after an interrupt/end-of-activity.
> - The subsystem must NEVER execute tools, shell commands, paste actions, browser actions, file writes, purchases, messages, deployments, or other mutations from Gemini output. Any future tool use requires the normal deterministic approval gates and a separate contract amendment.
> - The subsystem must NEVER block the audio capture callback, create unbounded queues, retry in a tight loop, keep an idle session open as a pre-warm pool, or emit duplicate fallback replies.
> - Hermetic tests must NEVER call the real Gemini endpoint or require a real credential, microphone, speaker, or network.
> - Implementation must NEVER touch files outside Section 5 or overwrite the existing uncommitted peer edits in documentation or voice code.

## 4. Boundary Schemas & Data Contracts

```mermaid
flowchart LR
    MIC["16 kHz PCM frames\n512 samples / 32 ms"] --> LOCAL["Existing wake + Silero VAD\npre-roll + echo gate"]
    LOCAL --> SEL["LiveBackendSelector\n deterministic gates first"]
    SEL -- "enabled + armed + credential present" --> LIVE["GeminiLiveCoordinator\none bounded worker/session"]
    SEL -- "disabled / unavailable / failure" --> LEGACY["Captured WAV fallback\nSTT -> LLM -> Qwen/Deepgram chain"]
    LIVE --> WS["BidiGenerateContent WebSocket\nmodels/gemini-4-live"]
    WS --> EVENTS["audio chunks / transcripts\ninterrupted / turnComplete / GoAway"]
    EVENTS --> PLAYER["PCMStreamPlayer\n24 kHz s16le, bounded buffer, flush"]
    EVENTS --> PIPE["VoicePipeline callbacks\ntranscript, speaking state, completion"]
    PIPE --> LEGACY
```

### Inputs

- `VoiceTurnStart`: `turn_id: int`, `source: Literal["wake", "ptt", "orb", "mcp", "android_future"]`, `sample_rate: int = 16000` — begins one armed voice turn; precondition is local wake/PTT authorization and no remote-session yield.
- `VoicePcmChunk`: `pcm: bytes` exactly 1024 bytes (512 samples), `sample_rate: int = 16000`, `rms: float`, monotonic timestamp — input audio in RAM only.
- `VoiceActivityEnd`: `turn_id: int`, `reason: Literal["local_vad", "manual_stop", "remote_yield", "timeout"]` — closes user activity for the turn.
- `VoiceInterrupt`: `turn_id: int`, `reason: str` — immediate cancellation/flush signal.
- `LiveBackendConfig`: `enabled: bool`, `model: Literal["models/gemini-4-live"]`, `voice_name: str`, `vad_mode: Literal["manual_local", "server_auto"]`, `max_output_buffer_ms: int`, `fallback_enabled: bool` — static owner-approved configuration; no secret material.

### Outputs

- `LiveAudioChunk`: `pcm: bytes` raw 24 kHz 16-bit little-endian mono audio, `turn_id: int`, monotonic sequence number — playable only while the turn is current.
- `LiveTranscript`: `text: str`, `kind: Literal["input", "interim_input", "output"]`, `turn_id: int` — displayed or passed to existing transcript normalization; never a command authority by itself.
- `LiveControlEvent`: `kind: Literal["setup_complete", "interrupted", "turn_complete", "goaway", "resumption_update", "closed", "error"]`, `turn_id: int`, redacted reason/close code.
- `LiveTurnResult`: `status: Literal["completed", "interrupted", "fallback", "failed"]`, latency measurements, token/usage metadata when present, redacted error class, fallback reason.
- `VoiceBackendStatus`: `backend: str`, `credential_present: bool`, `session_state: str`, `last_close_code: int | None`, `last_error_class: str | None`, latency percentiles, fallback counters — safe for `/api/voice/config` because it contains no secret or raw transcript/audio.

### Gemini protocol constraints used by the boundary

- WebSocket endpoint family: `BidiGenerateContent` on `wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent`.
- First message: `setup`; no input may be sent before `setupComplete`.
- Input audio: base64-encoded raw PCM with MIME type `audio/pcm;rate=16000`.
- Output audio: raw 16-bit little-endian PCM at 24 kHz; playback buffer must stay bounded and flush on `serverContent.interrupted`.
- Manual VAD is supported by disabling automatic activity detection and sending `activityStart`/`activityEnd`; server-automatic VAD remains an owner-selectable comparison mode.
- Sessions must close cleanly during long pauses because client inactivity closes the socket after 120 seconds and ping/pong does not count as activity.

## 5. File Blast Radius (`[MODIFY]` / `[NEW]` / `[DELETE]`)

Any file not listed below is strictly out of scope during Phase 3 execution. No files are deleted by this contract.

### Gemini Live boundary package (dependencies first)

#### [NEW] [live_events.py](file:///home/chandler/Dev/repos/Ren/src/wren/voice/live_events.py)
- **Responsibility:** Immutable internal event/result dataclasses (`LiveAudioChunk`, `LiveTranscript`, `LiveControlEvent`, `LiveTurnResult`, `VoiceBackendStatus`) with no provider wire types leaking into the pipeline.

#### [NEW] [gemini_live.py](file:///home/chandler/Dev/repos/Ren/src/wren/voice/gemini_live.py)
- **Responsibility:** Raw-WebSocket Gemini 4 Live session adapter: redacted endpoint construction, setup, manual/automatic activity messages, receive-loop parsing, close-code classification, resumption handling, and strict secret redaction. Uses installed `websockets 17.4`; adds no package dependency.

#### [NEW] [live_coordinator.py](file:///home/chandler/Dev/repos/Ren/src/wren/voice/live_coordinator.py)
- **Responsibility:** Controller-owned bounded worker that owns at most one active upstream session, applies deterministic enablement/yield/interrupt/fallback rules, measures latency/cost counters, and converts provider events into `live_events.py` boundary objects.

#### [NEW] [pcm_player.py](file:///home/chandler/Dev/repos/Ren/src/wren/voice/pcm_player.py)
- **Responsibility:** Incremental 24 kHz PCM playback with bounded buffering, exact flush-on-interrupt, playback-level callback, and clean fallback to the existing `NeuralTTS.play_audio_bytes` path when streaming playback is unavailable.

### Existing Ren integration (additive only)

#### [MODIFY] [frames.py](file:///home/chandler/Dev/repos/Ren/src/wren/voice/frames.py)
- **Boundary Change:** Add only frame types required to carry live-audio/control events through the existing pipeline; preserve all existing frame schemas byte-for-byte in behavior.

#### [MODIFY] [pipeline.py](file:///home/chandler/Dev/repos/Ren/src/wren/voice/pipeline.py)
- **Boundary Change:** Insert a deterministic backend selector and bounded worker handoff so live turns do not run inside the audio-reader callback; legacy captured-WAV execution remains the fallback and default until owner activation.

#### [MODIFY] [controller.py](file:///home/chandler/Dev/repos/Ren/src/wren/core/controller.py)
- **Boundary Change:** Build/inject the live coordinator, expose safe status, wire controller interrupts to the same monotonic cancellation path, and preserve all existing public controller methods.

#### [MODIFY] [orb_preview.py](file:///home/chandler/Dev/repos/Ren/src/wren/ui/orb_preview.py)
- **Boundary Change:** Extend `/api/voice/config` with read/write backend selection only after owner activation is allowed, plus redacted live status. No credential entry, raw transcript, or audio controls are added.

#### [MODIFY] [capture.py](file:///home/chandler/Dev/repos/Ren/src/wren/audio/capture.py)
- **Boundary Change:** Only if needed to fan out exact PCM frames to the bounded live worker without blocking capture; existing push-to-talk behavior and frame sizes remain unchanged.

### Tests and documentation

#### [NEW] [test_gemini_live_contract.py](file:///home/chandler/Dev/repos/Ren/tests/wren/test_gemini_live_contract.py)
- **Responsibility:** Hermetic fake-WebSocket tests for setup ordering, input format, manual activity boundaries, interruption flush, close-code fallback, redaction, bounded queues, no-network behavior, and exactly-once fallback.

#### [MODIFY] [test_voice_pipeline.py](file:///home/chandler/Dev/repos/Ren/tests/wren/test_voice_pipeline.py)
- **Boundary Change:** Add regression coverage that legacy wake/VAD/barge-in/remote-yield behavior is unchanged when the live backend is disabled or fails.

#### [MODIFY] [pipecat-voice-pipeline.md](file:///home/chandler/Dev/repos/Ren/docs/architecture/voice/pipecat-voice-pipeline.md)
- **Boundary Change:** Add a downstream link to this contract only after approval; no semantic rewrite of the implemented pipeline contract.

## 6. System Invariants (Must ALWAYS Be True)

- **Pre-condition:** Gemini Live may start only when the backend is owner-enabled, a scoped credential is present in memory, the turn is locally armed, and `remote_session_active` is false.
- **Post-condition:** Every live turn ends in exactly one terminal state — `completed`, `interrupted`, `fallback`, or `failed` — with metrics written in redacted form and no upstream session left open unintentionally.
- **Invariant 1:** Raw audio and credential material never leave memory; only redacted counts, state names, close codes, latency numbers, and usage metadata may be logged.
- **Invariant 2:** At most one upstream Gemini Live session is active per `WrenController` at any instant.
- **Invariant 3:** On `InterruptFrame` or `serverContent.interrupted`, playback is flushed and no audio for the cancelled `turn_id` can play afterward.
- **Invariant 4:** Legacy push-to-talk, `/api/listen/*`, `/api/speak`, MCP voice surfaces, fast local stop/mute/cancel behavior, and remote-session yield remain functionally available with the live backend disabled.
- **Invariant 5:** Every fallback produces at most one user-visible and one audible response; a Gemini failure never skips the captured utterance silently.

## 7. Failure Modes & Degradation

- **Credential absent or not granted:** Backend reports `credential_missing`, remains disabled, and the legacy chain handles the turn; no network attempt.
- **Setup rejected or no `setupComplete`:** Classify redacted close/error, increment fallback counter, run captured-WAV legacy path once.
- **WebSocket drops before first audio byte:** Resume only when a valid resumption handle exists and the same turn is still current; otherwise fall back once. Maximum one resume attempt per turn.
- **WebSocket drops after partial audio:** Flush partial playback, mark the turn interrupted, and fall back only if the user did not receive a complete answer; never append a duplicate answer after a completed turn.
- **`GoAway` received:** Stop opening new turns on that socket, finish or cancel the current turn according to interrupt state, reconnect only for the next armed turn, and record time-left metadata without handles.
- **120-second inactivity close (`1008`) or server duration close (`1011`):** Treat as expected lifecycle, not a crash; close/reopen on the next armed turn and never use ping/pong or silence padding solely to defeat inactivity limits.
- **Gemini audio empty or malformed:** Fall back once through the existing chain; malformed base64/PCM is discarded, never played.
- **Streaming PCM player unavailable:** Use the existing `NeuralTTS` container playback fallback where possible; if no playback path exists, fail the live turn and use espeak through the legacy chain.
- **Echo/self-barge-in regression:** Disable Gemini Live automatically for the session after two consecutive false self-interrupts and keep the legacy echo-gated path until the owner re-enables it.
- **Provider non-determinism or cost regression:** The deterministic selector disables live mode by configuration flip; no model output can keep the backend enabled.

## 8. Verification & Status Metadata

- **Automated Verification Commands:**
  - `cd /home/chandler/Dev/repos/Ren && HOME=$(mktemp -d) .venv/bin/pytest tests/wren/test_gemini_live_contract.py tests/wren/test_voice_pipeline.py tests/wren/test_audio_stt.py tests/wren/test_tts_stt_cloud.py -q`
  - `cd /home/chandler/Dev/repos/Ren && .venv/bin/ruff check src tests`
  - `python3 /home/chandler/Dev/agents/shared/scripts/check_ml_cost_sections.py`
- **Static secret verification:** scan every added/changed line for key/token/private-key shapes and verify no endpoint string containing a credential is logged; report zero hits before commit.
- **Manual / Live Verification (only after credential grant, implementation, service-start authorization, and independent gate approval):**
  - Baseline first: measure the existing chain over at least 20 completed owner-spoken turns before enabling Gemini. Record speech-end to first-audio p50/p95, transcription completion, fallback count, false interruption count, and cost per completed turn.
  - Gemini canary: with `gemini-live` explicitly enabled, complete at least 20 owner-spoken turns. Proposed acceptance targets, not measurements: speech-end to first Gemini audio p50 <= 1.5 s and p95 <= 2.5 s; first-audio start must not clip the first syllable; zero self-interruptions in 20 playback-only controls; user barge-in flushes audio within 250 ms of the interrupt event in at least 19 of 20 attempts.
  - Fallback proof: force setup failure, mid-turn socket close before first audio, and close after partial audio in a controlled live or fake-server harness. Exactly one legacy fallback reply occurs for incomplete turns; zero duplicate replies after completed turns; fallback starts within 1.0 s of terminal close classification in the hermetic timing test.
  - Echo/VAD proof: compare `manual_local` and `server_auto` over the same fixed spoken prompt set. Manual local mode must preserve the existing echo gate; server-auto mode may be enabled only if it does not increase false interruptions or clipped onsets on the frozen comparison set.
  - Lifecycle proof: verify no idle session is opened before speech, input is sent promptly after `setupComplete`, long-pause close/reopen works across the 120-second inactivity boundary without ping/pong keepalive abuse, and close codes are redacted/classified correctly.
- **Status:** `DRAFT` — awaiting owner review. Implementation has not started.
- **Downstream Consumers:** `WrenController`, Orb voice configuration, desktop hotkeys, MCP voice tools, Android companion transport (future only).
- **Official API sources checked 2026-12-22:** Gemini Live API overview, `BidiGenerateContent` WebSocket guide, WebSockets API reference, capabilities guide, and session-management guide on `aistudio.google.com` / `ai.google.dev`.

## 9. Deterministic ML & Cost

- Baseline: unmeasured — measure the existing Qwen/Deepgram/faster-whisper chain before change: completed-turn cost per 1,000 turns, speech-end to first-audio p50/p95, transcription accuracy on the frozen owner-labelled prompt set, fallback count, false interruption count, and reviewer minutes per 1,000 turns.
- ML seam: None for routing, activation, fallback, safety, or command authority — deterministic gates are sufficient and required. Gemini 4 Live itself is the owner-requested non-repeatable cloud conversation model, not deterministic ML; it sits behind deterministic normalization, backend selection, budget caps, redacted cache keys where lawful, interrupt rules, and the legacy fallback.
- Determinism: backend selection uses fixed rule version `gemini-live-selector-v1` with ordered inputs `(owner_enabled, credential_present, remote_session_active, armed_turn, muted, consecutive_false_interrupts, websocket_state)` and explicit tie-break `legacy_wins`; no live clock, random value, or model output participates in the gate. The provider is non-repeatable, so repeatability tests apply to the selector/fallback decisions byte-for-byte, never to Gemini's prose or audio.
- Data & eval: human owner/reviewer labels only for turn success, clipped onset, false interruption, fallback correctness, and transcription quality; frozen time-split prompt-set hash recorded before live evaluation; shadow/comparison mode leaves the legacy user-facing output unchanged for 100% of shadowed turns; report success/false-interrupt/fallback rates with 95% Wilson intervals and `n` (target minimum 20 canary turns for smoke evidence, then at least 150 human-confirmed turns before default activation).
- Cost target & measurement: no savings claim is allowed until before/after measurement on the same unit. Measure legacy and Gemini cost per 1,000 completed turns, input/output token or session usage metadata, p50/p95 first-audio latency, fallback rate, and reviewer minutes. Abort or roll back if net cost is not lower or equal, latency does not improve against baseline, or quality/safety regresses.
- Fallback: deterministic legacy captured-WAV chain on any error, abstain, missing credential, close, timeout, malformed event, or quality regression; hard safety, owner, provenance, mute, remote-session, and approval gates remain first and unchanged.
- Status: off — no implementation, credential use, shadow traffic, or live traffic authorized by this draft.

## 10. Open Owner Decisions Before `APPROVED`

1. **Fast-command authority in native live mode:** recommended option is to keep Gemini Live opt-in and prohibit default activation until a local zero-provider command pre-gate exists; the alternative is an explicit owner-approved relaxation for `talk` mode only, with stop/mute/cancel still available through local push-to-talk/UI controls.
2. **VAD mode:** recommended option is `manual_local` first because it reuses Ren's tested Silero/pre-roll/echo-gate boundary and sends explicit `activityStart`/`activityEnd`; `server_auto` remains a measured comparison mode, not the initial default.
3. **Credential injection mechanics:** recommended option is broker-scoped runtime injection of `GEMINI_API_KEY` into the service environment after the owner releases the Snow lane and approves the grant; Ren code still never reads vault files or shared `.env` files directly.
