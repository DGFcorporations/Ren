"""Pipecat-style VoicePipeline coordinator connecting wake, VAD, STT, fast commands, LLM stream, and TTS."""
from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from typing import Any

from wren.voice.commands import FastCommandProcessor
from wren.voice.frames import (
    AudioFrame,
    InterruptFrame,
    TextChunkFrame,
    TranscriptFrame,
    VADEventFrame,
    WakeFrame,
)
from wren.voice.streaming_tts import SentenceChunker, TTSStreamProcessor
from wren.voice.vad import SileroVADProcessor
from wren.voice.wake import WakeWordProcessor


class VoicePipeline:
    """
    Coordinates Ren's real-time frame pipeline:
      AudioFrame -> WakeWordProcessor -> SileroVADProcessor -> STT + artifact filter
                 -> FastCommandProcessor -> LLM stream -> SentenceChunker -> TTSStreamProcessor
    Enforces:
      - Remote MCP session yield (remote_session_active -> drop local audio/triggers)
      - Monotonic turn_id cancellation on InterruptFrame (voice barge-in or manual stop)
      - Zero disk writes (all audio stays in RAM)
    """

    def __init__(
        self,
        *,
        wake: WakeWordProcessor,
        vad: SileroVADProcessor,
        stt: Any,
        tts: Any,
        llm_stream: Callable[[str], Iterator[str]],
        commands: FastCommandProcessor | None = None,
        tts_stream: TTSStreamProcessor | None = None,
        artifact_filter: Callable[[str, bytes], bool] | None = None,
        transcript_normalizer: Callable[[str], str] | None = None,
        remote_session_active: Callable[[], bool] | None = None,
        on_transcript: Callable[[str], None] | None = None,
        on_reply_complete: Callable[[str], None] | None = None,
        on_wake: Callable[[WakeFrame], None] | None = None,
        on_interrupt: Callable[[InterruptFrame], None] | None = None,
        hands_free: bool = True,
        wake_word_enabled: bool = True,
        barge_in_enabled: bool = True,
    ) -> None:
        self.wake = wake
        self.vad = vad
        self.stt = stt
        self.tts = tts
        self._llm_stream = llm_stream
        self.commands = commands or FastCommandProcessor(on_stop=self.interrupt)
        self.tts_stream = tts_stream or TTSStreamProcessor(tts=tts)
        self._artifact_filter = artifact_filter or (lambda _t, _w: False)
        self._transcript_normalizer = transcript_normalizer or (lambda t: t)
        self._remote_session_active = remote_session_active or (lambda: False)
        self._on_transcript = on_transcript
        self._on_reply_complete = on_reply_complete
        self._on_wake = on_wake
        self._on_interrupt = on_interrupt

        self.hands_free = hands_free
        self.wake_word_enabled = wake_word_enabled
        self.barge_in_enabled = barge_in_enabled

        self._lock = threading.Lock()
        self._turn_id: int = 0
        self._armed_for_speech: bool = False

    @property
    def current_turn_id(self) -> int:
        with self._lock:
            return self._turn_id

    @property
    def armed_for_speech(self) -> bool:
        return self._armed_for_speech

    def _next_turn_id(self) -> int:
        with self._lock:
            self._turn_id += 1
            return self._turn_id

    def interrupt(self, reason: str = "manual_interrupt") -> InterruptFrame:
        turn_id = self.current_turn_id
        frame = InterruptFrame(turn_id=turn_id, reason=reason)
        self.tts_stream.process(frame)
        if self._on_interrupt is not None:
            self._on_interrupt(frame)
        return frame

    def trigger_wake(self, source: str = "ptt") -> WakeFrame | None:
        if self._remote_session_active():
            return None
        wf = self.wake.trigger_manual(source=source)
        self.interrupt(reason=f"wake_{source}")
        self._armed_for_speech = True
        if self._on_wake is not None:
            self._on_wake(wf)
        return wf

    def feed_audio(self, frame: AudioFrame) -> list[object]:
        """Feed one 512-sample (32 ms) AudioFrame through wake -> VAD -> turn execution."""
        if self._remote_session_active() or not self.hands_free:
            return []

        emitted: list[object] = []

        # 1. Wake-word gate when not yet armed for an utterance
        if not self._armed_for_speech:
            if self.wake_word_enabled and self.wake.available:
                wake_out = self.wake.process(frame)
                if not wake_out:
                    # Still allow VAD barge-in detection if currently speaking
                    vad_out = self.vad.process(frame)
                    for vf in vad_out:
                        if isinstance(vf, InterruptFrame):
                            self.tts_stream.process(vf)
                            if self._on_interrupt is not None:
                                self._on_interrupt(vf)
                            self._armed_for_speech = True
                            emitted.append(vf)
                    return emitted
                wf = wake_out[0]
                if isinstance(wf, WakeFrame):
                    self._armed_for_speech = True
                    emitted.append(wf)
                    if self._on_wake is not None:
                        self._on_wake(wf)
            else:
                # Wake-word disabled or model not present -> direct VAD auto-endpointing
                self._armed_for_speech = True

        # 2. Silero VAD segmentation + barge-in detection
        vad_frames = self.vad.process(frame)
        for vf in vad_frames:
            emitted.append(vf)
            if isinstance(vf, InterruptFrame):
                self.tts_stream.process(vf)
                if self._on_interrupt is not None:
                    self._on_interrupt(vf)
                self._armed_for_speech = True
                continue

            if isinstance(vf, VADEventFrame) and vf.kind == "speech_end" and vf.wav_bytes:
                self._armed_for_speech = False
                self._handle_utterance(vf.wav_bytes)

        return emitted

    def _handle_utterance(self, wav_bytes: bytes) -> None:
        raw = (self.stt.transcribe(wav_bytes) or "").strip()
        if not raw:
            return
        text = self._transcript_normalizer(raw).strip()
        if not text or self._artifact_filter(text, wav_bytes):
            return

        turn_id = self._next_turn_id()
        if self._on_transcript is not None:
            self._on_transcript(text)

        tf = TranscriptFrame(text=text, turn_id=turn_id, intent="talk", source="voice")
        remaining = self.commands.process(tf)
        if not remaining:
            # Handled instantly by FastCommandProcessor with 0 LLM tokens
            return

        # Stream LLM deltas -> SentenceChunker -> TTSStreamProcessor
        chunker = SentenceChunker()
        full_parts: list[str] = []
        for delta in self._llm_stream(text):
            if self.tts_stream.is_cancelled(turn_id):
                return
            if not delta:
                continue
            full_parts.append(delta)
            for sentence in chunker.push(delta):
                if self.tts_stream.is_cancelled(turn_id):
                    return
                self.tts_stream.process(
                    TextChunkFrame(text=sentence, turn_id=turn_id, is_final=False)
                )

        tail = chunker.flush()
        if tail and not self.tts_stream.is_cancelled(turn_id):
            self.tts_stream.process(TextChunkFrame(text=tail, turn_id=turn_id, is_final=True))

        full_reply = "".join(full_parts).strip()
        if full_reply and self._on_reply_complete is not None:
            self._on_reply_complete(full_reply)

    def speak_stream(self, chunks: Iterator[str]) -> int:
        """Stream arbitrary text chunks through SentenceChunker -> TTSStreamProcessor."""
        turn_id = self._next_turn_id()
        chunker = SentenceChunker()
        for delta in chunks:
            if self.tts_stream.is_cancelled(turn_id):
                return turn_id
            for sentence in chunker.push(delta):
                if self.tts_stream.is_cancelled(turn_id):
                    return turn_id
                self.tts_stream.process(
                    TextChunkFrame(text=sentence, turn_id=turn_id, is_final=False)
                )
        tail = chunker.flush()
        if tail and not self.tts_stream.is_cancelled(turn_id):
            self.tts_stream.process(TextChunkFrame(text=tail, turn_id=turn_id, is_final=True))
        return turn_id

    def config_dict(self) -> dict[str, Any]:
        return {
            "hands_free": self.hands_free,
            "wake_word": self.wake.phrase,
            "wake_word_enabled": self.wake_word_enabled,
            "wake_word_status": self.wake.status,
            "barge_in_enabled": self.barge_in_enabled,
        }
