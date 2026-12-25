# Subsystem Contract: Ren Pipecat-Style Streaming Voice Pipeline (`wren.voice`)

> [!IMPORTANT]
> **User Review Required (Status: `DRAFT` -> `APPROVED`):**
> This contract specifies rebuilding Ren's synchronous push-to-talk voice loop onto a Pipecat-style frame-based streaming pipeline with **"Hey Ren"** wake-word activation, **Silero VAD** auto-endpointing, **sentence-by-sentence streaming TTS**, **voice barge-in**, and **instant zero-LLM voice commands**.
> Click **Proceed** (or reply with your decisions on the 2 open items below) to authorize Phase 3 TDD slice execution.

## 0. Phase 1 Exploration Findings (7-Vector Diagnostic)
- **Architecture & Role:** Ren's current voice loop (`WrenController.start_listening` / `stop_listening`) is a batch push-to-talk chain; `.venv` already has `onnxruntime 1.32.0`, `numpy 2.5.5`, and `faster_whisper.vad.SileroVADModel`, so a lightweight Pipecat-pattern frame pipeline (`src/wren/voice/`) delivers full streaming, VAD, wake-word, and barge-in without dragging in the heavyweight `pipecat-ai` dependency tree.
- **Edge Cases:** (1) `SileroVADModel` requires 512-sample (32 ms at 16 kHz) 1D float32 frames, whereas `DesktopAudioCapture` reads 1600-sample (100 ms) chunks — an exact 512-sample framer + 256 ms pre-roll ring buffer is required; (2) no PulseAudio `module-echo-cancel` is currently loaded on the workstation, so voice barge-in during playback needs an energy/echo-gate margin (and optional AEC hook) to prevent Ren from interrupting itself; (3) Whisper's 21 noise-hallucination artifacts must still be filtered before routing.
- **Invariants:** All audio stays strictly in RAM (zero local `.wav`/`.mp3` files per FILE LAW §9); local voice/wake-word yields whenever `controller.remote_session_active` is True; every barge-in bumps a monotonic `turn_id` so stale LLM/TTS frames can never play; fast-path commands are strictly non-destructive (audio/playback controls only — never paste, file writes, or browser clicks without confirmation).
- **Future Scalability:** Typed frames (`AudioFrame`, `WakeFrame`, `VADEventFrame`, `TranscriptFrame`, `TextChunkFrame`, `TTSAudioFrame`, `InterruptFrame`) and pluggable processor protocols allow the Android orb or a future WebSocket audio stream to feed the same pipeline without controller rewrites.
- **Failure Modes:** Missing `openWakeWord` package or custom `"Hey Ren"` ONNX model degrades cleanly to push-to-talk + Silero VAD auto-endpointing (reported via `/api/voice/config`, never crashes); cloud STT/LLM/TTS outages fall back through Ren's existing chains (`FasterWhisperSTT`, local deterministic reply, `Deepgram -> VoiceStudio -> espeak-ng`); mid-stream barge-in terminates `ffplay` and aborts the active LLM stream cleanly.
- **Neighbor Interactions (2nd Invocation Paths):** Four callers touch voice today: (1) `src/wren/cli.py` desktop hotkeys (`Ctrl+Shift`, `Alt+Space`), (2) `src/wren/ui/orb_preview.py` REST (`/api/listen/*`, `/api/voice/config`, `/api/speak`, `/api/converse`) + WebSocket `/ws`, (3) `src/wren/mcp/server.py` + `http.py` (`ren_speak`, `ren_dictate`, `ren_converse`, `remote_session_active`), and (4) `src/wren/core/controller.py` itself. Existing uncommitted edits in `elevate.py`, `stt/engine.py`, and `tts/engine.py` must be preserved intact.
- **Six-Month Sanity:** Implementing the Pipecat frame-pipeline pattern natively in ~400–600 lines of typed Python keeps zero transitive dependency conflicts on Python 3.12, preserves 100% hermetic unit tests with no mic/network required, and allows swapping wake-word or VAD models later via 1-method protocols.

## 1. Domain & Responsibilities
- **Primary Responsibility:** Orchestrate Ren's end-to-end real-time audio loop as a composable Pipecat-style frame pipeline from continuous 16 kHz PCM capture through wake-word detection (`"Hey Ren"`), Silero VAD speech segmentation, STT transcription, instant command interception, streaming LLM sentence generation, sentence-level TTS synthesis/playback, and voice barge-in interruption.
- **Scope Boundary (IN):**
  - Typed frame definitions and synchronous/threaded processor pipeline runner (`src/wren/voice/frames.py`, `pipeline.py`).
  - Continuous 512-sample (32 ms) PCM framing and 256 ms pre-roll ring buffer wrapping `parec`/`arecord` (`src/wren/audio/capture.py` streaming mode).
  - Silero VAD processor using the already-installed `faster_whisper.vad.SileroVADModel` ONNX runtime (`src/wren/voice/vad.py`).
  - Pluggable `"Hey Ren"` wake-word processor (`openWakeWord` ONNX backend + clean fallback/mock protocol) (`src/wren/voice/wake.py`).
  - Instant zero-LLM command router for safe audio/playback controls (`stop`, `shut up`, `mute`, `unmute`, `volume up/down/set N`, `cancel`) (`src/wren/voice/commands.py`).
  - Streaming LLM completion + sentence chunker (`PromptElevator.converse_stream` + `src/wren/voice/streaming_tts.py`) feeding Ren's existing 4-tier `NeuralTTSEngine` with `turn_id` cancellation.
  - Controller & `/api/voice/config` integration preserving all 4 existing invocation paths (hotkeys, orb UI, WebSocket, MCP).
- **Out of Scope (OUT):**
  - Android APK changes (phone remains text-over-WebSocket in this contract; future contract can stream phone PCM into the same `AudioFrame` input).
  - Training a custom `"Hey Ren"` `.onnx` wake-word model from scratch (we wire the `openWakeWord` custom-model path + default fallback model, and document how to drop a custom `hey_ren.onnx` into `~/.config/wren/models/`).
  - Destructive desktop automation (shell execution, file writes, auto-paste, arbitrary app clicking) from voice commands.
  - Modifying existing uncommitted work in `stt/engine.py` or `tts/engine.py` except strictly additive hooks if needed.

## 2. Knowledge Boundaries (Encapsulation)
- **Permitted Knowledge:**
  - `wren.voice` reads PCM frames from `DesktopAudioCapture`, calls `BaseSTT.transcribe`, `PromptElevator.converse_stream` (or `converse`), `NeuralTTSEngine.synthesize` / `play_audio_bytes` / `stop`, and queries `controller.remote_session_active` + `controller.tts.muted` via injected callbacks/interfaces.
- **Forbidden Knowledge:**
  - `wren.voice` must NEVER access `~/.config/wren/memory.db`, clipboard, browser sessions, or FastAPI HTTP objects directly — those remain owned by `WrenController`.
  - `wren.voice` must NEVER write audio bytes to disk or `/tmp`.

## 3. Strict Prohibitions ("NEVER" Rules)
> [!CAUTION]
> - `wren.voice` must NEVER write raw PCM, WAV, or TTS audio files to disk (in-memory bytes only, per FILE LAW §9).
> - `wren.voice` must NEVER trigger a wake-word, VAD turn, or barge-in while `controller.remote_session_active` is True.
> - `FastCommandProcessor` must NEVER execute paste, file writes, shell commands, or browser actions — only safe playback/volume/mute/cancel controls.
> - `TTSStreamProcessor` must NEVER play audio from a cancelled `turn_id` after an `InterruptFrame` has fired.
> - Implementation must NEVER revert or overwrite existing uncommitted changes in `src/wren/llm/elevate.py`, `src/wren/stt/engine.py`, `src/wren/tts/engine.py`, or their tests.
> - Implementation must NEVER break push-to-talk (`Ctrl+Shift`, `Alt+Space`, `/api/listen/start`, `/api/listen/stop`).

## 4. Boundary Schemas & Data Contracts

```mermaid
flowchart LR
    MIC["Mic 16kHz PCM\n(512-sample / 32ms frames)"] --> WAKE["WakeWordProcessor\n('Hey Ren' / PTT bypass)"]
    WAKE --> VAD["SileroVADProcessor\n(ONNX + 256ms pre-roll)"]
    VAD -- "Voice detected\nwhile speaking" --> INT["InterruptFrame\n(bump turn_id + tts.stop)"]
    VAD -- "SpeechEnd +\nWAV bytes" --> STT["STTProcessor\n(CloudHybrid -> FasterWhisper\n+ artifact filter)"]
    STT --> CMD["FastCommandProcessor\n(stop/mute/volume/cancel)"]
    CMD -- "Matched" --> ACT["Execute safe local action\n(0 LLM tokens)"]
    CMD -- "Unmatched" --> LLM["LLMStreamProcessor\n(SSE chunks -> sentences)"]
    LLM --> TTS["TTSStreamProcessor\n(Qwen -> Deepgram ->\nVoiceStudio -> espeak)"]
    INT -. "Cancels stale turn_id" .-> LLM
    INT -. "Cancels stale turn_id" .-> TTS
```

### Core Frame Types (`src/wren/voice/frames.py`)
- `AudioFrame(pcm: bytes, sample_rate: int = 16000, rms: float = 0.0, ts: float = ...)` — exact 1024-byte (512-sample) 16-bit LE mono PCM block.
- `WakeFrame(phrase: str, score: float, source: str)` — emitted on `"Hey Ren"` detection or manual push-to-talk trigger.
- `VADEventFrame(kind: Literal["speech_start", "speech_end"], wav_bytes: bytes | None, peak_rms: float)` — emitted by Silero VAD.
- `InterruptFrame(turn_id: int, reason: str)` — priority control frame cancelling any in-flight LLM/TTS work for `<= turn_id`.
- `TranscriptFrame(text: str, turn_id: int, intent: str, source: str)` — artifact-filtered, glossary-corrected transcript.
- `TextChunkFrame(text: str, turn_id: int, is_final: bool)` — sentence-bounded text chunk ready for TTS.
- `TTSAudioFrame(audio: TTSAudio, turn_id: int, sentence_index: int)` — synthesized RAM audio tied to `turn_id`.

## 5. File Blast Radius (`[MODIFY]` / `[NEW]` / `[DELETE]`)
Any file NOT listed below is strictly OUT OF SCOPE during Phase 3 execution.

### Voice Pipeline Package (Dependencies First)
#### [NEW] [__init__.py](../../../src/wren/voice/__init__.py)
- **Responsibility:** Export public frame types, `VoicePipeline`, and processor interfaces.
#### [NEW] [frames.py](../../../src/wren/voice/frames.py)
- **Responsibility:** Immutable dataclasses for all Pipecat-style pipeline frames (`AudioFrame`, `WakeFrame`, `VADEventFrame`, `InterruptFrame`, `TranscriptFrame`, `TextChunkFrame`, `TTSAudioFrame`) and `FrameProcessor` base protocol.
#### [NEW] [vad.py](../../../src/wren/voice/vad.py)
- **Responsibility:** `SileroVADProcessor` wrapping `faster_whisper.vad.SileroVADModel` (512-sample framing, 256 ms pre-roll ring buffer, configurable speech/silence thresholds, and echo-gated barge-in threshold while speaking).
#### [NEW] [wake.py](../../../src/wren/voice/wake.py)
- **Responsibility:** `WakeWordProcessor` with pluggable `WakeWordBackend` (`openWakeWord` ONNX loader for `"Hey Ren"` + graceful unavailable fallback when model/package is absent).
#### [NEW] [commands.py](../../../src/wren/voice/commands.py)
- **Responsibility:** `FastCommandProcessor` matching safe instant phrases (`stop`, `mute`, `unmute`, `volume up/down/set`, `cancel`) with zero LLM calls and `pactl` volume control.
#### [NEW] [streaming_tts.py](../../../src/wren/voice/streaming_tts.py)
- **Responsibility:** `SentenceChunker` + `TTSStreamProcessor` synthesizing sentence-by-sentence through `NeuralTTSEngine` with strict `turn_id` cancellation on `InterruptFrame`.
#### [NEW] [pipeline.py](../../../src/wren/voice/pipeline.py)
- **Responsibility:** `VoicePipeline` coordinator connecting `AudioFrame` source -> `WakeWordProcessor` -> `SileroVADProcessor` -> `STT` -> `FastCommandProcessor` -> `LLMStream` -> `TTSStreamProcessor` with monotonic `turn_id` and barge-in handling.

### Existing Ren Integration (Additive, Preserving Existing Edits)
#### [MODIFY] [capture.py](../../../src/wren/audio/capture.py)
- **Boundary Change:** Add optional `on_pcm_frame: Callable[[bytes, float], None]` callback and 512-sample (1024-byte) framing mode while keeping existing `start()`/`stop()` push-to-talk behavior 100% backward-compatible.
#### [MODIFY] [elevate.py](../../../src/wren/llm/elevate.py)
- **Boundary Change:** Add additive `converse_stream(...) -> Iterator[str]` SSE streaming method (falling back to single-chunk `converse()` when streaming is unsupported or offline); preserve all existing uncommitted edits untouched.
#### [MODIFY] [controller.py](../../../src/wren/core/controller.py)
- **Boundary Change:** Wire `VoicePipeline` into `WrenController` (`hands_free_enabled`, `wake_word`, `barge_in_enabled`, `speak_stream_async`, `interrupt_speech`), respecting `remote_session_active` and keeping all existing `start_listening`/`stop_listening`/`speak_async` APIs intact.
#### [MODIFY] [orb_preview.py](../../../src/wren/ui/orb_preview.py)
- **Boundary Change:** Extend `VoiceConfigRequest` and `/api/voice/config` (GET/POST) to expose/toggle `hands_free`, `wake_word_enabled`, `wake_word_status`, and `barge_in_enabled`.

### Hermetic Test Suite
#### [NEW] [test_voice_pipeline.py](../../../tests/wren/test_voice_pipeline.py)
- **Responsibility:** Hermetic unit and integration tests for all 5 slices (512-sample framing, Silero VAD auto-endpointing + pre-roll, `"Hey Ren"` wake-word + graceful degradation, sentence-streaming TTS + `turn_id` cancellation, voice barge-in + echo-gate, fast commands, and `remote_session_active` yield).

## 6. System Invariants (Must ALWAYS Be True)
- **Pre-condition:** Audio fed into `SileroVADProcessor` is 16 kHz, mono, 16-bit signed LE PCM.
- **Post-condition:** Every `InterruptFrame` guarantees `tts.stop()` has been called and no subsequent audio frame with `frame.turn_id <= interrupt.turn_id` is played.
- **Invariant 1:** Zero audio files created on disk at any point in the pipeline.
- **Invariant 2:** `remote_session_active == True` blocks all local wake-word, VAD, and barge-in triggers.
- **Invariant 3:** All existing push-to-talk hotkeys, `/api/listen/*`, and MCP tools continue to pass unchanged.

## 7. Failure Modes & Degradation
- **Missing `openWakeWord` / `hey_ren.onnx`:** Log once, report `wake_word_status="unavailable"` in `/api/voice/config`, keep push-to-talk + Silero VAD fully operational.
- **Silero VAD ONNX load error:** Fall back cleanly to RMS energy threshold VAD so auto-endpointing still works.
- **LLM streaming endpoint rejects `stream: true`:** Fall back automatically to non-streaming `converse()` and emit the reply as sentence chunks.
- **`pactl` unavailable for volume commands:** Return a spoken/status error without raising an unhandled exception.
- **`parec` exits unexpectedly:** Reader loop exits cleanly, sets capture state to `IDLE`, and resets `level = 0.0`.

## 8. Verification & Status Metadata
- **Automated Verification Commands:**
  - `.venv/bin/pytest tests/wren/test_voice_pipeline.py tests/wren/test_audio_stt.py tests/wren/test_tts_stt_cloud.py tests/wren/test_elevate.py -q`
  - `HOME=$(mktemp -d) .venv/bin/pytest tests/wren/ -q`
- **Manual / Live Verification:**
  - Start Ren locally (`./run_ren.sh`), toggle hands-free on `/api/voice/config`, verify `"Hey Ren"` trigger (or PTT + VAD auto-stop), verify sentence-1 TTS starts before full reply completes, verify speaking over Ren halts playback, and test `"volume down 10"` / `"stop"`.
- **Status:** `IMPLEMENTED` (Owner picks `1A, 2B` — 34/34 focused tests GREEN, ruff 0 errors; local uncommitted pending owner commit/review decision)
- **Downstream Consumers:** `WrenController`, `orb_preview` dashboard/orb UI, `cli.py` hotkeys, `ren-mcp` remote agents.

## Deterministic ML & Cost
- Baseline: unmeasured — turn latency p50/p95, interruption accuracy, dropped-turn rate, and cost per 1,000 turns.
- ML seam: shadow-only pinned local voice-activity/endpointing model may score turn boundaries after human-labelled audio windows; deterministic frame timing, sample-rate, interruption, and stop gates decide first; no model active.
- Determinism: fixed frame/sample-rate contract, ordered event log, pinned model hash/version, fixed seed, tie-break, canonical input/cache key; deterministic timeout fallback.
- Data & eval: Human-labelled turn boundaries only; frozen time split hash; shadow leaves turn decisions unchanged 100%; report latency, false cut-off rate, abstain rate, 95% Wilson interval + n; at least 150 windows per head.
- Cost target & measurement: No new LLM cost; measure p95 turn latency and cost per 1,000 turns; abort if latency or cut-off error regresses.
- Fallback: Use deterministic timer/energy endpointing and the immediate stop/interrupt rule; never hold audio for model inference.
- Status: off (shadow seam only; no model active).
