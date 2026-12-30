"""Hermetic tests for the Gemini Live voice backend (wren.voice.live_backend).

Fake bridge websocket server — no Google, no keys, no network beyond loopback.
Proves: frame round-trip, transcript parsing, interrupted flush, breaker state
transitions per error class, fallback engagement, zero key material invariant.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

websockets = pytest.importorskip("websockets")

from wren.voice.live_backend import (  # noqa: E402
    BREAKER_RULE_V1,
    CircuitBreaker,
    GeminiLiveBackend,
    classify_bridge_error,
)


# ---------------------------------------------------------------- breaker ---
def test_breaker_rule_version_pinned():
    assert BREAKER_RULE_V1 == "breaker-v1"


def test_breaker_closed_initially():
    b = CircuitBreaker()
    assert b.live_allowed() is True


def test_quota_opens_breaker_for_session():
    b = CircuitBreaker()
    b.record_error("quota")
    assert b.live_allowed() is False
    # session-scoped: does NOT heal with time (no time travel healing)
    b._opened_at = 0.0  # simulate long ago
    assert b.live_allowed() is False


def test_spend_cap_opens_breaker_for_session():
    b = CircuitBreaker()
    b.record_error("spend_cap")
    assert b.live_allowed() is False


def test_auth_disables_until_restart():
    b = CircuitBreaker()
    b.record_error("auth")
    assert b.live_allowed() is False
    assert b.disabled is True


def test_network_error_does_not_open_breaker():
    b = CircuitBreaker()
    b.record_error("network")
    assert b.live_allowed() is True  # retry next turn per contract


def test_upstream_error_does_not_open_breaker():
    b = CircuitBreaker()
    b.record_error("upstream")
    assert b.live_allowed() is True


def test_breaker_deterministic_same_sequence_same_state():
    seq = ["network", "quota", "upstream"]
    states = []
    for _ in range(2):
        b = CircuitBreaker()
        for e in seq:
            b.record_error(e)
        states.append((b.live_allowed(), b.disabled, b.last_error))
    assert states[0] == states[1]


# ------------------------------------------------------- error classifier ---
def test_classify_spend_cap():
    assert classify_bridge_error("the AI Studio project hit its spending cap") == "spend_cap"


def test_classify_quota():
    assert classify_bridge_error("429 resource_exhausted quota") == "quota"


def test_classify_auth():
    assert classify_bridge_error("401 api key rejected") == "auth"


def test_classify_network():
    assert classify_bridge_error("connection timed out") == "network"


def test_classify_upstream_default():
    assert classify_bridge_error("something unexpected") == "upstream"


def test_classifier_redacts_key_material():
    out = classify_bridge_error("auth failed key=AIzaSySECRETKEY123456")
    assert "SECRET" not in out


# ------------------------------------------------------- fake bridge server -
class FakeBridge:
    """In-process websocket server mimicking the workstation bridge protocol."""

    def __init__(self):
        self.received_audio: list[bytes] = []
        self.received_control: list[dict] = []
        self.inject_events: list[dict] = []
        self.inject_audio: bytes = b""
        self._server = None
        self._loop = None
        self._thread = None
        self.port = 0

    async def _handler(self, ws):
        # send setup ok then any injected events/audio
        await ws.send(json.dumps({"type": "setup", "ok": True, "model": "fake-live"}))
        for ev in self.inject_events:
            await ws.send(json.dumps(ev))
        if self.inject_audio:
            await ws.send(self.inject_audio)
        try:
            async for message in ws:
                if isinstance(message, bytes):
                    self.received_audio.append(message)
                else:
                    try:
                        self.received_control.append(json.loads(message))
                    except Exception:
                        pass
        except Exception:
            pass

    def start(self):
        ready = threading.Event()

        def _run():
            async def main():
                import websockets as _ws
                self._server = await _ws.serve(self._handler, "127.0.0.1", 0)
                self.port = self._server.sockets[0].getsockname()[1]
                ready.set()
                await asyncio.Future()  # run forever
            try:
                asyncio.run(main())
            except Exception:
                ready.set()

        self._thread = threading.Thread(target=_run, daemon=True)
        self._thread.start()
        assert ready.wait(timeout=8), "fake bridge failed to start"
        return self


def test_backend_connects_and_receives_setup():
    bridge = FakeBridge().start()
    events = []
    be = GeminiLiveBackend(
        bridge_url=f"ws://127.0.0.1:{bridge.port}/ws/voice/gemini-live",
        on_event=events.append,
    )
    try:
        assert be.start_session(timeout=8) is True
        deadline = time.time() + 4
        while time.time() < deadline and not any(e.get("type") == "setup" for e in events):
            time.sleep(0.05)
        assert any(e.get("type") == "setup" for e in events), events
    finally:
        be.close()


def test_backend_streams_mic_frames_binary():
    bridge = FakeBridge().start()
    be = GeminiLiveBackend(bridge_url=f"ws://127.0.0.1:{bridge.port}/x", on_event=lambda e: None)
    try:
        assert be.start_session(timeout=8) is True
        be.feed_audio(b"\x01\x02" * 256)
        be.feed_audio(b"\x03\x04" * 256)
        deadline = time.time() + 4
        while time.time() < deadline and len(bridge.received_audio) < 2:
            time.sleep(0.05)
        assert bridge.received_audio[:2] == [b"\x01\x02" * 256, b"\x03\x04" * 256]
    finally:
        be.close()


def test_backend_feed_before_session_is_dropped_not_fatal():
    be = GeminiLiveBackend(bridge_url="ws://127.0.0.1:9/x", on_event=lambda e: None)
    be.feed_audio(b"\x00" * 512)  # must not raise
    be.close()


def test_backend_connect_failure_returns_false_not_raise():
    be = GeminiLiveBackend(bridge_url="ws://127.0.0.1:9/x", on_event=lambda e: None)
    assert be.start_session(timeout=4) is False
    be.close()


def test_transcript_events_surface():
    bridge = FakeBridge()
    bridge.inject_events = [
        {"type": "input_transcript", "text": "hey ren"},
        {"type": "output_transcript", "text": "hello there"},
        {"type": "turn_complete"},
    ]
    bridge.start()
    events = []
    be = GeminiLiveBackend(bridge_url=f"ws://127.0.0.1:{bridge.port}/x", on_event=events.append)
    try:
        assert be.start_session(timeout=8) is True
        deadline = time.time() + 4
        while time.time() < deadline and not any(e.get("type") == "turn_complete" for e in events):
            time.sleep(0.05)
        types = [e.get("type") for e in events]
        assert "input_transcript" in types and "output_transcript" in types and "turn_complete" in types
    finally:
        be.close()


def test_error_event_feeds_breaker_and_surfaces():
    bridge = FakeBridge()
    bridge.inject_events = [{"type": "error", "code": "quota", "message": "429 quota exhausted"}]
    bridge.start()
    events = []
    breaker = CircuitBreaker()
    be = GeminiLiveBackend(
        bridge_url=f"ws://127.0.0.1:{bridge.port}/x", on_event=events.append, breaker=breaker,
    )
    try:
        assert be.start_session(timeout=8) is True
        deadline = time.time() + 4
        while time.time() < deadline and breaker.live_allowed():
            time.sleep(0.05)
        assert breaker.live_allowed() is False
        assert any(e.get("type") == "error" for e in events)
    finally:
        be.close()


def test_audio_out_routed_to_playback_sink_not_disk():
    bridge = FakeBridge()
    bridge.inject_audio = b"\x07" * 480 * 2  # one 10 ms 24 kHz chunk
    bridge.start()
    chunks = []
    be = GeminiLiveBackend(
        bridge_url=f"ws://127.0.0.1:{bridge.port}/x",
        on_event=lambda e: None,
        audio_sink=chunks.append,
    )
    try:
        assert be.start_session(timeout=8) is True
        deadline = time.time() + 4
        while time.time() < deadline and not chunks:
            time.sleep(0.05)
        assert chunks and chunks[0] == b"\x07" * 480 * 2
    finally:
        be.close()


def test_interrupt_event_flushes_playback():
    bridge = FakeBridge()
    bridge.inject_events = [{"type": "interrupted"}]
    bridge.start()
    events = []
    be = GeminiLiveBackend(bridge_url=f"ws://127.0.0.1:{bridge.port}/x", on_event=events.append)
    flush_calls = []
    be._flush_playback = lambda reason="": flush_calls.append(reason)  # observe flush
    try:
        assert be.start_session(timeout=8) is True
        deadline = time.time() + 4
        while time.time() < deadline and not flush_calls:
            time.sleep(0.05)
        assert flush_calls, "interrupted must flush playback"
    finally:
        be.close()


def test_no_key_material_in_module_source():
    import inspect

    import wren.voice.live_backend as mod
    src = inspect.getsource(mod)
    for forbidden in ("AIza", "api_key=", "GEMINI_API_KEY", "apiKey"):
        assert forbidden not in src, f"key material or key plumbing leaked into backend: {forbidden}"


# ---------------------------------------------------- session manager -------
from wren.voice.live_backend import LiveVoiceSession  # noqa: E402


class FakeWake:
    def __init__(self):
        self.armed = False
        self.frames = 0

    def feed(self, pcm: bytes) -> bool:
        """Return True when the wake word fires — deterministic test double."""
        self.frames += 1
        if self.armed:
            self.armed = False
            return True
        return False


def _mk_session(bridge_url, events, wake=None):
    wake = wake or FakeWake()
    sess = LiveVoiceSession(
        bridge_url=bridge_url,
        wake_detector=wake.feed,
        on_input_transcript=lambda t: events.append(("in", t)),
        on_output_transcript=lambda t: events.append(("out", t)),
        on_state=lambda s: events.append(("state", s)),
        inactivity_timeout=0.5,
    )
    return sess, wake


def test_session_idle_drops_audio_until_wake():
    bridge = FakeBridge().start()
    events = []
    sess, wake = _mk_session(f"ws://127.0.0.1:{bridge.port}/x", events)
    try:
        sess.feed_audio(b"\x00" * 1024, 0.1)
        time.sleep(0.3)
        assert not bridge.received_audio, "idle frames must never reach the bridge"
    finally:
        sess.close()


def test_session_wake_arms_and_streams():
    bridge = FakeBridge().start()
    events = []
    sess, wake = _mk_session(f"ws://127.0.0.1:{bridge.port}/x", events)
    try:
        wake.armed = True  # next feed fires the wake word
        sess.feed_audio(b"\x00" * 1024, 0.1)  # wake frame
        deadline = time.time() + 5
        while time.time() < deadline and sess.state != "armed":
            time.sleep(0.05)
        assert sess.state == "armed", events
        sess.feed_audio(b"\x05" * 512, 0.4)
        deadline = time.time() + 4
        while time.time() < deadline and not bridge.received_audio:
            time.sleep(0.05)
        assert bridge.received_audio, "armed frames must stream to the bridge"
    finally:
        sess.close()


def test_session_disarms_after_inactivity():
    bridge = FakeBridge().start()
    events = []
    sess, wake = _mk_session(f"ws://127.0.0.1:{bridge.port}/x", events)
    try:
        wake.armed = True
        sess.feed_audio(b"\x00" * 1024, 0.1)
        deadline = time.time() + 5
        while time.time() < deadline and sess.state != "armed":
            time.sleep(0.05)
        assert sess.state == "armed"
        time.sleep(1.2)  # inactivity_timeout=0.5
        assert sess.state == "idle", f"should disarm after inactivity, got {sess.state}"
    finally:
        sess.close()


def test_session_breaker_open_never_connects():
    bridge = FakeBridge().start()
    events = []
    sess, wake = _mk_session(f"ws://127.0.0.1:{bridge.port}/x", events)
    sess.breaker.record_error("quota")
    try:
        wake.armed = True
        sess.feed_audio(b"\x00" * 1024, 0.1)
        time.sleep(0.6)
        assert sess.state == "idle", "breaker-open must refuse arming"
        assert not bridge.received_audio
        assert any(e == ("state", "fallback") for e in events), events
    finally:
        sess.close()


def test_session_transcripts_surface_to_callbacks():
    bridge = FakeBridge()
    bridge.inject_events = [
        {"type": "input_transcript", "text": "hey ren"},
        {"type": "output_transcript", "text": "hi there"},
        {"type": "turn_complete"},
    ]
    bridge.start()
    events = []
    sess, wake = _mk_session(f"ws://127.0.0.1:{bridge.port}/x", events)
    try:
        wake.armed = True
        sess.feed_audio(b"\x00" * 1024, 0.1)
        deadline = time.time() + 5
        while time.time() < deadline and ("out", "hi there") not in events:
            time.sleep(0.05)
        assert ("in", "hey ren") in events
        assert ("out", "hi there") in events
    finally:
        sess.close()


def test_session_ptt_arm_external():
    bridge = FakeBridge().start()
    events = []
    sess, wake = _mk_session(f"ws://127.0.0.1:{bridge.port}/x", events)
    try:
        sess.arm_external()  # push-to-talk path — no wake word needed
        deadline = time.time() + 5
        while time.time() < deadline and sess.state != "armed":
            time.sleep(0.05)
        assert sess.state == "armed"
    finally:
        sess.close()
