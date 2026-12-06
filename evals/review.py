"""The `review` suite: delegated to steward's `review-eval` (spec §4.1).

df-eval runs `review-eval run` one case at a time into the same `--out`
(review-eval tops up a run directory and keeps it one run), so the soft budget
can be checked between cases. Cost comes from review-eval's own usage
sidecars: a result without a numeric `total_cost_usd` is an unpriced call, never
a zero.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from evals.budget import SoftBudget
from evals.variant import Variant

Exec = Callable[[list[str]], int]
TOOL = "review-eval"


class SuiteError(Exception):
    """Configuration problem: exit code 2."""


def _exec(argv: list[str]) -> int:
    try:
        return subprocess.run(argv, check=False).returncode
    except OSError as exc:
        raise SuiteError(
            f"{argv[0]}: {exc}; run df-eval with `uv run --group governance`"
        ) from exc


def case_ids(corpus: Path) -> list[str]:
    if not corpus.is_dir():
        raise SuiteError(f"corpus {corpus}: not a directory")
    return sorted(p.stem for p in corpus.glob("*.yaml"))


@dataclass
class ReviewRun:
    exit_code: int
    cases_run: list[str]


def _cost(result: Path) -> float | None:
    try:
        data = json.loads(result.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    usage = data.get("usage_path") if isinstance(data, dict) else None
    if not usage:
        return None
    path = Path(usage)
    if not path.is_absolute():
        path = result.parent / path
    try:
        cost = json.loads(path.read_text(encoding="utf-8")).get("total_cost_usd")
    except (OSError, ValueError, AttributeError):
        return None
    if isinstance(cost, bool) or not isinstance(cost, int | float):
        return None
    return float(cost)


def run(
    *,
    corpus: Path,
    cache: Path | None,
    steward_root: Path | None,
    variant: Variant,
    repeat: int,
    out: Path,
    cases: Sequence[str] | None,
    budget: SoftBudget,
    execute: Exec = _exec,
) -> ReviewRun:
    known = case_ids(corpus)
    chosen = list(cases) if cases else known
    unknown = sorted(set(chosen) - set(known))
    if unknown:
        raise SuiteError(f"unknown cases: {', '.join(unknown)}")
    base = [TOOL, "run", "--corpus", str(corpus), "--variant", variant.label]
    base += ["--out", str(out), "--repetitions", str(repeat)]
    if cache:
        base += ["--cache", str(cache)]
    if steward_root:
        base += ["--steward-root", str(steward_root)]
    worst = 0
    done: list[str] = []
    for case in chosen:
        code = execute([*base, "--cases", case])
        if code >= 2:
            return ReviewRun(code, done)
        worst = max(worst, code)
        done.append(case)
        go_on = True
        for result in sorted((out / "cases" / case).glob("*/*/result.json")):
            go_on = budget.add(_cost(result)) and go_on
        if not go_on:
            break
    metrics = [TOOL, "metrics", str(out), "--corpus", str(corpus)]
    if cache:
        metrics += ["--cache", str(cache)]
    worst = max(worst, execute(metrics))
    return ReviewRun(worst, done)


def compare(
    a: Path, b: Path, *, corpus: Path, cache: Path | None, execute: Exec = _exec
) -> int:
    argv = [TOOL, "compare", str(a), str(b), "--corpus", str(corpus)]
    if cache:
        argv += ["--cache", str(cache)]
    return execute(argv)
