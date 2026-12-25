"""Isolated, ordered, concurrent conversation turns."""

from __future__ import annotations

import hashlib
import threading

import pytest

from wren.core.conversation import ConversationBusy, ConversationError, ConversationManager


def _principal(index: int = 1) -> str:
    return hashlib.sha256(f"principal:{index}".encode()).hexdigest()


def _echo(request: dict) -> str:
    return f"echo: {request['text']}"


def test_turn_reserves_identity_sequence_and_returns_bounded_history():
    manager = ConversationManager(_echo)

    result = manager.converse(principal_id=_principal(), text="  hello  ", source="mcp")

    assert len(result["session_id"]) == 32
    assert len(result["turn_id"]) == 32
    assert result["sequence"] == 1
    assert result["text"] == "echo: hello"
    assert result["requires_confirm"] is False
    assert [turn["role"] for turn in result["history"]] == ["user", "assistant"]
    assert result["history"][0]["content"] == "hello"
    assert result["history"][1]["content"] == "echo: hello"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"principal_id": "not-a-principal", "text": "hello"},
        {"principal_id": _principal(), "text": "   "},
        {"principal_id": _principal(), "text": "hello", "source": "unknown"},
        {"principal_id": _principal(), "text": "hello", "speak": "yes"},
        {"principal_id": _principal(), "text": "hello", "session_id": ""},
    ],
)
def test_turn_rejects_invalid_boundary_inputs(kwargs):
    manager = ConversationManager(_echo)

    with pytest.raises(ConversationError):
        manager.converse(**kwargs)


def test_principal_and_session_history_are_isolated_even_with_same_session_id():
    manager = ConversationManager(
        lambda request: f"{request['principal_id'][:8]}: {request['session_id']}"
    )

    first = manager.converse(
        principal_id=_principal(1), session_id="shared", text="one", source="orb"
    )
    second = manager.converse(
        principal_id=_principal(2), session_id="shared", text="two", source="stdio"
    )

    assert first["text"] != second["text"]
    assert len(manager.history(principal_id=_principal(1), session_id="shared")) == 2
    assert len(manager.history(principal_id=_principal(2), session_id="shared")) == 2
    assert manager.history(principal_id=_principal(3), session_id="shared") == []
    assert manager.clear(principal_id=_principal(1), session_id="shared") == 2
    assert len(manager.history(principal_id=_principal(2), session_id="shared")) == 2


def test_history_is_bounded_and_sequence_remains_monotonic():
    manager = ConversationManager(_echo, history_limit=4)

    results = [
        manager.converse(principal_id=_principal(), session_id="s", text=str(index))
        for index in range(3)
    ]

    assert [result["sequence"] for result in results] == [1, 2, 3]
    history = manager.history(principal_id=_principal(), session_id="s")
    assert len(history) == 4
    assert [turn["content"] for turn in history] == ["1", "echo: 1", "2", "echo: 2"]


def test_ttl_excludes_stale_prompt_history_without_deleting_owned_history():
    now = [100.0]
    seen = []

    def generate(request):
        seen.append(request["history"])
        return "reply"

    manager = ConversationManager(generate, clock=lambda: now[0], ttl_s=10)
    manager.converse(principal_id=_principal(), session_id="s", text="old")
    now[0] = 111.0
    manager.converse(principal_id=_principal(), session_id="s", text="new")

    assert seen[0] == []
    assert seen[1] == []
    history = manager.history(principal_id=_principal(), session_id="s")
    assert len(history) == 4
    assert history[0]["content"] == "old"


def test_same_session_second_turn_fails_immediately_with_active_turn():
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def generate(request):
        calls.append(request["turn_id"])
        entered.set()
        assert release.wait(timeout=2)
        return "first reply"

    manager = ConversationManager(generate)
    result = []
    errors = []

    def run():
        try:
            result.append(
                manager.converse(principal_id=_principal(), session_id="s", text="first")
            )
        except Exception as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert entered.wait(timeout=2)
        with pytest.raises(ConversationBusy) as caught:
            manager.converse(principal_id=_principal(), session_id="s", text="second")
        assert caught.value.code == "conversation_busy"
        assert caught.value.session_id == "s"
        assert caught.value.active_turn_id == calls[0]
        assert caught.value.to_dict() == {
            "code": "conversation_busy",
            "session_id": "s",
            "active_turn_id": calls[0],
        }
    finally:
        release.set()
        thread.join(timeout=2)

    assert not thread.is_alive()
    assert errors == []
    assert result[0]["text"] == "first reply"
    assert len(calls) == 1


def test_distinct_sessions_generate_concurrently_without_holding_state_lock():
    both_entered = threading.Barrier(3)
    release = threading.Event()
    results = []
    errors = []
    results_lock = threading.Lock()

    def generate(request):
        both_entered.wait(timeout=2)
        assert release.wait(timeout=2)
        return f"reply: {request['session_id']}"

    manager = ConversationManager(generate)

    def run(session_id):
        try:
            value = manager.converse(
                principal_id=_principal(), session_id=session_id, text="hello"
            )
            with results_lock:
                results.append(value)
        except Exception as exc:  # pragma: no cover - asserted below
            with results_lock:
                errors.append(exc)

    threads = [threading.Thread(target=run, args=(name,)) for name in ("a", "b")]
    for thread in threads:
        thread.start()
    try:
        both_entered.wait(timeout=2)
        assert manager.history(principal_id=_principal(), session_id="a") == []
    finally:
        release.set()
        for thread in threads:
            thread.join(timeout=2)

    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert {result["text"] for result in results} == {"reply: a", "reply: b"}


def test_generation_failure_releases_reservation_and_leaves_no_phantom_reply():
    calls = []

    def generate(request):
        calls.append(request["text"])
        if len(calls) == 1:
            raise RuntimeError("generation failed")
        return "recovered"

    manager = ConversationManager(generate)

    with pytest.raises(RuntimeError, match="generation failed"):
        manager.converse(principal_id=_principal(), session_id="s", text="first")
    assert manager.history(principal_id=_principal(), session_id="s") == []

    result = manager.converse(principal_id=_principal(), session_id="s", text="second")

    assert result["sequence"] == 2
    assert result["text"] == "recovered"
    assert [turn["content"] for turn in result["history"]] == ["second", "recovered"]


def test_empty_generation_is_a_failed_turn_not_an_assistant_history_entry():
    manager = ConversationManager(lambda request: "   ")

    with pytest.raises(ConversationError, match="non-empty"):
        manager.converse(principal_id=_principal(), session_id="s", text="hello")
    assert manager.history(principal_id=_principal(), session_id="s") == []


def test_generation_receives_copied_context_history_and_attachments():
    context = {"nested": {"value": "original"}}
    attachments = [{"name": "note.txt", "mime_type": "text/plain", "text": "attachment"}]

    def generate(request):
        request["context"]["nested"]["value"] = "changed by generator"
        request["history"].clear()
        request["attachments"][0]["text"] = "changed by generator"
        return {"text": "reply", "requires_confirm": True}

    manager = ConversationManager(generate)
    result = manager.converse(
        principal_id=_principal(),
        session_id="s",
        text="hello",
        attachments=attachments,
        context=context,
    )

    assert context == {"nested": {"value": "original"}}
    assert attachments[0]["text"] == "attachment"
    assert result["requires_confirm"] is True
    assert [turn["content"] for turn in result["history"]] == ["hello", "reply"]
    context["nested"]["value"] = "changed by caller"
    result["history"][0]["content"] = "changed by caller"
    stored = manager.history(principal_id=_principal(), session_id="s")
    assert stored[0]["content"] == "hello"


def test_attachments_enforce_count_and_utf8_byte_bounds():
    manager = ConversationManager(_echo)
    principal = _principal()
    exact = "x" * 65_536
    accepted = manager.converse(
        principal_id=principal,
        text="hello",
        attachments=[
            {"name": f"{index}.txt", "text": exact} for index in range(4)
        ],
    )
    assert accepted["text"] == "echo: hello"

    invalid = [
        [{"text": "x"} for _ in range(5)],
        [{"text": "x" * 65_537}],
        [{"text": "x" * 65_536} for _ in range(4)] + [{"text": "x"}],
        [{"text": "é" * 32_769}],
        [{"name": "../secret.txt", "text": "x"}],
        [{"text": "x", "path": "/etc/passwd"}],
        [{"name": "note.txt"}],
    ]
    for attachments in invalid:
        with pytest.raises(ConversationError):
            manager.converse(principal_id=principal, text="hello", attachments=attachments)
