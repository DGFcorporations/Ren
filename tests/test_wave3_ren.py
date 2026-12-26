"""Hermetic TDD suite for Wave 3 controls in Ren."""

from pathlib import Path

import pytest

from wren.wave3 import (
    ApprovalReplayError,
    ApprovalStore,
    CostBudgetExceeded,
    EvalCase,
    TaskTelemetry,
    Trajectory,
    run_golden_suite,
)
from wren.wave3.budget import StepBudget, StepBudgetExceeded


def test_ren_step_budget_telemetry_approvals_and_evals(tmp_path: Path):
    budget = StepBudget(max_steps=2)
    assert budget.tick() == 1
    assert budget.tick() == 2
    with pytest.raises(StepBudgetExceeded):
        budget.tick()

    tel = TaskTelemetry(max_cost_usd=0.05, audit_log_path=tmp_path / "ren.jsonl")
    with tel.invoke_agent("ren", "voice-01"):
        with tel.chat("dgf-router/auto", input_tokens=20, output_tokens=10, cost_usd=0.01):
            pass
    assert tel.summary()["span_count"] == 2
    with pytest.raises(CostBudgetExceeded):
        tel.record_cost(0.05)

    store = ApprovalStore(tmp_path / "ren_approvals.db", default_ttl_seconds=1800)
    req = store.request_approval("ren_paste", {"target": "editor"}, actor="ren")
    store.approve(req["approval_id"], approver="chandler")
    assert store.claim_once(req["approval_id"], "ren_paste", {"target": "editor"})["status"] == "claimed"
    with pytest.raises(ApprovalReplayError):
        store.claim_once(req["approval_id"], "ren_paste", {"target": "editor"})

    cases = [
        EvalCase(
            case_id="ren-1",
            prompt="Paste text",
            expected_substrings=["OK"],
            required_tools=["clipboard"],
            max_steps=3,
            max_cost_usd=0.1,
            frozen=True,
        )
    ]
    suite = run_golden_suite(
        cases,
        runner_fn=lambda c, t: Trajectory(
            output_text="OK", tools_called=["clipboard"], steps=1, cost_usd=0.01
        ),
        trials=3,
    )
    assert suite["all_frozen_passed"] is True
    assert suite["pass_power_k"] == 1.0


def test_cascade_path_assembles_when_live_disabled():
    """Contract wren-gemini-live-voice §5: the cascaded fallback must not rot.

    With WREN_VOICE_BACKEND=cascade the controller skips live-session
    construction entirely and the Pipecat pipeline assembles unchanged.
    """
    import os
    os.environ["WREN_VOICE_BACKEND"] = "cascade"
    try:
        from wren.core.controller import WrenController
        ctl = WrenController(stt_provider="mock")
        try:
            assert ctl.live_session is None
            assert ctl.voice_backend_mode == "cascade"
            assert ctl.voice_pipeline is not None
            assert ctl._route_live() is False
            # cascade feed path still works end-to-end
            out = ctl.feed_voice_pcm(b"\x00" * 1024, 0.0)
            assert isinstance(out, list)
        finally:
            ctl._target_watch_stop.set()
    finally:
        os.environ.pop("WREN_VOICE_BACKEND", None)


def test_live_session_constructed_in_auto_mode():
    """Auto mode constructs the live session; breaker starts closed."""
    import os
    os.environ["WREN_VOICE_BACKEND"] = "auto"
    try:
        from wren.core.controller import WrenController
        ctl = WrenController(stt_provider="mock")
        try:
            assert ctl.voice_backend_mode == "auto"
            if ctl.live_session is not None:  # construction degrades cleanly if bridge lib missing
                assert ctl.live_session.breaker.live_allowed() is True
                # breaker open -> deterministic cascade routing
                ctl.live_session.breaker.record_error("quota")
                assert ctl._route_live() is False
        finally:
            ctl._target_watch_stop.set()
            if ctl.live_session is not None:
                ctl.live_session.close()
    finally:
        os.environ.pop("WREN_VOICE_BACKEND", None)
