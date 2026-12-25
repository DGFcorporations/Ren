"""Hermetic TDD suite for Ren's Pipecat-style streaming voice pipeline (wren.voice)."""
from __future__ import annotations

import io
import struct
import wave

import pytest


def _pcm16_tone(num_samples: int, amplitude: int = 12000) -> bytes:
    """Generate deterministic 16-bit LE mono PCM audio strictly in RAM."""
    # Alternating square-like wave so RMS is predictable without numpy dependency
    samples = [amplitude if (i // 16) % 2 == 0 else -amplitude for i in range(num_samples)]
    return struct.pack(f"<{num_samples}h", *samples)


def _pcm16_silence(num_samples: int) -> bytes:
    return b"\x00\x00" * num_samples


# ---------------------------------------------------------------------------
# Slice 1: Frames, 512-sample capture framing, and SileroVADProcessor
# ---------------------------------------------------------------------------


def test_frame_types_are_immutable_and_typed():
    from wren.voice.frames import (
        AudioFrame,
        InterruptFrame,
        TextChunkFrame,
        TranscriptFrame,
        TTSAudioFrame,
        VADEventFrame,
        WakeFrame,
    )

    af = AudioFrame(pcm=_pcm16_silence(512), sample_rate=16000, rms=0.0)
    assert len(af.pcm) == 1024
    with pytest.raises(AttributeError):
        af.rms = 0.5  # type: ignore[misc]

    wf = WakeFrame(phrase="hey ren", score=0.92, source="openwakeword")
    assert wf.phrase == "hey ren"

    vf = VADEventFrame(kind="speech_start", wav_bytes=None, peak_rms=0.4)
    assert vf.kind == "speech_start"

    inf = InterruptFrame(turn_id=3, reason="voice_barge_in")
    assert inf.turn_id == 3

    tf = TranscriptFrame(text="hello ren", turn_id=4, intent="talk", source="voice")
    assert tf.turn_id == 4

    cf = TextChunkFrame(text="Hi Chandler.", turn_id=4, is_final=True)
    assert cf.is_final is True

    taf = TTSAudioFrame(audio=None, turn_id=4, sentence_index=0)  # type: ignore[arg-type]
    assert taf.sentence_index == 0


def test_capture_512_sample_framer_handles_unaligned_reads():
    from wren.audio.capture import PCMFrameAccumulator

    emitted: list[bytes] = []
    framer = PCMFrameAccumulator(frame_samples=512, on_frame=emitted.append)

    # Feed 3200 bytes (1600 samples = 3 * 512 + 64 remainder)
    framer.feed(_pcm16_tone(1600, amplitude=5000))
    assert len(emitted) == 3
    assert all(len(chunk) == 1024 for chunk in emitted)

    # Feed another 3200 bytes (64 + 1600 = 1664 = 3 * 512 + 128 remainder)
    framer.feed(_pcm16_tone(1600, amplitude=5000))
    assert len(emitted) == 6
    assert all(len(chunk) == 1024 for chunk in emitted)


def test_silero_vad_processor_segments_speech_with_preroll():
    from wren.voice.frames import AudioFrame, VADEventFrame
    from wren.voice.vad import SileroVADProcessor

    # Deterministic scorer: speech on frames 10..15, silence before and after
    scores = [0.05] * 10 + [0.85] * 6 + [0.05] * 12
    idx = 0

    def fake_scorer(_pcm: bytes) -> float:
        nonlocal idx
        val = scores[idx] if idx < len(scores) else 0.0
        idx += 1
        return val

    vad = SileroVADProcessor(
        scorer=fake_scorer,
        speech_threshold=0.5,
        silence_frames_to_end=5,
        preroll_frames=8,
        min_speech_frames=2,
    )

    events: list[VADEventFrame] = []
    for i in range(len(scores)):
        pcm = _pcm16_tone(512, amplitude=9000) if 10 <= i < 16 else _pcm16_silence(512)
        rms = 0.5 if 10 <= i < 16 else 0.01
        out = vad.process(AudioFrame(pcm=pcm, sample_rate=16000, rms=rms))
        events.extend(f for f in out if isinstance(f, VADEventFrame))

    assert len(events) == 2
    assert events[0].kind == "speech_start"
    assert events[1].kind == "speech_end"
    assert events[1].wav_bytes is not None

    # Verify valid in-memory WAV containing pre-roll (8) + speech (6) + trailing silence (5) = 19 frames
    with wave.open(io.BytesIO(events[1].wav_bytes), "rb") as wf:
        assert wf.getframerate() == 16000
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getnframes() == 19 * 512


def test_silero_vad_barge_in_requires_elevated_echo_gate():
    from wren.voice.frames import AudioFrame, InterruptFrame
    from wren.voice.vad import SileroVADProcessor

    speaking = True
    vad = SileroVADProcessor(
        scorer=lambda _pcm: 0.9,
        is_speaking=lambda: speaking,
        barge_in_rms_threshold=0.35,
        barge_in_frames=2,
        current_turn_id=lambda: 7,
    )

    # Low-RMS speaker echo while Ren is speaking MUST NOT trigger InterruptFrame
    low_frame = AudioFrame(pcm=_pcm16_tone(512, amplitude=500), sample_rate=16000, rms=0.15)
    assert vad.process(low_frame) == []
    assert vad.process(low_frame) == []

    # High-RMS user voice above echo gate for 2 consecutive frames MUST trigger InterruptFrame
    loud_frame = AudioFrame(pcm=_pcm16_tone(512, amplitude=15000), sample_rate=16000, rms=0.60)
    assert vad.process(loud_frame) == []
    out = vad.process(loud_frame)
    interrupts = [f for f in out if isinstance(f, InterruptFrame)]
    assert len(interrupts) == 1
    assert interrupts[0].turn_id == 7
    assert interrupts[0].reason == "voice_barge_in"


# ---------------------------------------------------------------------------
# Slice 2: WakeWordProcessor ('Hey Ren' + openWakeWord hook + graceful fallback)
# ---------------------------------------------------------------------------


def test_wake_word_processor_emits_wake_frame_with_cooldown():
    from wren.voice.frames import AudioFrame, WakeFrame
    from wren.voice.wake import WakeWordProcessor

    scores = [0.1, 0.88, 0.91, 0.2]
    idx = 0

    def fake_backend(_pcm: bytes) -> float:
        nonlocal idx
        val = scores[idx] if idx < len(scores) else 0.0
        idx += 1
        return val

    clock = [100.0]
    wake = WakeWordProcessor(
        phrase="hey ren",
        backend=fake_backend,
        threshold=0.5,
        cooldown_s=1.5,
        clock=lambda: clock[0],
    )
    assert wake.status == "ready"

    f = AudioFrame(pcm=_pcm16_silence(512), sample_rate=16000, rms=0.2)
    assert wake.process(f) == []  # 0.1 below threshold
    out1 = wake.process(f)  # 0.88 triggers
    assert len(out1) == 1 and isinstance(out1[0], WakeFrame)
    assert out1[0].phrase == "hey ren"

    # Second high score within cooldown window is suppressed
    clock[0] += 0.2
    assert wake.process(f) == []


def test_wake_word_processor_degrades_gracefully_when_model_missing(tmp_path):
    from wren.voice.frames import AudioFrame, WakeFrame
    from wren.voice.wake import WakeWordProcessor

    missing_model = tmp_path / "hey_ren.onnx"
    wake = WakeWordProcessor(phrase="hey ren", model_path=missing_model)
    assert wake.status == "model_missing"
    # Feeding audio never crashes
    assert wake.process(AudioFrame(pcm=_pcm16_silence(512))) == []
    # Manual PTT trigger still emits a WakeFrame
    manual = wake.trigger_manual(source="ptt")
    assert isinstance(manual, WakeFrame)
    assert manual.source == "ptt"


# ---------------------------------------------------------------------------
# Slice 3: SentenceChunker + TTSStreamProcessor + turn_id cancellation
# ---------------------------------------------------------------------------


def test_sentence_chunker_splits_streaming_deltas_into_sentences():
    from wren.voice.streaming_tts import SentenceChunker

    chunker = SentenceChunker()
    out: list[str] = []
    for delta in ["Hello Chan", "dler! How ", "are you? I am ", "ready"]:
        out.extend(chunker.push(delta))
    tail = chunker.flush()
    if tail:
        out.append(tail)

    assert out == ["Hello Chandler!", "How are you?", "I am ready"]


def test_tts_stream_processor_cancels_stale_turn_on_interrupt():
    from wren.tts.engine import TTSAudio
    from wren.voice.frames import InterruptFrame, TextChunkFrame
    from wren.voice.streaming_tts import TTSStreamProcessor

    played: list[str] = []
    stopped = [0]

    class FakeTTS:
        muted = False

        def synthesize(self, text: str, provider: str | None = None):
            return TTSAudio(audio_bytes=text.encode(), content_type="audio/wav", provider="fake")

        def play_audio_bytes(self, audio: TTSAudio, on_level=None):
            played.append(audio.audio_bytes.decode())

        def stop(self):
            stopped[0] += 1

    proc = TTSStreamProcessor(tts=FakeTTS())
    proc.process(TextChunkFrame(text="First sentence.", turn_id=1))
    assert played == ["First sentence."]

    # Interrupt turn 1 -> must call tts.stop() and reject any further turn 1 chunks
    proc.process(InterruptFrame(turn_id=1, reason="voice_barge_in"))
    assert stopped[0] == 1

    proc.process(TextChunkFrame(text="Stale second sentence.", turn_id=1))
    assert played == ["First sentence."]

    # Newer turn 2 plays normally
    proc.process(TextChunkFrame(text="Fresh turn two.", turn_id=2))
    assert played == ["First sentence.", "Fresh turn two."]


# ---------------------------------------------------------------------------
# Slice 4: FastCommandProcessor + VoicePipeline + remote_session yield
# ---------------------------------------------------------------------------


def test_fast_command_processor_handles_safe_commands_and_passes_destructive():
    from wren.voice.commands import FastCommandProcessor
    from wren.voice.frames import TranscriptFrame

    actions: list[tuple[str, int | None]] = []
    cmd = FastCommandProcessor(
        on_stop=lambda: actions.append(("stop", None)),
        on_cancel=lambda: actions.append(("cancel", None)),
        on_mute=lambda m: actions.append(("mute" if m else "unmute", None)),
        on_volume=lambda op, val: actions.append((op, val)),
    )

    # Safe commands execute with 0 downstream frames (no LLM call)
    assert cmd.process(TranscriptFrame(text="Hey Ren, volume down 15", turn_id=1)) == []
    assert cmd.process(TranscriptFrame(text="stop", turn_id=2)) == []
    assert cmd.process(TranscriptFrame(text="mute voice", turn_id=3)) == []
    assert cmd.process(TranscriptFrame(text="unmute", turn_id=4)) == []
    assert actions == [("down", 15), ("stop", None), ("mute", None), ("unmute", None)]

    # Consequential / normal utterances MUST pass through to LLM / confirmation gates
    passthrough = TranscriptFrame(text="paste this into Slack", turn_id=5)
    assert cmd.process(passthrough) == [passthrough]


def test_voice_pipeline_yields_during_remote_session_and_streams_turns():
    from wren.tts.engine import TTSAudio
    from wren.voice.frames import AudioFrame
    from wren.voice.pipeline import VoicePipeline
    from wren.voice.vad import SileroVADProcessor
    from wren.voice.wake import WakeWordProcessor

    remote_active = [True]
    played: list[str] = []
    llm_calls: list[str] = []

    class FakeSTT:
        def transcribe(self, _wav: bytes) -> str:
            return "What is the status?"

    class FakeTTS:
        muted = False

        def synthesize(self, text: str, provider: str | None = None):
            return TTSAudio(audio_bytes=text.encode(), content_type="audio/wav", provider="fake")

        def play_audio_bytes(self, audio: TTSAudio, on_level=None):
            played.append(audio.audio_bytes.decode())

        def stop(self):
            pass

    def fake_llm_stream(text: str):
        llm_calls.append(text)
        yield "All systems are green. "
        yield "Ready when you are."

    wake = WakeWordProcessor(phrase="hey ren", backend=lambda _p: 0.9, threshold=0.5)
    vad_scores = [0.9, 0.9, 0.9, 0.05, 0.05]
    vad_idx = [0]

    def fake_vad(_p: bytes) -> float:
        i = vad_idx[0]
        vad_idx[0] += 1
        return vad_scores[i] if i < len(vad_scores) else 0.05

    vad = SileroVADProcessor(
        scorer=fake_vad,
        silence_frames_to_end=2,
        preroll_frames=2,
        min_speech_frames=2,
    )

    pipe = VoicePipeline(
        wake=wake,
        vad=vad,
        stt=FakeSTT(),
        tts=FakeTTS(),
        llm_stream=fake_llm_stream,
        remote_session_active=lambda: remote_active[0],
        hands_free=True,
    )

    frame = AudioFrame(pcm=_pcm16_tone(512, amplitude=10000), sample_rate=16000, rms=0.5)

    # While remote MCP session is active, pipeline MUST yield completely
    pipe.feed_audio(frame)
    assert llm_calls == []
    assert played == []

    # Release remote session -> wake triggers + VAD captures utterance -> streams 2 sentences
    remote_active[0] = False
    for _ in range(6):
        pipe.feed_audio(frame)

    assert llm_calls == ["What is the status?"]
    assert played == ["All systems are green.", "Ready when you are."]


# ---------------------------------------------------------------------------
# Slice 5: WrenController & /api/voice/config integration
# ---------------------------------------------------------------------------


def test_controller_and_voice_config_api_expose_hands_free_defaults(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from wren.core.controller import WrenController
    from wren.ui.orb_preview import create_app

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("WREN_HANDS_FREE", raising=False)
    monkeypatch.setenv("WREN_AUTH_TOKEN", "test-voice-token")

    ctrl = WrenController(stt_provider="mock")
    assert ctrl.voice_pipeline.hands_free is True
    assert ctrl.voice_pipeline.wake.phrase == "hey ren"
    assert ctrl.voice_pipeline.barge_in_enabled is True

    app = create_app(ctrl)
    client = TestClient(app, headers={"Authorization": "Bearer test-voice-token"})

    res = client.get("/api/voice/config")
    assert res.status_code == 200
    data = res.json()
    assert data["hands_free"] is True
    assert data["wake_word"] == "hey ren"
    assert data["wake_word_enabled"] is True
    assert data["barge_in_enabled"] is True
    assert data["wake_word_status"] in {"ready", "model_missing", "package_missing", "load_error"}

    upd = client.post(
        "/api/voice/config",
        json={"hands_free": False, "barge_in_enabled": False},
    )
    assert upd.status_code == 200
    assert upd.json()["hands_free"] is False
    assert upd.json()["barge_in_enabled"] is False
    assert ctrl.voice_pipeline.hands_free is False
    assert ctrl.voice_pipeline.barge_in_enabled is False


def test_remote_session_blocks_full_utterance_and_barge_in():
    from wren.tts.engine import TTSAudio
    from wren.voice.frames import AudioFrame
    from wren.voice.pipeline import VoicePipeline
    from wren.voice.vad import SileroVADProcessor
    from wren.voice.wake import WakeWordProcessor

    llm_calls: list[str] = []
    played: list[str] = []
    interrupts: list[object] = []

    class FakeSTT:
        def transcribe(self, _wav: bytes) -> str:
            return "should never transcribe"

    class FakeTTS:
        muted = False

        def synthesize(self, text: str, provider: str | None = None):
            return TTSAudio(audio_bytes=text.encode(), content_type="audio/wav", provider="fake")

        def play_audio_bytes(self, audio: TTSAudio, on_level=None):
            played.append(audio.audio_bytes.decode())

        def stop(self):
            pass

    wake = WakeWordProcessor(phrase="hey ren", backend=lambda _p: 0.95, threshold=0.5)
    vad = SileroVADProcessor(
        scorer=lambda _p: 0.9,
        silence_frames_to_end=2,
        preroll_frames=2,
        min_speech_frames=2,
        is_speaking=lambda: True,
        barge_in_rms_threshold=0.35,
        barge_in_frames=2,
    )
    pipe = VoicePipeline(
        wake=wake,
        vad=vad,
        stt=FakeSTT(),
        tts=FakeTTS(),
        llm_stream=lambda t: (llm_calls.append(t) or iter(["nope"])),
        remote_session_active=lambda: True,
        on_interrupt=interrupts.append,
        hands_free=True,
    )

    loud = AudioFrame(pcm=_pcm16_tone(512, amplitude=15000), sample_rate=16000, rms=0.6)
    for _ in range(12):
        assert pipe.feed_audio(loud) == []

    assert llm_calls == []
    assert played == []
    assert interrupts == []


def test_controller_live_audio_capture_callback_feeds_voice_pipeline(monkeypatch, tmp_path):
    from wren.core.controller import WrenController

    monkeypatch.setenv("HOME", str(tmp_path))
    ctrl = WrenController(stt_provider="mock")

    dispatched: list[tuple[bytes, float]] = []
    monkeypatch.setattr(
        ctrl,
        "feed_voice_pcm",
        lambda pcm, rms=0.0: dispatched.append((pcm, rms)) or [],
    )

    # Simulate DesktopAudioCapture's 512-sample framer calling _on_audio_pcm_frame
    pcm = _pcm16_tone(512, amplitude=8000)
    ctrl._on_audio_pcm_frame(pcm, 0.42)
    assert dispatched == [(pcm, 0.42)]


def test_start_hands_free_capture_blocks_when_wake_model_unavailable(monkeypatch, tmp_path):
    from wren.core.controller import WrenController

    monkeypatch.setenv("HOME", str(tmp_path))
    ctrl = WrenController(stt_provider="mock")
    assert ctrl.voice_pipeline.hands_free is True
    assert ctrl.voice_pipeline.wake_word_enabled is True
    assert ctrl.voice_pipeline.wake.available is False

    audio_starts: list[bool] = []
    monkeypatch.setattr(ctrl.audio, "start", lambda: audio_starts.append(True))

    assert ctrl.start_hands_free_capture() is False
    assert audio_starts == []


def test_start_hands_free_capture_allows_when_wake_model_available(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from wren.core.controller import WrenController

    monkeypatch.setenv("HOME", str(tmp_path))
    ctrl = WrenController(stt_provider="mock")
    monkeypatch.setattr(ctrl.voice_pipeline, "wake", SimpleNamespace(available=True, phrase="hey ren"))

    audio_starts: list[bool] = []
    monkeypatch.setattr(ctrl.audio, "start", lambda: audio_starts.append(True))

    assert ctrl.start_hands_free_capture() is True
    assert audio_starts == [True]
