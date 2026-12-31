"""Touch dispatcher: typed actuation verbs executed through xdotool with
ledger-first audit, actuation-time focus verification, and the
irreversible-class confirmation guard.

Contract invariants (wren-concierge-contract.md §3):
1. Irreversible verbs refuse execution without a fresh confirmation token
   bound to the exact action hash (<=30s old).
2. Every actuation writes its ledger row BEFORE execution.
3. Focus-dependent actuation verifies the target window at actuation time.
"""
from __future__ import annotations

import hashlib
import json
import shlex
import subprocess
import time
from collections.abc import Callable

CONFIRMATION_MAX_AGE_S = 30.0
SCROLL_KEYS = {"up": "4", "down": "5", "left": "6", "right": "7"}
IRREVERSIBLE_CLASSES = frozenset({
    "delete", "send", "purchase", "publish", "credential", "system-config",
})


class VerbValidationError(ValueError):
    pass


class FocusVerificationFailed(RuntimeError):
    pass


class IrreversibleWithoutConfirmation(PermissionError):
    pass


def _default_xdotool(*args: str) -> str:
    proc = subprocess.run(
        ["xdotool", *[str(a) for a in args]],
        capture_output=True, text=True, timeout=10, check=False,
    )
    return proc.stdout.strip()


class TouchDispatcher:
    def __init__(self, *, xdotool: Callable | None = None, ledger=None):
        self._xdotool = xdotool or _default_xdotool
        self._ledger = ledger

    @staticmethod
    def action_hash(verb: str, detail: dict) -> str:
        canonical = json.dumps({"verb": verb, "detail": detail}, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    def _record(self, verb: str, detail, *, phase: str) -> None:
        if self._ledger is not None:
            self._ledger.record(verb, detail, phase=phase)

    def _run(self, verb: str, detail, *args: str) -> str:
        self._record(verb, detail, phase="ledgered")
        out = self._xdotool(*[str(a) for a in args])
        self._record(verb, detail, phase="executed")
        return out

    def _verify_focus(self, require_focus_match: str | None) -> None:
        if not require_focus_match:
            return
        try:
            win = self._xdotool("getactivewindow")
            name = self._xdotool("getwindowname", win)
        except Exception as exc:
            raise FocusVerificationFailed(f"focus probe failed: {exc}") from exc
        if require_focus_match.lower() not in str(name).lower():
            raise FocusVerificationFailed(
                f"active window {name!r} does not match required {require_focus_match!r}"
            )

    # ── v1 verb set (contract: minimal 6) ──────────────────────────────

    def click(self, x: int, y: int, *, button: int = 1, require_focus_match: str | None = None) -> None:
        if not isinstance(x, int) or not isinstance(y, int) or x < 0 or y < 0:
            self._record("click", {"x": x, "y": y}, phase="rejected")
            raise VerbValidationError("click coordinates must be non-negative integers")
        detail = {"x": x, "y": y, "button": button}
        self._verify_focus(require_focus_match)
        self._record("click", detail, phase="ledgered")
        self._xdotool("mousemove", str(x), str(y))
        self._xdotool("click", str(button))
        self._record("click", detail, phase="executed")

    def type_text(self, text: str, *, require_focus_match: str | None = None) -> None:
        if not isinstance(text, str) or not text:
            raise VerbValidationError("type requires non-empty text")
        self._verify_focus(require_focus_match)
        self._run("type", {"len": len(text)}, "type", "--clearmodifiers", "--", text)

    def key(self, keyname: str, *, require_focus_match: str | None = None) -> None:
        if not isinstance(keyname, str) or not keyname.strip() or " " in keyname.strip():
            raise VerbValidationError("key requires a single xdotool key name")
        self._verify_focus(require_focus_match)
        self._run("key", {"key": keyname}, "key", "--clearmodifiers", keyname.strip())

    def scroll(self, direction: str, *, amount: int = 3, require_focus_match: str | None = None) -> None:
        if direction not in SCROLL_KEYS:
            raise VerbValidationError(f"scroll direction must be one of {sorted(SCROLL_KEYS)}")
        if not isinstance(amount, int) or not 1 <= amount <= 50:
            raise VerbValidationError("scroll amount must be 1..50")
        self._verify_focus(require_focus_match)
        detail = {"direction": direction, "amount": amount}
        self._record("scroll", detail, phase="ledgered")
        for _ in range(amount):
            self._xdotool("click", SCROLL_KEYS[direction])
        self._record("scroll", detail, phase="executed")

    def focus(self, window_match: str) -> str:
        if not isinstance(window_match, str) or not window_match.strip():
            raise VerbValidationError("focus requires a window match string")
        self._run("focus", {"match": window_match}, "search", "--name", window_match, "windowactivate")
        return window_match

    def open_app(self, command: str) -> None:
        if not isinstance(command, str) or not command.strip():
            raise VerbValidationError("open requires a non-empty command")
        try:
            argv = shlex.split(command)
        except ValueError as exc:
            raise VerbValidationError(f"open command is not valid shell-like syntax: {exc}") from exc
        if not argv:
            raise VerbValidationError("open requires a non-empty command")
        detail = {"command": command}
        self._record("open", detail, phase="ledgered")
        subprocess.Popen(
            argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self._record("open", detail, phase="executed")

    # ── irreversible-class guard (no v1 verbs are irreversible; the guard
    #    exists so future verbs cannot bypass it) ────────────────────────

    def execute_irreversible(
        self, verb: str, detail: dict, *, confirmation, actuate: Callable | None = None
    ) -> None:
        if verb not in IRREVERSIBLE_CLASSES:
            raise VerbValidationError(f"{verb!r} is not a registered irreversible class")
        expected = self.action_hash(verb, detail)
        ts = confirmation.get("ts") if isinstance(confirmation, dict) else None
        valid_ts = isinstance(ts, (int, float)) and not isinstance(ts, bool)
        age_s = (time.time() - ts) if valid_ts else None
        ok = (
            isinstance(confirmation, dict)
            and confirmation.get("action_hash") == expected
            and age_s is not None
            and 0 <= age_s <= CONFIRMATION_MAX_AGE_S
        )
        if not ok:
            self._record(verb, detail, phase="rejected")
            raise IrreversibleWithoutConfirmation(
                f"{verb} requires a confirmation token <= {CONFIRMATION_MAX_AGE_S}s old "
                "bound to the exact action hash"
            )
        self._record(verb, detail, phase="ledgered")
        if actuate is not None:
            actuate()
        self._record(verb, detail, phase="executed")
