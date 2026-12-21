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
