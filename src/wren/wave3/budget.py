"""Hard step-budget enforcement for Ren."""

from __future__ import annotations


class StepBudgetExceeded(RuntimeError):
    """Raised when Ren's execution loop exceeds its hard step budget."""


class StepBudget:
    def __init__(self, max_steps: int = 25) -> None:
        if max_steps < 1:
            raise ValueError("max_steps must be >= 1")
        self.max_steps = int(max_steps)
        self.steps_used = 0

    def tick(self) -> int:
        if self.steps_used >= self.max_steps:
            raise StepBudgetExceeded(f"Step budget exhausted ({self.steps_used}/{self.max_steps})")
        self.steps_used += 1
        return self.steps_used
