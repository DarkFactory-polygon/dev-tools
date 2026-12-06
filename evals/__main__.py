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

from evals import edge_triage, review
from evals.budget import SoftBudget
from evals.variant import Variant, VariantError, fingerprint

MANIFEST = "df-eval.json"
SCHEMA = "df-eval-run/v1"
SUITES = ("review", "edge-triage")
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
        "--corpus",
        type=Path,
        help="review: steward's eval/corpus (required); edge-triage: default"
        " evals/edge-triage/cases",
    )
    r.add_argument("--cache", type=Path, help="review: review-eval bare cache")
    r.add_argument(
        "--steward-root", type=Path, help="review: steward checkout with the kit"
    )
    c = sub.add_parser("compare", help="per-case regressions between two runs")
    c.add_argument("a", type=Path)
    c.add_argument("b", type=Path)
    c.add_argument("--corpus", type=Path, help="review: steward's eval/corpus")
    c.add_argument("--cache", type=Path)
    k = sub.add_parser("cases", help="validate the edge-triage corpus and registry")
    k.add_argument("--corpus", type=Path, default=edge_triage.CORPUS)
    k.add_argument("--register", action="store_true", help="append new case ids")
    return p


def cmd_run(
    args: argparse.Namespace,
    budget: SoftBudget | None = None,
    execute=None,
    agent=None,
    spawn=None,
) -> int:
    clash = _foreign_run(args.out, args.suite, args.variant.label)
    if clash:
        print(f"df-eval: {clash}", file=sys.stderr)
        return 2
    budget = budget or SoftBudget(args.budget_usd)
    cases = [c for c in (args.cases or "").split(",") if c] or None
    started = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    try:
        if args.suite == "review":
            all_cases, cases_run, code, extra = _run_review(
                args, cases, budget, execute, spawn
            )
        else:
            all_cases, cases_run, code, extra = _run_edge_triage(
                args, cases, budget, agent
            )
    except (review.SuiteError, edge_triage.CaseError) as exc:
        print(f"df-eval: {exc}", file=sys.stderr)
        return 2
    call = {
        "started": started,
        "finished": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "cases_run": cases_run,
        "exit_code": code,
        **budget.record(),
    }
    calls = [*_previous_calls(args.out), call]
    done = sorted({c for k in calls for c in k["cases_run"]})
    asked = sorted({*_previous_cases(args.out), *(cases or all_cases)})
    if args.suite == "review":
        complete = extra.get("review_finished") is not None
    else:
        complete = set(asked) <= set(done)
    manifest = {
        "schema": SCHEMA,
        "suite": args.suite,
        "started": calls[0]["started"],
        "finished": call["finished"],
        **fingerprint(args.variant, ROOT, SKILLS),
        "steward_rev": steward_rev(),
        **extra,
        "corpus_cases": all_cases,
        "cases": asked,
        "cases_run": done,
        "complete": complete,
        "repeat": args.repeat,
        "exit_code": code,
        # the whole run directory: every call that topped it up
        "budget_usd": budget.limit_usd,
        "spent_usd": round(sum(k["spent_usd"] for k in calls), 6),
        "unpriced_calls": sum(k["unpriced_calls"] for k in calls),
        "overrun": any(k["overrun"] for k in calls),
        "stopped_by": call["stopped_by"],
        "calls": calls,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / MANIFEST).write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(
        f"df-eval: spent {budget.spent_usd:.2f} USD, unpriced calls {budget.unpriced_calls}"
    )
    return code


def _run_review(args, cases, budget, execute, spawn):
    if args.corpus is None:
        raise review.SuiteError("--corpus is required for the review suite")
    kwargs = {"execute": execute} if execute else {}
    if spawn:
        kwargs["spawn"] = spawn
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
    return (
        all_cases,
        result.cases_run,
        result.exit_code,
        {
            "kit_under_test": kit_under_test(args.out),
            "review_finished": _review_finished(args.out),
        },
    )


def _run_edge_triage(args, cases, budget, agent):
    corpus = args.corpus or edge_triage.CORPUS
    loaded = edge_triage.load(corpus)
    all_cases = [c.case_id for c in loaded]
    unknown = sorted(set(cases or []) - set(all_cases))
    if unknown:
        raise edge_triage.CaseError(f"unknown cases: {', '.join(unknown)}")
    chosen = [c for c in loaded if not cases or c.case_id in cases]
    agent = agent or edge_triage.claude_json_agent(args.variant)
    verdicts, done = edge_triage.run(
        chosen, repeat=args.repeat, out=args.out, agent=agent, budget=budget
    )
    scored = [
        v
        for v in verdicts
        if next(c for c in chosen if c.case_id == v.case_id).adjudicated
    ]
    errors = sum(v.outcome == "error" for v in verdicts)
    for v in verdicts:
        if v.outcome != "pass":
            print(f"{v.case_id}#{v.repetition}: {v.outcome}: {'; '.join(v.reasons)}")
    passed = sum(v.outcome == "pass" for v in scored)
    print(
        f"df-eval: edge-triage pass {passed}/{len(scored)} adjudicated, errors {errors}"
    )
    failed = sum(v.outcome == "fail" for v in scored)
    if errors and errors == len(verdicts):
        code = 3
    else:
        code = 1 if errors or failed else 0
    digest = edge_triage.corpus_digest(loaded)
    return all_cases, done, code, {"corpus_digest": digest}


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


def _review_finished(out: Path) -> object:
    """review-eval's own verdict on completeness: `finished` of its run.json."""
    try:
        return json.loads((out / "run.json").read_text(encoding="utf-8")).get(
            "finished"
        )
    except (OSError, ValueError, AttributeError):
        return None


def _previous(out: Path) -> dict:
    """The manifest of earlier calls into this run directory (same variant)."""
    try:
        data = json.loads((out / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _previous_calls(out: Path) -> list[dict]:
    prev = _previous(out)
    if not prev:
        return []
    calls = prev.get("calls")
    if isinstance(calls, list):
        return [c for c in calls if isinstance(c, dict)]
    # a manifest written before `calls` existed describes exactly one call
    keys = ("started", "finished", "cases_run", "exit_code", "budget_usd")
    keys += ("spent_usd", "unpriced_calls", "overrun", "stopped_by")
    return [{k: prev.get(k) for k in keys}]


def _previous_cases(out: Path) -> list[str]:
    cases = _previous(out).get("cases")
    return [c for c in cases if isinstance(c, str)] if isinstance(cases, list) else []


def kit_under_test(out: Path) -> object:
    """The kit (and its prompt) review-eval measured: `kit` of its run.json.

    Distinct from `steward_rev`, the installed steward that provides
    `review-eval`: the kit comes from `--steward-root` (or review-eval's
    default) and may be another commit.
    """
    try:
        return json.loads((out / "run.json").read_text(encoding="utf-8")).get("kit")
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
        partial = m.get("complete") is False
        if "complete" not in m:  # a manifest from before `complete`
            partial = bool(m.get("stopped_by")) or m.get("cases_run") != m.get("cases")
        if partial:
            print(
                f"df-eval: run {side} is partial: missing cases are missing, not failures"
            )
    if a.get("suite") == "edge-triage":
        if a.get("corpus_digest") != b.get("corpus_digest"):
            print("df-eval: runs differ in corpus_digest", file=sys.stderr)
            return 2
        code, lines = edge_triage.compare(args.a, args.b, int(a.get("repeat") or 1))
        print("\n".join(lines))
        return code
    if args.corpus is None:
        print("df-eval: --corpus is required to compare review runs", file=sys.stderr)
        return 2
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
    if args.command == "cases":
        try:
            loaded = edge_triage.load(args.corpus, register=args.register)
        except edge_triage.CaseError as exc:
            print(f"df-eval: {exc}", file=sys.stderr)
            return 2
        drafts = sum(not c.adjudicated for c in loaded)
        print(f"df-eval: {len(loaded)} edge-triage cases, {drafts} draft")
        return 0
    return cmd_compare(args)


if __name__ == "__main__":
    sys.exit(main())
