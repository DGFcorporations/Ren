import fcntl
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO


class RuntimeLockUnavailable(RuntimeError):
    pass


@dataclass
class _LockEntry:
    path: Path
    handle: BinaryIO
    users: int


class RuntimeLock:
    _guard = threading.Lock()
    _entries: dict[Path, _LockEntry] = {}

    def __init__(self, directory: str | os.PathLike[str], entry: _LockEntry):
        self.directory = Path(directory).expanduser().resolve()
        self._entry = entry
        self._released = False

    @classmethod
    def acquire(cls, directory: str | os.PathLike[str]) -> "RuntimeLock":
        root = Path(directory).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        path = root / "wren-runtime.lock"
        with cls._guard:
            existing = cls._entries.get(path)
            if existing is not None:
                existing.users += 1
                return cls(root, existing)

            descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            handle = os.fdopen(descriptor, "a+b")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                handle.close()
                raise RuntimeLockUnavailable(f"another Wren process holds {path}") from exc
            entry = _LockEntry(path=path, handle=handle, users=1)
            cls._entries[path] = entry
            return cls(root, entry)

    @property
    def path(self) -> Path:
        return self._entry.path

    def release(self) -> None:
        with self._guard:
            if self._released:
                return
            self._released = True
            self._entry.users -= 1
            if self._entry.users:
                return
            fcntl.flock(self._entry.handle.fileno(), fcntl.LOCK_UN)
            self._entry.handle.close()
            self._entries.pop(self._entry.path, None)

    def __enter__(self) -> "RuntimeLock":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.release()
