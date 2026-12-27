"""Gemini Live voice backend — websocket client to the local workstation bridge.

The bridge (dgf-ops workstation bridge, loopback :8787) owns the Google
BidiGenerateContent session and all key custody. This client never reads,
receives, logs, or persists any credential. Wire protocol:

  client -> bridge  binary frame : raw PCM16LE mono 16 kHz mic audio
                    text frame   : {"type":"audio_end"} | {"type":"close"} | typed turns
  bridge -> client  binary frame : raw PCM16LE mono 24 kHz model audio
                    text frame   : JSON events (setup/input_transcript/
                                   output_transcript/text/interrupted/
                                   turn_complete/error)

Threading model: Wren is thread-based; the ws client runs a private asyncio
loop on a daemon thread. feed_audio is thread-safe fire-and-forget.
"""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any

BREAKER_RULE_V1 = "breaker-v1"

_KEY_RE = re.compile(r"(key=|api[_-]?key[\"':= ]+)[A-Za-z0-9_\-.]+", re.I)


def _sanitize(msg: Any) -> str:
    return _KEY_RE.sub(r"\1<redacted>", str(msg))[:400]


def classify_bridge_error(message: Any) -> str:
    """Classify a bridge/upstream error string into breaker categories.

    Mirrors the bridge's own classifier so breaker behavior is consistent
    across desk and phone paths. Never leaks key material.
    """
    text = _sanitize(message)
    low = text.lower()
    if "spending cap" in low or ("spend" in low and "cap" in low):
        return "spend_cap"
    if "429" in text or "resource_exhausted" in low or "quota" in low:
        return "quota"
    if "api key" in low or "401" in text or "403" in text or "permission" in low:
        return "auth"
    if (
        "timed out" in low or "timeout" in low or "connection" in low
        or "unreachable" in low or "refused" in low
    ):
        return "network"
    return "upstream"


class CircuitBreaker:
    """BREAKER_RULE_V1 — deterministic backend-selection state machine.

    closed           : Live allowed.
    open (session)   : quota/spend_cap — Live disallowed for the process session.
    disabled         : auth — Live disallowed until process restart.
    network/upstream : breaker stays closed; the failed turn falls back and the
                       next turn may retry Live.
    Same error-class sequence -> same state, byte-for-byte.
    """

    rule_version = BREAKER_RULE_V1

    def __init__(self) -> None:
        self._opened = False
        self._opened_at = 0.0
        self.disabled = False
        self.last_error: str = ""
        self._lock = threading.Lock()

    def live_allowed(self) -> bool:
        with self._lock:
            return not self._opened and not self.disabled

    def record_error(self, error_class: str) -> None:
        with self._lock:
            self.last_error = error_class
            if error_class in ("quota", "spend_cap"):
                self._opened = True
                self._opened_at = time.time()
            elif error_class == "auth":
                self.disabled = True

    def state(self) -> str:
        with self._lock:
            if self.disabled:
                return "disabled"
            if self._opened:
                return "open"
            return "closed"


class GeminiLiveBackend:
    """Thin websocket client for one Gemini Live conversation session.

    Parameters
    ----------
    bridge_url: ws URL of the bridge endpoint (loopback only by contract).
    on_event: callback receiving normalized event dicts — keys mirror the
        bridge event types (setup/input_transcript/output_transcript/text/
        interrupted/turn_complete/error/closed).
    audio_sink: callback receiving raw PCM16LE mono 24 kHz playback chunks.
        Defaults to ffplay raw-pipe playback when constructed via
        `with_default_playback`.
    breaker: shared CircuitBreaker; error events feed it.
    """

    def __init__(
        self,
        *,
        bridge_url: str,
        on_event: Callable[[dict], None],
        audio_sink: Callable[[bytes], None] | None = None,
        breaker: CircuitBreaker | None = None,
    ) -> None:
        if not bridge_url.startswith("ws://127.0.0.1") and not bridge_url.startswith("ws://localhost"):
            raise ValueError("bridge_url must be loopback — the bridge never leaves the box")
        self.bridge_url = bridge_url
        self.on_event = on_event
        self.audio_sink = audio_sink or (lambda chunk: None)
        self.breaker = breaker or CircuitBreaker()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._ws: Any = None
        self._connected = threading.Event()
        self._setup_ok = threading.Event()
        self._closed = False
        self._conn_error: str = ""
        self._lock = threading.Lock()
        self._playback = None  # ffplay process when using default playback

    # ---------------------------------------------------------- lifecycle --
    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop and self._loop.is_running():
                return self._loop

            ready = threading.Event()

            def _run() -> None:
                self._loop = asyncio.new_event_loop()
                asyncio.set_event_loop(self._loop)
                ready.set()
                self._loop.run_forever()
                self._loop.close()

            self._loop_thread = threading.Thread(target=_run, daemon=True, name="wren-live-ws")
            self._loop_thread.start()
            if not ready.wait(timeout=5):
                raise RuntimeError("live backend event loop failed to start")
            assert self._loop is not None
            return self._loop

    def start_session(self, timeout: float = 8.0) -> bool:
        """Connect to the bridge and await the setup event. False on failure."""
        if self._closed:
            return False
        try:
            loop = self._ensure_loop()
        except Exception:
            return False
        fut = asyncio.run_coroutine_threadsafe(self._connect(), loop)
        try:
            fut.result(timeout=timeout)
        except Exception as exc:
            self._conn_error = _sanitize(exc)
            self.breaker.record_error("network")
            return False
        return self._connected.wait(timeout=timeout)

    async def _connect(self) -> None:
        import websockets

        ws = await websockets.connect(self.bridge_url, max_size=None, open_timeout=6)
        self._ws = ws
        self._connected.set()
        asyncio.create_task(self._recv_loop(ws))

    async def _recv_loop(self, ws) -> None:
        try:
            async for message in ws:
                if isinstance(message, bytes):
                    try:
                        self.audio_sink(message)
                    except Exception:
                        pass
                    continue
                try:
                    ev = json.loads(message)
                except Exception:
                    continue
                self._handle_event(ev)
        except Exception as exc:
            self._emit({"type": "error", "code": "network", "message": _sanitize(exc)})
        finally:
            self._emit({"type": "closed"})

    # ------------------------------------------------------------- events --
    def _handle_event(self, ev: dict) -> None:
        etype = str(ev.get("type") or "")
        if etype == "error":
            cls = str(ev.get("code") or "") or classify_bridge_error(ev.get("message", ""))
            ev = {**ev, "code": cls, "message": _sanitize(ev.get("message", ""))}
            self.breaker.record_error(cls)
        elif etype == "setup" and ev.get("ok"):
            self._setup_ok.set()
        elif etype == "interrupted":
            self._flush_playback(reason="interrupted")
        self._emit(ev)

    def _emit(self, ev: dict) -> None:
        try:
            self.on_event(ev)
        except Exception:
            pass

    # --------------------------------------------------------------- input --
    def feed_audio(self, pcm: bytes) -> None:
        """Forward one armed PCM16LE mono 16 kHz mic frame. Drops silently if no session."""
        ws = self._ws
        loop = self._loop
        if not pcm or ws is None or loop is None or not self._connected.is_set():
            return

        async def _send() -> None:
            try:
                await ws.send(pcm)
            except Exception:
                pass

        try:
            asyncio.run_coroutine_threadsafe(_send(), loop)
        except Exception:
            pass

    def send_control(self, payload: dict) -> None:
        """Send a JSON control frame (audio_end/close/text turn)."""
        ws = self._ws
        loop = self._loop
        if ws is None or loop is None or not self._connected.is_set():
            return

        async def _send() -> None:
            try:
                await ws.send(json.dumps(payload))
            except Exception:
                pass

        try:
            asyncio.run_coroutine_threadsafe(_send(), loop)
        except Exception:
            pass

    # ------------------------------------------------------------ playback --
    def _flush_playback(self, reason: str = "") -> None:
        """Kill any in-flight playback process within one audio chunk."""
        proc = self._playback
        self._playback = None
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass

    # ------------------------------------------------------------- teardown --
    async def _shutdown(self) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
        for task in asyncio.all_tasks():
            if task is not asyncio.current_task():
                task.cancel()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.send_control({"type": "close"})
        except Exception:
            pass
        self._flush_playback(reason="close")
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                fut = asyncio.run_coroutine_threadsafe(self._shutdown(), loop)
                fut.result(timeout=2)
            except Exception:
                pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass


class LiveVoiceSession:
    """Wake-word-armed Gemini Live conversation manager.

    States: idle -> armed -> idle (inactivity) — deterministic, no ML.
    idle  : mic frames feed only the wake detector; nothing leaves the box.
    armed : mic frames stream to the bridge; transcripts/playback surface.
    The circuit breaker gates arming; when open, a wake attempt emits the
    `fallback` state so the caller can engage the cascaded pipeline instead.
    """

    def __init__(
        self,
        *,
        bridge_url: str,
        wake_detector: Callable[[bytes], bool],
        on_input_transcript: Callable[[str], None] | None = None,
        on_output_transcript: Callable[[str], None] | None = None,
        on_turn_complete: Callable[[], None] | None = None,
        on_state: Callable[[str], None] | None = None,
        on_level: Callable[[float], None] | None = None,
        breaker: CircuitBreaker | None = None,
        audio_sink: Callable[[bytes], None] | None = None,
        inactivity_timeout: float = 20.0,
    ) -> None:
        self.breaker = breaker or CircuitBreaker()
        self._wake = wake_detector
        self._on_in = on_input_transcript or (lambda t: None)
        self._on_out = on_output_transcript or (lambda t: None)
        self._on_turn_complete = on_turn_complete or (lambda: None)
        self._on_state = on_state or (lambda s: None)
        self._on_level = on_level or (lambda v: None)
        self._inactivity = max(0.2, float(inactivity_timeout))
        self._backend = GeminiLiveBackend(
            bridge_url=bridge_url,
            on_event=self._handle_event,
            audio_sink=audio_sink or self._default_audio_sink,
            breaker=self.breaker,
        )
        self.state = "idle"
        self._last_activity = 0.0
        self._lock = threading.Lock()
        self._closed = False
        self._watcher = threading.Thread(
            target=self._watch_inactivity, daemon=True, name="wren-live-inactivity"
        )
        self._watcher.start()
        self._playback_proc: subprocess.Popen | None = None

    # ------------------------------------------------------------- playback --
    def _default_audio_sink(self, chunk: bytes) -> None:
        """Stream raw PCM16LE mono 24 kHz into an ffplay raw pipe — RAM only."""
        proc = self._playback_proc
        if proc is None or proc.poll() is not None:
            try:
                proc = subprocess.Popen(
                    ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet",
                     "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", "pipe:0"],
                    stdin=subprocess.PIPE,
                )
                self._playback_proc = proc
            except Exception:
                self._playback_proc = None
                return
        try:
            if proc.stdin:
                proc.stdin.write(chunk)
                proc.stdin.flush()
        except Exception:
            self._flush_playback_local()
        try:
            self._on_level(min(1.0, len(chunk) / 4096.0))
        except Exception:
            pass

    def _flush_playback_local(self) -> None:
        proc = self._playback_proc
        self._playback_proc = None
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass

    # --------------------------------------------------------------- events --
    def _handle_event(self, ev: dict) -> None:
        etype = str(ev.get("type") or "")
        if etype == "input_transcript":
            self._on_in(str(ev.get("text") or ""))
        elif etype == "output_transcript":
            self._on_out(str(ev.get("text") or ""))
        elif etype == "turn_complete":
            with self._lock:
                self._last_activity = time.time()
            self._flush_playback_local()
            try:
                self._on_turn_complete()
            except Exception:
                pass
        elif etype == "interrupted":
            self._flush_playback_local()
        elif etype == "closed" and self.state == "armed":
            # bridge dropped mid-arm — back to idle; breaker decides next time
            self._set_state("idle")

    def _set_state(self, state: str) -> None:
        with self._lock:
            self.state = state
        try:
            self._on_state(state)
        except Exception:
            pass

    # ---------------------------------------------------------------- input --
    def feed_audio(self, pcm: bytes, rms: float = 0.0) -> None:
        """Feed one mic frame. Idle frames never leave the box."""
        if self._closed or not pcm:
            return
        if self.state == "armed":
            with self._lock:
                self._last_activity = time.time()
            self._backend.feed_audio(pcm)
            return
        # idle — wake detection only
        try:
            fired = self._wake(pcm)
        except Exception:
            fired = False
        if fired:
            self._arm()

    def arm_external(self) -> None:
        """Push-to-talk / manual arming — same gate as wake-word arming."""
        if not self._closed:
            self._arm()

    def _arm(self) -> None:
        if self.state == "armed":
            return
        if not self.breaker.live_allowed():
            self._set_state("fallback")
            # fallback is transient: the turn belongs to the cascaded pipeline
            self._set_state("idle")
            return
        if self._backend.start_session(timeout=8):
            with self._lock:
                self._last_activity = time.time()
            self._set_state("armed")
        else:
            self._set_state("fallback")
            self._set_state("idle")

    # ------------------------------------------------------------ inactivity --
    def _watch_inactivity(self) -> None:
        while not self._closed:
            time.sleep(0.2)
            if self.state != "armed":
                continue
            with self._lock:
                quiet_for = time.time() - self._last_activity if self._last_activity else 0.0
            if self._last_activity and quiet_for > self._inactivity:
                self._backend.close()
                try:
                    self._backend = self._fresh_backend()
                except Exception:
                    pass
                self._set_state("idle")

    def _fresh_backend(self) -> GeminiLiveBackend:
        """Re-armable backend after a closed session — same wiring, same breaker."""
        return GeminiLiveBackend(
            bridge_url=self._backend.bridge_url,
            on_event=self._handle_event,
            audio_sink=self._backend.audio_sink,
            breaker=self.breaker,
        )

    def interrupt(self) -> None:
        """Barge-in: flush playback and let the server detect the interruption."""
        self._flush_playback_local()
        self._backend._flush_playback(reason="interrupt")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._flush_playback_local()
        try:
            self._backend.close()
        except Exception:
            pass
