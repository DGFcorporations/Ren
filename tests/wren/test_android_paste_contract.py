"""Source contract for Android confirmed-text paste integrity."""

import re
from pathlib import Path


def test_confirmed_paste_has_no_clipboard_fallback():
    source_path = (
        Path(__file__).resolve().parents[2]
        / "android/app/src/main/java/com/dgf/wren/service/WrenAccessibilityService.kt"
    )
    source = source_path.read_text(encoding="utf-8")
    match = re.search(
        r"fun pasteTextIntoActive\(text: String\): Boolean \{(.*?)\n    \}",
        source,
        re.DOTALL,
    )
    assert match is not None
    body = match.group(1)

    assert "ACTION_PASTE" not in body
    assert re.search(
        r"return\s+focused\.performAction\(\s*"
        r"AccessibilityNodeInfo\.ACTION_SET_TEXT,\s*args\s*\)",
        body,
    )
