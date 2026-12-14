"""Instant zero-LLM voice command processor for safe local audio/playback controls."""
from __future__ import annotations

import re
import subprocess
from collections.abc import Callable

from wren.voice.frames import Frame, TranscriptFrame

_WAKE_PREFIX_RE = re.compile(r"^(?:hey\s+ren|ok\s+ren|okay\s+ren|ren)\b[\s,.:;-]*", re.IGNORECASE)
_VOL_UP_RE = re.compile(
    r"^(?:volume\s+up|turn\s+(?:the\s+)?volume\s+up|louder)(?:\s+(?:by\s+)?(\d+))?(?:\s*percent)?$"
)
_VOL_DOWN_RE = re.compile(
    r"^(?:volume\s+down|turn\s+(?:the\s+)?volume\s+down|quieter)"
    r"(?:\s+(?:by\s+)?(\d+))?(?:\s*percent)?$"
)
_VOL_SET_RE = re.compile(r"^(?:set\s+(?:the\s+)?volume(?:\s+to)?|volume)\s+(\d+)(?:\s*percent)?$")


def _default_pactl_volume(op: str, value: int | None) -> bool:
    """Adjust PulseAudio/PipeWire default sink volume safely via pactl."""
    step = max(1, min(100, int(value if value is not None else 10)))
    if op == "up":
        arg = f"+{step}%"
    elif op == "down":
        arg = f"-{step}%"
    elif op == "set":
        clamped = max(0, min(100, int(value if value is not None else 50)))
        arg = f"{clamped}%"
    else:
        return False
    try:
        res = subprocess.run(
            ["pactl", "set-sink-volume", "@DEFAULT_SINK@", arg],
            capture_output=True,
            timeout=3,
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


class FastCommandProcessor:
    """
    Intercepts safe, non-destructive voice commands with zero LLM latency or spend:
      - stop / shut up / be quiet / quiet
      - cancel / never mind
      - mute / mute voice / unmute / unmute voice
      - volume up [N] / volume down [N] / set volume [to] N
    NEVER executes paste, file writes, shell commands, or browser actions.
    """

    def __init__(
        self,
        *,
        on_stop: Callable[[], None] | None = None,
        on_cancel: Callable[[], None] | None = None,
        on_mute: Callable[[bool], None] | None = None,
        on_volume: Callable[[str, int | None], object] | None = None,
    ) -> None:
        self._on_stop = on_stop or (lambda: None)
        self._on_cancel = on_cancel or (lambda: None)
        self._on_mute = on_mute or (lambda _m: None)
        self._on_volume = on_volume or _default_pactl_volume

    @staticmethod
    def _normalize(text: str) -> str:
        cleaned = _WAKE_PREFIX_RE.sub("", (text or "").strip())
        cleaned = re.sub(r"[^\w\s]", "", cleaned).strip().lower()
        return re.sub(r"\s+", " ", cleaned)

    def match_and_execute(self, text: str) -> str | None:
        norm = self._normalize(text)
        if not norm:
            return None

        if norm in {"stop", "stop talking", "shut up", "be quiet", "quiet"}:
            self._on_stop()
            return "stop"
        if norm in {"cancel", "never mind", "nevermind"}:
            self._on_cancel()
            return "cancel"
        if norm in {"mute", "mute voice", "mute ren"}:
            self._on_mute(True)
            return "mute"
        if norm in {"unmute", "unmute voice", "unmute ren"}:
            self._on_mute(False)
            return "unmute"

        m = _VOL_UP_RE.match(norm)
        if m:
            val = int(m.group(1)) if m.group(1) else 10
            self._on_volume("up", val)
            return f"volume_up:{val}"

        m = _VOL_DOWN_RE.match(norm)
        if m:
            val = int(m.group(1)) if m.group(1) else 10
            self._on_volume("down", val)
            return f"volume_down:{val}"

        m = _VOL_SET_RE.match(norm)
        if m:
            val = max(0, min(100, int(m.group(1))))
            self._on_volume("set", val)
            return f"volume_set:{val}"

        return None

    def process(self, frame: Frame) -> list[Frame]:
        if not isinstance(frame, TranscriptFrame):
            return [frame]
        matched = self.match_and_execute(frame.text)
        if matched is not None:
            return []
        return [frame]
