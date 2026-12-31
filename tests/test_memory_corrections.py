"""Slice 6 memory plane: correction taxonomy, re-parse loop, metrics, privacy."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from wren.core.controller import WrenController
from wren.memory.corrections import (
    CAUSE_CLASSES,
    apply_memory_corrections,
    capture_correction,
    classify_correction,
    normalize_cause,
    pre_action_confidence,
    reparse_with_correction,
    weekly_recall_rate,
)
from wren.memory.store import MemoryStore


def _store(tmp_path) -> MemoryStore:
    return MemoryStore(str(tmp_path / "memory.db"))


def test_taxonomy_classifies_and_rejects_unknown_causes(tmp_path):
    assert normalize_cause("domain_term") == "domain-term"
    with pytest.raises(ValueError):
        normalize_cause("guess")

    assert classify_correction("to", "too") == "homophone"
    assert classify_correction("jason", "Jason") == "name"
    assert classify_correction("five", "5") == "number"
    assert classify_correction("torch", "/tmp/torch") == "domain-term"
    assert normalize_cause(classify_correction("alpha beta", "omega delta")) in CAUSE_CLASSES

    store = _store(tmp_path)
    row = capture_correction(store, "deering", "Dearing", cause="name")
    assert row["heard"] == "deering"
    assert row["cause"] == "name"
    rows = store.corrections()
    assert len(rows) == 1 and rows[0]["intended"] == "Dearing"

    edited = store.update_correction(row["id"], intended="Dering", cause="cadence")
    assert edited["intended"] == "Dering" and edited["cause"] == "cadence"
    assert store.remove_correction(row["id"]) is True
    assert store.corrections() == []


def test_correction_applies_at_parse_time_and_reparse_records_outcome(tmp_path):
    store = _store(tmp_path)
    row = capture_correction(store, "deering", "Dearing")

    corrected = apply_memory_corrections(store, "Send deering the note")
    assert corrected == "Send Dearing the note"
    assert store.lookup_correction("deering")["use_count"] == 1

    result = reparse_with_correction(store, "deering report", lambda text: text.upper())
    assert result["changed"] is True
    assert result["text"] == "Dearing report"
    assert result["parsed"] == "DEARING REPORT"
    assert result["outcome"] == "ok"

    def fails(_text: str):
        raise RuntimeError("parse failed")

    failed = reparse_with_correction(store, "deering report", fails)
    assert failed["parsed"] is None
    assert failed["outcome"] == "failed:RuntimeError"

    events = store._conn.execute(
        "SELECT kind, outcome FROM correction_events ORDER BY id"
    ).fetchall()
    assert [e["kind"] for e in events].count("reparse") == 2
    assert any(e["outcome"] == "failed:RuntimeError" for e in events)
    assert row["id"] > 0


def test_credentials_are_rejected_before_persistence(tmp_path):
    store = _store(tmp_path)
    for bad in ("sk-abcdefgh12345678", "Bearer abc123xyz", "api_key=supersecret"):
        with pytest.raises(ValueError):
            capture_correction(store, "secret", bad)
        with pytest.raises(ValueError):
            store.add_correction("token", bad, cause="homophone")
    assert store.corrections() == []
    assert store.correction_table() == {}
    raw = open(store.path, encoding="utf-8", errors="ignore").read()
    assert "sk-abcdefgh12345678" not in raw
    assert "supersecret" not in raw


def test_weekly_correction_recall_metric_improves_without_new_captures(tmp_path):
    store = _store(tmp_path)
    base = 1_000_000.0
    row = store.add_correction("deering", "Dearing", "name", now=base)
    store.record_correction_event(row["id"], "applied", outcome="deering", now=base + 100)

    early = weekly_recall_rate(store, now=base + 200)
    assert early["captured"] == 1 and early["applied"] == 1
    assert early["recall_rate"] == 0.5

    later = base + 8 * 86400
    store.record_correction_event(row["id"], "applied", outcome="deering", now=later - 100)
    store.record_correction_event(row["id"], "applied", outcome="deering", now=later - 50)
    improved = weekly_recall_rate(store, now=later)
    assert improved["captured"] == 0 and improved["applied"] == 2
    assert improved["recall_rate"] == 1.0


def test_owner_memory_is_private_and_legacy_glossary_migrates(tmp_path):
    db = str(tmp_path / "memory.db")
    store = MemoryStore(db)
    capture_correction(store, "deering", "Dearing", owner="owner-a")
    assert store.corrections(owner="owner-b") == []
    assert "deering" not in store.correction_table(owner="owner-b")

    store.remember("spell:rin", "Ren", tags="correction")
    store2 = MemoryStore(db)
    migrated = store2.lookup_correction("rin")
    assert migrated is not None and migrated["intended"] == "Ren"
    assert store2.correction_table()["rin"] == "Ren"


def test_pre_action_confidence_fails_closed_on_unknown_critical_terms(tmp_path):
    store = _store(tmp_path)
    capture_correction(store, "bob", "Bob")

    safe = pre_action_confidence(store, "message Bob")
    assert safe["needs_confirmation"] is False

    risky = pre_action_confidence(store, "send 500 to Alice in /tmp/report.md")
    assert risky["needs_confirmation"] is True
    assert "Alice" in risky["unknown"]
    assert "500" in risky["unknown"]
    assert "/tmp/report.md" in risky["unknown"]
    assert risky["min_confidence"] == 0.0


def test_controller_captures_correction_and_applies_it_to_dictation(tmp_path, monkeypatch):
    monkeypatch.setenv("WREN_MEMORY_DB", str(tmp_path / "mem.db"))
    monkeypatch.setenv("WREN_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    controller = WrenController(stt_provider="mock")
    controller.last_transcript = "deering"

    reply = controller.converse("no, I said Dearing", source="voice")
    assert "Dearing" in reply
    row = controller.memory.lookup_correction("deering")
    assert row is not None and row["intended"] == "Dearing"

    monkeypatch.setattr(
        controller.elevator,
        "elevate",
        lambda *a, **k: SimpleNamespace(
            elevated_text="send Dearing the note",
            diff="",
            intent_preserved=True,
            model="mock",
        ),
    )
    draft = controller.accept_dictation("send deering the note", source="android")
    assert "Dearing" in draft.text


def test_no_i_said_stores_word_level_correction_from_multi_word_transcript(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("WREN_MEMORY_DB", str(tmp_path / "mem.db"))
    monkeypatch.setenv("WREN_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    controller = WrenController(stt_provider="mock")
    controller.last_transcript = "send deering the note to bob"

    reply = controller.converse("no, I said Dearing", source="voice")
    assert 'use "Dearing" instead of "deering"' in reply
    assert controller.last_transcript == "send Dearing the note to bob"

    rows = controller.memory.corrections()
    assert len(rows) == 1
    assert rows[0]["heard"] == "deering"
    assert rows[0]["intended"] == "Dearing"
    assert controller.memory.lookup_correction("send deering the note to bob") is None
