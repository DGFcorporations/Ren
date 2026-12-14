"""Pipecat-style streaming voice pipeline package for Ren."""
from wren.voice.commands import FastCommandProcessor
from wren.voice.frames import (
    AudioFrame,
    Frame,
    FrameProcessor,
    InterruptFrame,
    TextChunkFrame,
    TranscriptFrame,
    TTSAudioFrame,
    VADEventFrame,
    WakeFrame,
)
from wren.voice.pipeline import VoicePipeline
from wren.voice.streaming_tts import SentenceChunker, TTSStreamProcessor
from wren.voice.vad import SileroVADProcessor
from wren.voice.wake import WakeWordProcessor

__all__ = [
    "AudioFrame",
    "FastCommandProcessor",
    "Frame",
    "FrameProcessor",
    "InterruptFrame",
    "SentenceChunker",
    "SileroVADProcessor",
    "TTSAudioFrame",
    "TTSStreamProcessor",
    "TextChunkFrame",
    "TranscriptFrame",
    "VADEventFrame",
    "VoicePipeline",
    "WakeFrame",
    "WakeWordProcessor",
]
