"""Tests for global hotkeys: Ctrl+Shift dictate, Alt+Space talk, Ctrl+Alt+Q quit, and chord safety."""
import pytest

from wren.cli import (
    DEFAULT_HOTKEY,
    DEFAULT_QUIT_HOTKEY,
    DEFAULT_TALK_HOTKEY,
    _canon_key,
    _parse_hotkey,
)


def test_default_hotkeys_preserve_openwhispr_ctrl_alt():
    """Ctrl+Shift dictates and Alt+Space talks so OpenWhispr on Ctrl+Alt never collides."""
    assert DEFAULT_HOTKEY == "<ctrl>+<shift>"
    assert DEFAULT_TALK_HOTKEY == "<alt>+<space>"
    assert DEFAULT_QUIT_HOTKEY == "<ctrl>+<alt>+q"
    assert len(_parse_hotkey(DEFAULT_HOTKEY)) == 2
    assert len(_parse_hotkey(DEFAULT_TALK_HOTKEY)) == 2


class _NamedKey:
    def __init__(self, name):
        self.name = name


class _CharKey:
    def __init__(self, char):
        self.char = char


def test_canon_key_normalizes_left_right_modifiers_and_keycode_chars():
    assert _canon_key(_NamedKey("ctrl")) == "ctrl"
    assert _canon_key(_NamedKey("ctrl_r")) == "ctrl"
    assert _canon_key(_NamedKey("shift")) == "shift"
    assert _canon_key(_NamedKey("shift_r")) == "shift"
    assert _canon_key(_NamedKey("alt")) == "alt"
    assert _canon_key(_NamedKey("alt_r")) == "alt"
    assert _canon_key(_NamedKey("alt_gr")) == "alt"
    assert _canon_key(_NamedKey("cmd_r")) == "cmd"
    assert _canon_key(_NamedKey("space")) == "space"
    assert _canon_key(_CharKey("q")) == "q"
    assert _canon_key(_CharKey("Q")) == "q"


def test_canon_key_matches_real_pynput_objects_when_display_backend_exists():
    keyboard = pytest.importorskip("pynput.keyboard")
    assert _canon_key(keyboard.Key.ctrl_l) == "ctrl"
    assert _canon_key(keyboard.Key.ctrl_r) == "ctrl"
    assert _canon_key(keyboard.Key.shift_l) == "shift"
    assert _canon_key(keyboard.Key.alt_r) == "alt"
    assert _canon_key(keyboard.Key.space) == "space"
    assert _canon_key(keyboard.KeyCode.from_char("q")) == "q"


def test_parse_empty_spec_yields_empty_set():
    assert _parse_hotkey("") == set()


def test_parse_rejects_unknown_named_key():
    with pytest.raises(ValueError):
        _parse_hotkey("<ctrl>+<shift>+f9")
