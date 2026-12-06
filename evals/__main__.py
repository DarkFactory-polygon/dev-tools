"""`python -m evals run|compare` — see `docs/superpowers/specs/2026-12-06-df-eval-design.md`.

Exit codes follow review-eval: 0 success; 1 a run happened but there are
regressions, unexpected outcomes or an open adjudication queue; 2
configuration; 3 mechanical failure.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import tomllib
from collections.abc import Iterable
from pathlib import Path

from evals import review
from evals.budget import SoftBudget
from evals.variant import Variant, VariantError, fingerprint

MANIFEST = "df-eval.json"
SCHEMA = "df-eval-run/v1"
SUITES = ("review",)
SKILLS = (".claude/skills", "skills")
ROOT = Path(__file__).resolve().parent.parent
#: Fields two runs must share to be compared: only the variant and the
#: trees may differ (spec §5).
SAME = ("suite", "corpus_cases", "repeat")


def _variant(text: str) -> Variant:
    try:
        return Variant.parse(text)
    except VariantError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _budget(text: str) -> float:
    value = float(text)
    if value <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return value


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="df-eval")
    sub = p.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="run one suite for one variant")
    r.add_argument("--suite", choices=SUITES, required=True)
    r.add_argument("--variant", type=_variant, required=True, metavar="H:M[:E]")
    r.add_argument("--repeat", type=_positive, default=1)
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("--cases", help="comma-separated case ids")
    r.add_argument("--budget-usd", type=_budget)
    r.add_argument(
        "--corpus", type=Path, required=True, help="review: steward's eval/corpus"
    )
    r.add_argument("--cache", type=Path, help="review: review-eval bare cache")
    r.add_argument(
        "--steward-root", type=Path, help="review: steward checkout with the kit"
    )
    c = sub.add_parser("compare", help="per-case regressions between two runs")
    c.add_argument("a", type=Path)
    c.add_argument("b", type=Path)
    c.add_argument("--corpus", type=Path, required=True)
    c.add_argument("--cache", type=Path)
    return p


def cmd_run(
    args: argparse.Namespace, budget: SoftBudget | None = None, execute=None
) -> int:
    clash = _foreign_run(args.out, args.suite, args.variant.label)
    if clash:
        print(f"df-eval: {clash}", file=sys.stderr)
        return 2
    budget = budget or SoftBudget(args.budget_usd)
    cases = [c for c in (args.cases or "").split(",") if c] or None
    started = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    kwargs = {"execute": execute} if execute else {}
    try:
        all_cases = review.case_ids(args.corpus)
        result = review.run(
            corpus=args.corpus,
            cache=args.cache,
            steward_root=args.steward_root,
            variant=args.variant,
            repeat=args.repeat,
            out=args.out,
            cases=cases,
            budget=budget,
            **kwargs,
        )
    except review.SuiteError as exc:
        print(f"df-eval: {exc}", file=sys.stderr)
        return 2
    manifest = {
        "schema": SCHEMA,
        "suite": args.suite,
        "started": started,
        "finished": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        **fingerprint(args.variant, ROOT, SKILLS),
        "steward_rev": steward_rev(),
        "kit_under_test": kit_under_test(args.out),
        "corpus_cases": all_cases,
        "cases": cases or all_cases,
        "cases_run": result.cases_run,
        "repeat": args.repeat,
        "exit_code": result.exit_code,
        **budget.record(),
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / MANIFEST).write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(
        f"df-eval: spent {budget.spent_usd:.2f} USD, unpriced calls {budget.unpriced_calls}"
    )
    return result.exit_code


def _foreign_run(out: Path, suite: str, label: str) -> str | None:
    """Why `out` holds another run (one variant per run directory), or None."""
    path = out / MANIFEST
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        have = (data["suite"], data["variant"]["label"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return f"{path} exists but is unreadable ({exc}); use a new --out"
    if have != (suite, label):
        return (
            f"{out} holds a {have[0]} run of {have[1]}; one variant per run"
            f" directory, use a new --out for {suite} {label}"
        )
    return None


def steward_rev(root: Path = ROOT) -> str | None:
    """The steward commit pinned in pyproject: the installed `review-eval`."""
    try:
        data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        rev = data["tool"]["uv"]["sources"]["steward"]["rev"]
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError):
        return None
    return rev if isinstance(rev, str) else None


def kit_under_test(out: Path) -> object:
    """The kit (and its prompt) review-eval measured, from its own run.json."""
    try:
        return json.loads((out / "run.json").read_text(encoding="utf-8")).get(
            "kit_under_test"
        )
    except (OSError, ValueError, AttributeError):
        return None


def _manifest(path: Path) -> dict:
    try:
        data = json.loads((path / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise review.SuiteError(f"{path}: no readable {MANIFEST}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise review.SuiteError(f"{path}: {MANIFEST} is not {SCHEMA}")
    return data


def cmd_compare(args: argparse.Namespace, execute=None) -> int:
    try:
        a, b = _manifest(args.a), _manifest(args.b)
    except review.SuiteError as exc:
        print(f"df-eval: {exc}", file=sys.stderr)
        return 2
    differ = [k for k in SAME if a.get(k) != b.get(k)]
    if differ:
        print(
            f"df-eval: runs differ in {', '.join(differ)}; only the variant and "
            "the trees may differ",
            file=sys.stderr,
        )
        return 2
    for side, m in (("A", a), ("B", b)):
        if m.get("stopped_by") or m.get("cases_run") != m.get("cases"):
            print(
                f"df-eval: run {side} is partial: missing cases are missing, not failures"
            )
    kwargs = {"execute": execute} if execute else {}
    try:
        return review.compare(
            args.a, args.b, corpus=args.corpus, cache=args.cache, **kwargs
        )
    except review.SuiteError as exc:
        print(f"df-eval: {exc}", file=sys.stderr)
        return 2


def main(argv: Iterable[str] | None = None) -> int:
    args = parser().parse_args(list(argv) if argv is not None else None)
    if args.command == "run":
        return cmd_run(args)
    return cmd_compare(args)


if __name__ == "__main__":
    sys.exit(main())
