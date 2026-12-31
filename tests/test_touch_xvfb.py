"""Xvfb end-to-end proof: real xdotool actuation inside a virtual display.

Skips cleanly when Xvfb or xdotool are unavailable. Never touches the real display.
"""
import os
import shutil
import subprocess
import time

import pytest

from wren.touch.dispatcher import TouchDispatcher

pytestmark = pytest.mark.skipif(
    not (
        shutil.which("Xvfb")
        and shutil.which("xdotool")
        and (shutil.which("xclock") or shutil.which("xmessage"))
    ),
    reason="Xvfb/xdotool test harness unavailable",
)


@pytest.fixture
def virtual_display():
    disp = ":98"
    proc = subprocess.Popen(
        ["Xvfb", disp, "-screen", "0", "1280x800x24"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    time.sleep(1.2)
    env = dict(os.environ, DISPLAY=disp)
    yield env
    proc.terminate()
    proc.wait(timeout=5)


def test_real_xdotool_actuation_in_virtual_display(virtual_display):
    # ledger capturing rows in order
    rows = []

    class L:
        def record(self, verb, detail, *, phase):
            rows.append((verb, phase))

    env = virtual_display

    def real_xdo(*args):
        proc = subprocess.run(
            ["xdotool", *[str(a) for a in args]],
            capture_output=True, text=True, timeout=10, env=env,
        )
        return proc.stdout.strip()

    d = TouchDispatcher(xdotool=real_xdo, ledger=L())
    # open a harmless test window
    if shutil.which("xmessage"):
        subprocess.Popen(["xmessage", "wren touch test"], env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.8)
    # actuate: move + click at a coordinate, keypress, scroll — must not raise
    d.click(100, 100)
    d.key("Return")
    d.scroll("down", amount=1)
    d.type_text("hello")
    assert ("click", "ledgered") in rows
    assert ("click", "executed") in rows
    # ledger-before-execution ordering holds for every executed verb
    for verb in ("click", "key", "scroll", "type"):
        phases = [p for v, p in rows if v == verb]
        assert "ledgered" in phases and "executed" in phases
        assert phases.index("ledgered") < phases.index("executed")
