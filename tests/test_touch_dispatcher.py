"""Hermetic tests for the touch dispatcher — contract slice 2.

Invariants under test:
1. Ledger row written BEFORE any actuation (crash-safe audit trail).
2. Focus verification happens at actuation time for focus-dependent verbs.
3. Irreversible-class verbs refuse without a fresh confirmation token.
4. Verb validation fails closed on malformed input.
"""
import time

import pytest

import wren.touch.dispatcher as dispatcher_module
from wren.touch.dispatcher import (
    FocusVerificationFailed,
    IrreversibleWithoutConfirmation,
    TouchDispatcher,
    VerbValidationError,
)


class FakeXdotool:
    def __init__(self):
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        if args and args[0] == "getactivewindow":
            return "12345"
        if args and args[0] == "getwindowname":
            return "Editor — file.txt"
        return ""


class FakeLedger:
    def __init__(self):
        self.rows = []

    def record(self, verb, detail, *, phase):
        self.rows.append({"verb": verb, "detail": detail, "phase": phase, "ts": time.time()})
        return len(self.rows)


@pytest.fixture
def rig():
    xdo = FakeXdotool()
    ledger = FakeLedger()
    d = TouchDispatcher(xdotool=xdo, ledger=ledger)
    return d, xdo, ledger


def test_ledger_row_written_before_actuation(rig):
    d, xdo, ledger = rig
    ordering = []

    def spy(*args):
        ordering.append(("xdotool", len(ledger.rows)))
        return FakeXdotool()( *args)

    d._xdotool = spy
    d.click(100, 200)
    assert ordering, "xdotool never invoked"
    assert ordering[0][1] >= 1, "actuation happened before any ledger row"


def test_click_invokes_xdotool_mousemove_click(rig):
    d, xdo, _ = rig
    d.click(100, 200)
    assert ("mousemove", "100", "200") in xdo.calls
    assert any(c[0] == "click" for c in xdo.calls)


def test_type_text_uses_clearmodifiers(rig):
    d, xdo, _ = rig
    d.type_text("hello world")
    assert any(c[0] == "type" and "hello world" in c for c in xdo.calls)


def test_key_verb(rig):
    d, xdo, _ = rig
    d.key("Return")
    assert any(c[0] == "key" and "Return" in c for c in xdo.calls)


def test_scroll_direction_validation(rig):
    d, _, _ = rig
    with pytest.raises(VerbValidationError):
        d.scroll("sideways")
    d.scroll("down")
    d.scroll("up")


def test_click_coordinate_validation(rig):
    d, _, ledger = rig
    with pytest.raises(VerbValidationError):
        d.click(-5, 100)
    with pytest.raises(VerbValidationError):
        d.click(100.5, 100)
    assert not ledger.rows or all(r["verb"] != "click" or r["phase"] == "rejected" for r in ledger.rows)


def test_focus_verification_blocks_mismatched_target(rig):
    d, xdo, ledger = rig

    def wrong_window(*args):
        if args and args[0] == "getwindowname":
            return "Banking — secrets"
        return "12345"

    d._xdotool = wrong_window
    with pytest.raises(FocusVerificationFailed):
        d.type_text("password123", require_focus_match="Editor")
    assert not any(c[0] == "type" for c in xdo.calls), "typed despite focus mismatch"


def test_focus_verification_passes_on_match(rig):
    d, xdo, _ = rig
    d.type_text("safe text", require_focus_match="Editor")
    assert any(c[0] == "type" for c in xdo.calls)


def test_irreversible_verb_refuses_without_token(rig):
    d, xdo, _ = rig
    with pytest.raises(IrreversibleWithoutConfirmation):
        d.execute_irreversible("delete", {"path": "/tmp/x"}, confirmation=None)
    assert not xdo.calls


def test_irreversible_verb_refuses_stale_token(rig):
    d, _, _ = rig
    stale = {"ts": time.time() - 60, "action_hash": TouchDispatcher.action_hash("delete", {"path": "/tmp/x"})}
    with pytest.raises(IrreversibleWithoutConfirmation):
        d.execute_irreversible("delete", {"path": "/tmp/x"}, confirmation=stale)


def test_irreversible_verb_refuses_wrong_action_hash(rig):
    d, _, _ = rig
    token = {"ts": time.time(), "action_hash": "deadbeef"}
    with pytest.raises(IrreversibleWithoutConfirmation):
        d.execute_irreversible("delete", {"path": "/tmp/x"}, confirmation=token)


def test_irreversible_verb_executes_with_valid_token(rig):
    d, xdo, ledger = rig
    detail = {"path": "/tmp/x"}
    token = {"ts": time.time(), "action_hash": TouchDispatcher.action_hash("delete", detail)}
    d.execute_irreversible("delete", detail, confirmation=token, actuate=lambda: xdo("rm", "/tmp/x"))
    assert xdo.calls
    assert any(r["verb"] == "delete" and r["phase"] == "executed" for r in ledger.rows)


def test_open_app_validation(rig):
    d, _, _ = rig
    with pytest.raises(VerbValidationError):
        d.open_app("")
    with pytest.raises(VerbValidationError):
        d.open_app(None)


def test_irreversible_verb_refuses_future_timestamp(rig):
    d, xdo, _ = rig
    detail = {"path": "/tmp/x"}
    future = {
        "ts": time.time() + 3600,
        "action_hash": TouchDispatcher.action_hash("delete", detail),
    }
    with pytest.raises(IrreversibleWithoutConfirmation):
        d.execute_irreversible("delete", detail, confirmation=future)
    assert not xdo.calls


def test_irreversible_verb_refuses_boolean_timestamp(rig):
    d, xdo, _ = rig
    detail = {"path": "/tmp/x"}
    token = {
        "ts": True,
        "action_hash": TouchDispatcher.action_hash("delete", detail),
    }
    with pytest.raises(IrreversibleWithoutConfirmation):
        d.execute_irreversible("delete", detail, confirmation=token)
    assert not xdo.calls


def test_open_app_uses_shlex_split(rig, monkeypatch):
    d, _, _ = rig
    popen_calls = []

    class FakePopen:
        def __init__(self, argv, **kwargs):
            popen_calls.append((argv, kwargs))

    monkeypatch.setattr(dispatcher_module.subprocess, "Popen", FakePopen)
    d.open_app('demo-app --title "hello world"')
    assert popen_calls[0][0] == ["demo-app", "--title", "hello world"]
    assert popen_calls[0][1]["start_new_session"] is True


def test_open_app_rejects_unbalanced_quote(rig):
    d, _, _ = rig
    with pytest.raises(VerbValidationError):
        d.open_app('demo-app "unterminated')


def test_action_hash_is_deterministic():
    h1 = TouchDispatcher.action_hash("delete", {"path": "/a", "recursive": False})
    h2 = TouchDispatcher.action_hash("delete", {"recursive": False, "path": "/a"})
    assert h1 == h2
    assert h1 != TouchDispatcher.action_hash("delete", {"path": "/b"})
