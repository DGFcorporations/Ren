import os
import subprocess
import sys
from pathlib import Path

import pytest

from wren.core.runtime_lock import RuntimeLock, RuntimeLockUnavailable

CHILD_HOLDER = """
import sys
from wren.core.runtime_lock import RuntimeLock
lock = RuntimeLock.acquire(sys.argv[1])
print('acquired', flush=True)
sys.stdin.read()
"""


def test_same_directory_excludes_another_process(tmp_path: Path):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).parents[2] / "src")
    child = subprocess.Popen(
        [sys.executable, "-c", CHILD_HOLDER, str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "acquired"
        with pytest.raises(RuntimeLockUnavailable):
            RuntimeLock.acquire(tmp_path)
    finally:
        if child.stdin is not None:
            child.stdin.close()
        child.wait(timeout=5)
        if child.stderr is not None:
            assert child.stderr.read() == ""


def test_release_allows_reacquire_and_preserves_lock_file(tmp_path: Path):
    lock = RuntimeLock.acquire(tmp_path)
    lock_file = tmp_path / "wren-runtime.lock"
    assert lock_file.exists()
    lock.release()
    assert lock_file.exists()

    second = RuntimeLock.acquire(tmp_path)
    second.release()


def test_process_loss_releases_lock(tmp_path: Path):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).parents[2] / "src")
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os,sys; from wren.core.runtime_lock import RuntimeLock; "
            "RuntimeLock.acquire(sys.argv[1]); os._exit(0)",
            str(tmp_path),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert child.returncode == 0
    assert child.stderr == ""

    lock = RuntimeLock.acquire(tmp_path)
    lock.release()


def test_same_process_leases_join_until_last_release(tmp_path: Path):
    first = RuntimeLock.acquire(tmp_path)
    second = RuntimeLock.acquire(tmp_path)
    first.release()

    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).parents[2] / "src")
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from wren.core.runtime_lock import RuntimeLock; "
            "RuntimeLock.acquire(sys.argv[1])",
            str(tmp_path),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert child.returncode != 0

    second.release()
    third = RuntimeLock.acquire(tmp_path)
    third.release()


def test_release_is_idempotent(tmp_path: Path):
    lock = RuntimeLock.acquire(tmp_path)
    lock.release()
    lock.release()
