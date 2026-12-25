"""Pipecat-style typed frame definitions and processor protocol for Ren's voice pipeline."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class Frame:
    """Base immutable frame flowing through the voice pipeline."""


@dataclass(frozen=True, slots=True)
class AudioFrame(Frame):
    """Exact 16-bit signed LE mono PCM block (default 512 samples = 1024 bytes = 32 ms @ 16 kHz)."""

    pcm: bytes
    sample_rate: int = 16000
    rms: float = 0.0
    ts: float = field(default_factory=time.monotonic)


@dataclass(frozen=True, slots=True)
class WakeFrame(Frame):
    """Emitted when the wake word ('hey ren') or push-to-talk activates listening."""

    phrase: str
    score: float
    source: str = "openwakeword"
    ts: float = field(default_factory=time.monotonic)


@dataclass(frozen=True, slots=True)
class VADEventFrame(Frame):
    """Speech boundary event emitted by SileroVADProcessor with in-memory WAV on speech_end."""

    kind: Literal["speech_start", "speech_end"]
    wav_bytes: bytes | None = None
    peak_rms: float = 0.0
    ts: float = field(default_factory=time.monotonic)


@dataclass(frozen=True, slots=True)
class InterruptFrame(Frame):
    """Priority control frame cancelling any in-flight LLM/TTS work for <= turn_id."""

    turn_id: int
    reason: str = "voice_barge_in"
    ts: float = field(default_factory=time.monotonic)


@dataclass(frozen=True, slots=True)
class TranscriptFrame(Frame):
    """Artifact-filtered, glossary-corrected user transcript."""

    text: str
    turn_id: int
    intent: str = "talk"
    source: str = "voice"


@dataclass(frozen=True, slots=True)
class TextChunkFrame(Frame):
    """Sentence-bounded text chunk ready for streaming TTS synthesis."""

    text: str
    turn_id: int
    is_final: bool = False


@dataclass(frozen=True, slots=True)
class TTSAudioFrame(Frame):
    """Synthesized in-memory TTS audio tied to a monotonic turn_id."""

    audio: Any
    turn_id: int
    sentence_index: int = 0


@runtime_checkable
class FrameProcessor(Protocol):
    """Single-stage Pipecat-style frame transformer."""

    def process(self, frame: Frame) -> list[Frame]: ...
