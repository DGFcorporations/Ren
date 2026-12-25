"""Silero VAD frame processor with 256 ms pre-roll ring buffer and echo-gated barge-in."""
from __future__ import annotations

import io
import wave
from collections import deque
from collections.abc import Callable

from wren.audio.capture import compute_pcm16_rms
from wren.voice.frames import AudioFrame, Frame, InterruptFrame, VADEventFrame


def _pcm_chunks_to_wav(chunks: list[bytes], sample_rate: int = 16000) -> bytes:
    """Wrap raw 16-bit LE mono PCM chunks into an in-memory WAV (zero disk files)."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"".join(chunks))
    return buf.getvalue()


class _SileroONNXScorer:
    """Thin wrapper around faster_whisper's bundled SileroVADModel (512-sample @ 16 kHz)."""

    def __init__(self) -> None:
        self._model = None
        self._unavailable = False

    def _ensure_model(self):
        if self._model is not None or self._unavailable:
            return self._model
        try:
            from faster_whisper.vad import get_vad_model

            self._model = get_vad_model()
        except Exception:
            self._unavailable = True
            self._model = None
        return self._model

    def __call__(self, pcm: bytes) -> float:
        model = self._ensure_model()
        if model is None:
            # Graceful degradation: RMS energy fallback when ONNX model cannot load
            return compute_pcm16_rms(pcm)
        try:
            import numpy as np

            arr = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
            if arr.size == 0 or arr.size % 512 != 0:
                return compute_pcm16_rms(pcm)
            probs = model(arr, num_samples=512)
            return float(np.max(probs))
        except Exception:
            return compute_pcm16_rms(pcm)


class SileroVADProcessor:
    """
    Processes 512-sample (32 ms) AudioFrames through Silero VAD:
      - Maintains a 256 ms (8-frame) pre-roll ring buffer so first syllables aren't clipped.
      - Emits VADEventFrame('speech_start') and VADEventFrame('speech_end', wav_bytes=...).
      - While is_speaking() is True, requires elevated RMS (echo gate) for N consecutive
        frames before emitting InterruptFrame to prevent acoustic self-barge-in.
    """

    def __init__(
        self,
        scorer: Callable[[bytes], float] | None = None,
        *,
        sample_rate: int = 16000,
        speech_threshold: float = 0.5,
        silence_frames_to_end: int = 22,  # ~704 ms at 32 ms/frame
        preroll_frames: int = 8,  # 256 ms at 32 ms/frame
        min_speech_frames: int = 3,
        max_utterance_frames: int = 937,  # ~30 s safety cap
        is_speaking: Callable[[], bool] | None = None,
        barge_in_enabled: Callable[[], bool] | None = None,
        barge_in_rms_threshold: float = 0.35,
        barge_in_frames: int = 3,
        current_turn_id: Callable[[], int] | None = None,
    ) -> None:
        self._scorer: Callable[[bytes], float] = scorer or _SileroONNXScorer()
        self.sample_rate = sample_rate
        self.speech_threshold = speech_threshold
        self.silence_frames_to_end = max(1, silence_frames_to_end)
        self.preroll_frames = max(0, preroll_frames)
        self.min_speech_frames = max(1, min_speech_frames)
        self.max_utterance_frames = max(10, max_utterance_frames)
        self._is_speaking = is_speaking or (lambda: False)
        self._barge_in_enabled = barge_in_enabled or (lambda: True)
        self.barge_in_rms_threshold = barge_in_rms_threshold
        self.barge_in_frames = max(1, barge_in_frames)
        self._current_turn_id = current_turn_id or (lambda: 0)

        self._preroll: deque[bytes] = deque(maxlen=self.preroll_frames)
        self._in_speech = False
        self._speech_chunks: list[bytes] = []
        self._speech_frames_count = 0
        self._silence_run = 0
        self._peak_rms = 0.0
        self._barge_in_streak = 0

    def reset(self) -> None:
        self._preroll.clear()
        self._in_speech = False
        self._speech_chunks.clear()
        self._speech_frames_count = 0
        self._silence_run = 0
        self._peak_rms = 0.0
        self._barge_in_streak = 0

    def process(self, frame: Frame) -> list[Frame]:
        if not isinstance(frame, AudioFrame):
            return [frame]

        prob = self._scorer(frame.pcm)
        rms = frame.rms if frame.rms > 0.0 else compute_pcm16_rms(frame.pcm)

        # While Ren is speaking, gate barge-in with both VAD probability and elevated RMS
        if self._is_speaking():
            if not self._barge_in_enabled():
                self._barge_in_streak = 0
                return []
            if prob >= self.speech_threshold and rms >= self.barge_in_rms_threshold:
                self._barge_in_streak += 1
                if self._barge_in_streak >= self.barge_in_frames:
                    self._barge_in_streak = 0
                    self.reset()
                    return [
                        InterruptFrame(
                            turn_id=self._current_turn_id(),
                            reason="voice_barge_in",
                        )
                    ]
            else:
                self._barge_in_streak = 0
            return []

        self._barge_in_streak = 0
        is_speech = prob >= self.speech_threshold

        if not self._in_speech:
            if is_speech:
                self._in_speech = True
                self._speech_chunks = list(self._preroll)
                self._speech_chunks.append(frame.pcm)
                self._preroll.clear()
                self._speech_frames_count = 1
                self._silence_run = 0
                self._peak_rms = rms
                return [VADEventFrame(kind="speech_start", wav_bytes=None, peak_rms=rms)]
            if self.preroll_frames > 0:
                self._preroll.append(frame.pcm)
            return []

        # Currently inside an active speech segment
        self._speech_chunks.append(frame.pcm)
        if rms > self._peak_rms:
            self._peak_rms = rms

        if is_speech:
            self._speech_frames_count += 1
            self._silence_run = 0
        else:
            self._silence_run += 1

        reached_end = (
            self._silence_run >= self.silence_frames_to_end
            or len(self._speech_chunks) >= self.max_utterance_frames
        )
        if not reached_end:
            return []

        chunks = list(self._speech_chunks)
        speech_frames = self._speech_frames_count
        peak = self._peak_rms
        self.reset()

        if speech_frames < self.min_speech_frames:
            return []

        wav_bytes = _pcm_chunks_to_wav(chunks, sample_rate=self.sample_rate)
        return [VADEventFrame(kind="speech_end", wav_bytes=wav_bytes, peak_rms=peak)]
