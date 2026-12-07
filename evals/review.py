"""The `review` suite: delegated to steward's `review-eval` (spec §4.1).

df-eval runs ONE `review-eval run` over every chosen case: review-eval's
`run.json` declares the case set of its first call, and a later top-up with a
case outside it is refused, so one-call-per-case into the same `--out` cannot
work (live acceptance 2026-12-06). The soft budget is still checked between
cases: df-eval watches `result.json` files appear (`--jobs 1`, one at a time)
and, when the human says stop, interrupts review-eval with SIGINT. The run is
then a partial run that review-eval can resume. Cost comes from review-eval's
usage sidecars (`usage_path` is relative to the run directory): a result
without a numeric `total_cost_usd` is an unpriced call, never a zero.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from evals.budget import SoftBudget
from evals.variant import Variant

TOOL = "review-eval"
POLL_S = 2.0
STOP_GRACE_S = 60.0  # after SIGINT, then SIGTERM
KILL_GRACE_S = 10.0  # after SIGTERM, then SIGKILL


class SuiteError(Exception):
    """Configuration problem: exit code 2."""


class Proc(Protocol):
    def poll(self) -> int | None: ...
    def interrupt(self) -> None: ...
    def wait(self) -> int: ...


Exec = Callable[[list[str]], int]
Spawn = Callable[[list[str]], Proc]


def _missing_tool(argv: list[str], exc: OSError) -> SuiteError:
    return SuiteError(f"{argv[0]}: {exc}; run df-eval with `uv run --group governance`")


def _exec(argv: list[str]) -> int:
    try:
        return subprocess.run(argv, check=False).returncode
    except OSError as exc:
        raise _missing_tool(argv, exc) from exc


class _Popen:
    """review-eval in its own process group, so SIGINT reaches the reviewer too."""

    def __init__(self, argv: list[str]):
        try:
            self.p = subprocess.Popen(argv, start_new_session=True)
        except OSError as exc:
            raise _missing_tool(argv, exc) from exc

    def poll(self) -> int | None:
        return self.p.poll()

    def interrupt(self) -> None:
        try:
            os.killpg(self.p.pid, signal.SIGINT)
        except ProcessLookupError:
            return
        for sig, grace in (
            (signal.SIGTERM, STOP_GRACE_S),
            (signal.SIGKILL, KILL_GRACE_S),
        ):
            try:
                self.p.wait(timeout=grace)
                return
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.p.pid, sig)
                except ProcessLookupError:
                    return
        self.p.wait()  # SIGKILL cannot be ignored

    def wait(self) -> int:
        return self.p.wait()


def case_ids(corpus: Path) -> list[str]:
    if not corpus.is_dir():
        raise SuiteError(f"corpus {corpus}: not a directory")
    return sorted(p.stem for p in corpus.glob("*.yaml"))


@dataclass
class ReviewRun:
    exit_code: int
    cases_run: list[str]


def _cost(result: Path, out: Path) -> float | None:
    try:
        data = json.loads(result.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    usage = data.get("usage_path") if isinstance(data, dict) else None
    if not isinstance(usage, str) or not usage:
        return None
    root = out.resolve()
    path = (root / usage).resolve()  # an absolute usage_path replaces root
    if not path.is_relative_to(root):  # review-eval writes it under the run dir
        return None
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
    spawn: Spawn = _Popen,
    sleep: Callable[[float], None] = time.sleep,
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
    pattern = "cases/*/*/*/result.json"
    before = set(out.glob(pattern))  # a top-up's earlier results are not spend
    proc = spawn([*base, "--jobs", "1", "--cases", ",".join(chosen)])
    seen = set(before)
    stopped = False
    while True:
        code = proc.poll()
        go_on = True
        for result in sorted(out.glob(pattern)):
            if result not in seen:
                # every finished call is spend, even one found after the stop
                seen.add(result)
                go_on = budget.add(_cost(result, out)) and go_on
        if not go_on and code is None:  # an exited run keeps its own code
            stopped = True
            proc.interrupt()
        if code is not None or stopped:
            break
        sleep(POLL_S)
    code = proc.wait()
    for result in sorted(set(out.glob(pattern)) - seen):  # finished as it stopped
        seen.add(result)
        budget.add(_cost(result, out))
    done = sorted({r.relative_to(out).parts[1] for r in seen - before})
    if stopped:
        # A human stop is a partial run, not a failure. review-eval refuses
        # `metrics` on an unfinished run (exit 2), so metrics wait for the
        # resume: the same command with the same --out tops the run up.
        print(f"df-eval: stopped; resume with the same command and --out {out}")
        return ReviewRun(0, done)
    if code >= 2:
        return ReviewRun(code, done)
    worst = code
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
