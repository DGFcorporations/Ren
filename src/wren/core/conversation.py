"""Principal-isolated conversation ordering and bounded prompt history."""

from __future__ import annotations

import copy
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

_SOURCES = {"orb", "voice", "mcp", "live", "stdio"}
_MAX_ATTACHMENTS = 4
_MAX_ATTACHMENT_BYTES = 65_536
_MAX_TOTAL_ATTACHMENT_BYTES = 262_144
_ATTACHMENT_FIELDS = {"name", "mime_type", "size_bytes", "text"}


class ConversationError(ValueError):
    pass


class ConversationBusy(ConversationError):
    def __init__(self, session_id: str, active_turn_id: str):
        super().__init__("conversation session is busy")
        self.code = "conversation_busy"
        self.session_id = session_id
        self.active_turn_id = active_turn_id

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "session_id": self.session_id,
            "active_turn_id": self.active_turn_id,
        }


@dataclass
class _Session:
    history: list[dict] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)
    next_sequence: int = 1
    active_turn_id: str | None = None


def _principal_id(value: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(char not in "0123456789abcdef" for char in value)
    ):
        raise ConversationError("invalid principal_id")
    return value


def _session_id(value: str | None) -> str:
    if value is None:
        return uuid.uuid4().hex
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise ConversationError("invalid session_id")
    return value.strip()


def _attachment_name(value: Any) -> str:
    if not isinstance(value, str):
        raise ConversationError("attachment name is required")
    name = value.strip()
    if (
        not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or len(name.encode("utf-8")) > 255
    ):
        raise ConversationError("invalid attachment name")
    return name


def _attachments(value: list[dict] | None) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > _MAX_ATTACHMENTS:
        raise ConversationError("at most four attachments are allowed")
    total = 0
    normalized = []
    for item in value:
        if not isinstance(item, dict) or set(item) - _ATTACHMENT_FIELDS:
            raise ConversationError("invalid attachment metadata")
        name = _attachment_name(item.get("name"))
        text = item.get("text")
        if not isinstance(text, str):
            raise ConversationError("attachment text is required")
        try:
            size = len(text.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise ConversationError("attachment text must be valid UTF-8") from exc
        if size > _MAX_ATTACHMENT_BYTES:
            raise ConversationError("attachment exceeds 64 KiB")
        total += size
        if total > _MAX_TOTAL_ATTACHMENT_BYTES:
            raise ConversationError("attachments exceed 256 KiB total")
        mime_type = item.get("mime_type", "text/plain")
        if (
            not isinstance(mime_type, str)
            or not mime_type.strip()
            or len(mime_type) > 255
            or any(ord(char) < 32 for char in mime_type)
        ):
            raise ConversationError("invalid attachment mime_type")
        if "size_bytes" in item and item["size_bytes"] != size:
            raise ConversationError("attachment size mismatch")
        normalized.append({
            "name": name,
            "mime_type": mime_type.strip(),
            "size_bytes": size,
            "text": text,
        })
    return normalized


def _reply(value: Any) -> tuple[str, bool]:
    if isinstance(value, str):
        text = value.strip()
        requires_confirm = False
    elif isinstance(value, dict):
        text = value.get("text")
        if not isinstance(text, str):
            raise ConversationError("generator reply text is required")
        text = text.strip()
        requires_confirm = value.get("requires_confirm", False)
        if not isinstance(requires_confirm, bool):
            raise ConversationError("requires_confirm must be boolean")
    else:
        raise ConversationError("generator must return text or a reply object")
    if not text:
        raise ConversationError("generator reply must be non-empty")
    return text, requires_confirm


class ConversationManager:
    def __init__(
        self,
        generator: Callable[[dict], str | dict],
        *,
        clock: Callable[[], float] = time.time,
        ttl_s: float = 900.0,
        history_limit: int = 20,
    ):
        if not callable(generator):
            raise ConversationError("generator is required")
        if ttl_s < 0:
            raise ConversationError("ttl_s cannot be negative")
        if isinstance(history_limit, bool) or not isinstance(history_limit, int) or history_limit < 1:
            raise ConversationError("history_limit must be positive")
        self._generator = generator
        self._clock = clock
        self._ttl_s = float(ttl_s)
        self._history_limit = history_limit
        self._sessions: dict[tuple[str, str], _Session] = {}
        self._lock = threading.RLock()

    def converse(
        self,
        principal_id: str,
        text: str,
        *,
        session_id: str | None = None,
        source: str = "orb",
        speak: bool = False,
        attachments: list[dict] | None = None,
        context: dict | None = None,
    ) -> dict:
        principal_id = _principal_id(principal_id)
        session_id = _session_id(session_id)
        if not isinstance(text, str) or not text.strip():
            raise ConversationError("conversation text must be non-empty")
        if source not in _SOURCES:
            raise ConversationError("invalid conversation source")
        if not isinstance(speak, bool):
            raise ConversationError("speak must be boolean")
        normalized_attachments = _attachments(attachments)
        if context is None:
            generation_context = {}
        elif isinstance(context, dict):
            try:
                generation_context = copy.deepcopy(context)
            except Exception as exc:
                raise ConversationError("conversation context cannot be copied") from exc
        else:
            raise ConversationError("conversation context must be an object")
        prompt = text.strip()
        key = (principal_id, session_id)
        with self._lock:
            state = self._sessions.setdefault(key, _Session())
            if state.active_turn_id is not None:
                raise ConversationBusy(session_id, state.active_turn_id)
            sequence = state.next_sequence
            state.next_sequence += 1
            turn_id = uuid.uuid4().hex
            state.active_turn_id = turn_id
            now = self._clock()
            history = copy.deepcopy([
                turn for turn in state.history
                if now - float(turn["at"]) < self._ttl_s
            ])
            request = {
                "turn_id": turn_id,
                "sequence": sequence,
                "principal_id": principal_id,
                "session_id": session_id,
                "text": prompt,
                "source": source,
                "speak": speak,
                "attachments": copy.deepcopy(normalized_attachments),
                "context": generation_context,
                "history": history,
            }
        try:
            reply, requires_confirm = _reply(self._generator(request))
            with self._lock:
                if state.active_turn_id != turn_id:
                    raise ConversationError("conversation reservation was lost")
                state.history.extend([
                    {
                        "turn_id": turn_id,
                        "sequence": sequence,
                        "role": "user",
                        "content": prompt,
                        "at": now,
                        "src": source,
                    },
                    {
                        "turn_id": turn_id,
                        "sequence": sequence,
                        "role": "assistant",
                        "content": reply,
                        "at": self._clock(),
                        "src": source,
                    },
                ])
                del state.history[:-self._history_limit]
                state.active_turn_id = None
                return {
                    "turn_id": turn_id,
                    "sequence": sequence,
                    "session_id": session_id,
                    "text": reply,
                    "requires_confirm": requires_confirm,
                    "history": copy.deepcopy(state.history),
                }
        except BaseException as exc:
            with self._lock:
                if state.active_turn_id == turn_id:
                    state.active_turn_id = None
                    state.failures.append({
                        "turn_id": turn_id,
                        "sequence": sequence,
                        "error": str(exc)[:2000],
                        "at": self._clock(),
                    })
                    del state.failures[:-self._history_limit]
            raise

    def history(
        self,
        principal_id: str,
        session_id: str,
        limit: int | None = None,
    ) -> list[dict]:
        principal_id = _principal_id(principal_id)
        session_id = _session_id(session_id)
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit < 0
        ):
            raise ConversationError("history limit must be non-negative")
        with self._lock:
            state = self._sessions.get((principal_id, session_id))
            if state is None:
                return []
            turns = state.history if limit is None else state.history[-limit:] if limit else []
            return copy.deepcopy(turns)

    def failures(self, principal_id: str, session_id: str) -> list[dict]:
        principal_id = _principal_id(principal_id)
        session_id = _session_id(session_id)
        with self._lock:
            state = self._sessions.get((principal_id, session_id))
            return copy.deepcopy(state.failures) if state is not None else []

    def clear(self, principal_id: str, session_id: str) -> int:
        principal_id = _principal_id(principal_id)
        session_id = _session_id(session_id)
        with self._lock:
            state = self._sessions.get((principal_id, session_id))
            if state is None:
                return 0
            count = len(state.history)
            state.history.clear()
            return count
