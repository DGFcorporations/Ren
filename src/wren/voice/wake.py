"""Pluggable 'Hey Ren' wake-word processor backed by openWakeWord ONNX."""
from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path

from wren.voice.frames import AudioFrame, Frame, WakeFrame


def default_wake_model_path() -> Path:
    env = os.environ.get("WREN_WAKE_WORD_MODEL", "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / ".config" / "wren" / "models" / "hey_ren.onnx"


class _OpenWakeWordBackend:
    """Loads a custom openWakeWord ONNX model (e.g. hey_ren.onnx) without crashing if absent."""

    def __init__(self, model_path: Path) -> None:
        self.model_path = model_path
        self.status: str = "unavailable"
        self._model = None
        self._load()

    def _load(self) -> None:
        if not self.model_path.is_file():
            self.status = "model_missing"
            return
        try:
            from openwakeword.model import Model  # type: ignore[import-untyped]

            self._model = Model(
                wakeword_models=[str(self.model_path)],
                inference_framework="onnx",
            )
            self.status = "ready"
        except ImportError:
            self.status = "package_missing"
        except Exception:
            self.status = "load_error"

    def __call__(self, pcm: bytes) -> float:
        if self._model is None:
            return 0.0
        try:
            import numpy as np

            samples = np.frombuffer(pcm, dtype=np.int16)
            preds = self._model.predict(samples)
            if isinstance(preds, dict) and preds:
                return float(max(preds.values()))
        except Exception:
            return 0.0
        return 0.0


class WakeWordProcessor:
    """
    Detects 'Hey Ren' in continuous 16 kHz PCM frames with cooldown suppression.
    Degrades cleanly to 'model_missing' / 'package_missing' so push-to-talk and
    Silero VAD auto-endpointing keep working even before a custom ONNX file is present.
    """

    def __init__(
        self,
        phrase: str = "hey ren",
        *,
        backend: Callable[[bytes], float] | None = None,
        model_path: str | Path | None = None,
        threshold: float = 0.5,
        cooldown_s: float = 1.5,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.phrase = phrase.strip().lower() or "hey ren"
        self.threshold = threshold
        self.cooldown_s = max(0.0, cooldown_s)
        self._clock = clock or time.monotonic
        self._last_trigger: float = -1e9

        if backend is not None:
            self._backend = backend
            self.status = "ready"
            self.model_path = Path(model_path) if model_path is not None else default_wake_model_path()
        else:
            path = Path(model_path).expanduser() if model_path is not None else default_wake_model_path()
            self.model_path = path
            oww = _OpenWakeWordBackend(path)
            self._backend = oww
            self.status = oww.status

    @property
    def available(self) -> bool:
        return self.status == "ready"

    def trigger_manual(self, source: str = "ptt") -> WakeFrame:
        self._last_trigger = self._clock()
        return WakeFrame(phrase=self.phrase, score=1.0, source=source)

    def process(self, frame: Frame) -> list[Frame]:
        if not isinstance(frame, AudioFrame):
            return [frame]
        if not self.available:
            return []
        now = self._clock()
        if (now - self._last_trigger) < self.cooldown_s:
            return []
        score = float(self._backend(frame.pcm))
        if score >= self.threshold:
            self._last_trigger = now
            return [WakeFrame(phrase=self.phrase, score=score, source="openwakeword")]
        return []
