"""Sentence-level streaming chunker and cancellable TTS frame processor."""
from __future__ import annotations

import re
import threading
from collections.abc import Callable
from typing import Any

from wren.voice.frames import Frame, InterruptFrame, TextChunkFrame, TTSAudioFrame

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")


class SentenceChunker:
    """Accumulates streaming LLM token deltas and flushes complete sentences."""

    def __init__(self, min_chars: int = 8) -> None:
        self.min_chars = max(1, min_chars)
        self._buf = ""

    def push(self, delta: str) -> list[str]:
        if not delta:
            return []
        self._buf += delta
        parts = _SENTENCE_SPLIT_RE.split(self._buf)
        if len(parts) <= 1:
            return []
        ready: list[str] = []
        # Keep the last part as the incomplete tail
        for candidate in parts[:-1]:
            cleaned = candidate.strip()
            if cleaned:
                ready.append(cleaned)
        self._buf = parts[-1]
        return ready

    def flush(self) -> str:
        tail = self._buf.strip()
        self._buf = ""
        return tail

    def reset(self) -> None:
        self._buf = ""


class TTSStreamProcessor:
    """
    Synthesizes and plays TextChunkFrames sentence-by-sentence through Ren's
    existing NeuralTTSEngine with strict monotonic turn_id cancellation.
    """

    def __init__(
        self,
        tts: Any,
        *,
        on_level: Callable[[float], None] | None = None,
        on_speaking_changed: Callable[[bool], None] | None = None,
    ) -> None:
        self.tts = tts
        self._on_level = on_level
        self._on_speaking_changed = on_speaking_changed
        self._lock = threading.Lock()
        self._cancelled_up_to: int = 0
        self._sentence_idx: int = 0

    def is_cancelled(self, turn_id: int) -> bool:
        with self._lock:
            return turn_id <= self._cancelled_up_to

    def interrupt(self, turn_id: int) -> None:
        with self._lock:
            if turn_id > self._cancelled_up_to:
                self._cancelled_up_to = turn_id
        self.tts.stop()
        if self._on_speaking_changed is not None:
            self._on_speaking_changed(False)
        if self._on_level is not None:
            self._on_level(0.0)

    def process(self, frame: Frame) -> list[Frame]:
        if isinstance(frame, InterruptFrame):
            self.interrupt(frame.turn_id)
            return [frame]

        if not isinstance(frame, TextChunkFrame):
            return [frame]

        text = frame.text.strip()
        if not text or getattr(self.tts, "muted", False) or self.is_cancelled(frame.turn_id):
            return []

        audio = self.tts.synthesize(text)
        if audio is None or self.is_cancelled(frame.turn_id):
            return []

        if self._on_speaking_changed is not None:
            self._on_speaking_changed(True)
        try:
            self.tts.play_audio_bytes(audio, on_level=self._on_level)
        finally:
            if self._on_speaking_changed is not None:
                self._on_speaking_changed(False)
            if self._on_level is not None:
                self._on_level(0.0)

        idx = self._sentence_idx
        self._sentence_idx += 1
        return [TTSAudioFrame(audio=audio, turn_id=frame.turn_id, sentence_index=idx)]
