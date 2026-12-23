"""Tests for S8 opt-in static talk/brainstorm persona isolation (JPAF concept)."""

from __future__ import annotations

import json
from unittest.mock import patch

from wren.llm.elevate import PromptElevator


def _capture_elevate_system_prompt(elevator: PromptElevator, **kwargs) -> str:
    captured: list[str] = []

    def fake_chat(payload: dict) -> str:
        captured.append(payload["messages"][0]["content"])
        return "ok"

    with patch.object(elevator, "_chat_completion", side_effect=fake_chat):
        elevator.elevate(**kwargs)
    assert len(captured) == 1
    return captured[0]


def _capture_converse_system_prompt(elevator: PromptElevator, text: str) -> str:
    captured: list[str] = []

    def fake_chat(payload: dict) -> str:
        captured.append(payload["messages"][0]["content"])
        return "ok"

    with patch.object(elevator, "_chat_completion", side_effect=fake_chat):
        elevator.converse(text)
    assert len(captured) == 1
    return captured[0]


def test_agent_revise_and_elevate_prompts_byte_identical_with_persona_on_vs_off(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    elevator = PromptElevator()

    # Persona OFF (no file)
    agent_off = _capture_elevate_system_prompt(elevator, raw_text="deploy app", mode="agent")
    revise_off = _capture_elevate_system_prompt(
        elevator,
        raw_text="fix",
        current_draft_text="draft v1",
        instruction="tighten wording",
        mode="elevate",
    )
    elevate_off = _capture_elevate_system_prompt(elevator, raw_text="um deploy app", mode="elevate")
    brainstorm_off = _capture_elevate_system_prompt(elevator, raw_text="idea", mode="brainstorm")
    talk_off = _capture_converse_system_prompt(elevator, "hello")

    # Persona ON
    persona_file = tmp_path / "wren" / "persona.json"
    persona_file.parent.mkdir(parents=True, exist_ok=True)
    persona_file.write_text(
        json.dumps(
            {
                "enabled": True,
                "name": "Warm Analyst",
                "tone": "Direct, calm, dry humor. Avoid filler.",
            }
        ),
        encoding="utf-8",
    )

    agent_on = _capture_elevate_system_prompt(elevator, raw_text="deploy app", mode="agent")
    revise_on = _capture_elevate_system_prompt(
        elevator,
        raw_text="fix",
        current_draft_text="draft v1",
        instruction="tighten wording",
        mode="elevate",
    )
    elevate_on = _capture_elevate_system_prompt(elevator, raw_text="um deploy app", mode="elevate")
    brainstorm_on = _capture_elevate_system_prompt(elevator, raw_text="idea", mode="brainstorm")
    talk_on = _capture_converse_system_prompt(elevator, "hello")

    # HARD INVARIANT: agent, revise, and elevate are byte-identical
    assert agent_on == agent_off
    assert revise_on == revise_off
    assert elevate_on == elevate_off

    # Talk and brainstorm DO receive static tone profile
    assert "Direct, calm, dry humor. Avoid filler." in brainstorm_on
    assert "Direct, calm, dry humor. Avoid filler." not in brainstorm_off
    assert "Direct, calm, dry humor. Avoid filler." in talk_on
    assert "Direct, calm, dry humor. Avoid filler." not in talk_off


def test_disabled_invalid_or_oversized_persona_fails_closed_to_empty(tmp_path, monkeypatch):
    from wren.llm.elevate import load_talk_persona_clause

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    persona_file = tmp_path / "wren" / "persona.json"
    persona_file.parent.mkdir(parents=True, exist_ok=True)

    # Disabled
    persona_file.write_text(
        json.dumps({"enabled": False, "tone": "SHOULD_NOT_APPEAR"}),
        encoding="utf-8",
    )
    assert load_talk_persona_clause() == ""

    # Corrupted JSON
    persona_file.write_text("{not valid json", encoding="utf-8")
    assert load_talk_persona_clause() == ""

    # Empty tone
    persona_file.write_text(json.dumps({"enabled": True, "tone": "   "}), encoding="utf-8")
    assert load_talk_persona_clause() == ""

    # Oversized tone truncated safely to 400 chars
    long_tone = "A" * 1000
    persona_file.write_text(
        json.dumps({"enabled": True, "tone": long_tone}),
        encoding="utf-8",
    )
    clause = load_talk_persona_clause()
    assert "A" * 400 in clause
    assert "A" * 401 not in clause
