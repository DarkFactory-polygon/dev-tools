"""Soft budget (DF-024 D6, owner decision 2026-12-06).

Crossing the budget warns and, on a terminal, asks whether to stop; the
default answer is to continue. Without a terminal it warns, continues and the
report records the overrun. The budget never stops a run by itself.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass, field

Ask = Callable[[str], str | None]  # prompt -> answer; None = no terminal


def terminal_ask(prompt: str) -> str | None:
    if not sys.stdin.isatty():
        return None
    try:
        return input(prompt)
    except EOFError:
        return None


@dataclass
class SoftBudget:
    limit_usd: float | None
    ask: Ask = terminal_ask
    spent_usd: float = 0.0
    unpriced_calls: int = 0
    overrun: bool = False
    stopped_by: str | None = None
    warnings: list[str] = field(default_factory=list)

    def add(self, cost: float | None) -> bool:
        """Count one call; return False only when the human chose to stop."""
        if cost is None:
            self.unpriced_calls += 1
        else:
            self.spent_usd += cost
        if self.limit_usd is None or self.spent_usd <= self.limit_usd:
            return True
        first = not self.overrun
        self.overrun = True
        if not first:
            return True
        msg = f"Budget {self.limit_usd:.2f} USD exceeded (spent {self.spent_usd:.2f})."
        self.warnings.append(msg)
        print(f"df-eval: {msg}", file=sys.stderr)
        answer = self.ask(f"{msg} Stop now? [y/N] ")
        if answer is not None and answer.strip().lower() in ("y", "yes"):
            self.stopped_by = "human"
            return False
        if answer is None:
            print(
                "df-eval: no terminal; continuing, the overrun is recorded",
                file=sys.stderr,
            )
        return True

    def record(self) -> dict[str, object]:
        return {
            "budget_usd": self.limit_usd,
            "spent_usd": round(self.spent_usd, 6),
            "unpriced_calls": self.unpriced_calls,
            "overrun": self.overrun,
            "stopped_by": self.stopped_by,
        }
