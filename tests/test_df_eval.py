"""df-eval slice 1 (devtools#25): variant, soft budget, review delegation, compare."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from evals import __main__ as cli
from evals import review
from evals.budget import SoftBudget
from evals.variant import Variant, VariantError, tree_sha256


def test_variant_parse() -> None:
    assert Variant.parse("claude:claude-opus-5").label == "claude:claude-opus-5"
    assert Variant.parse("codex:gpt-5.4:high").effort == "high"
    for bad in ("claude", "x:m", "claude:m:e:z", "claude:bad model"):
        with pytest.raises(VariantError):
            Variant.parse(bad)


def test_tree_digest_tracks_files_and_missing_dirs(tmp_path: Path) -> None:
    empty = tree_sha256(tmp_path, ["skills"])
    (tmp_path / "skills").mkdir()
    (tmp_path / "skills" / "a.md").write_text("one")
    one = tree_sha256(tmp_path, ["skills"])
    (tmp_path / "skills" / "a.md").write_text("two")
    assert len({empty, one, tree_sha256(tmp_path, ["skills"])}) == 3


def test_budget_is_soft() -> None:
    asked: list[str] = []
    b = SoftBudget(1.0, ask=lambda p: asked.append(p) or "")
    assert b.add(0.6) and b.add(None) and b.add(0.6)  # crosses: asks, default continue
    assert b.add(5.0)  # asks only once
    assert len(asked) == 1 and b.overrun and b.stopped_by is None
    assert b.record()["unpriced_calls"] == 1
    stop = SoftBudget(1.0, ask=lambda p: "y")
    assert stop.add(2.0) is False and stop.stopped_by == "human"
    headless = SoftBudget(1.0, ask=lambda p: None)
    assert headless.add(2.0) and headless.overrun
    assert SoftBudget(None).add(1e9)


@pytest.fixture
def corpus(tmp_path: Path) -> Path:
    c = tmp_path / "corpus"
    c.mkdir()
    for case in ("o.r-1", "o.r-2", "o.r-3"):
        (c / f"{case}.yaml").write_text("schema: review-eval-case/v1\n")
    (c / "_ids.txt").write_text("")
    return c


class FakeReviewEval:
    """Writes result.json + usage like review-eval; costs per case."""

    def __init__(self, out: Path, costs: dict[str, float | None], codes=None):
        self.out, self.costs, self.codes = out, costs, codes or {}
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> int:
        self.calls.append(argv)
        if argv[1] != "run":
            return 0
        case = argv[argv.index("--cases") + 1]
        rep = self.out / "cases" / case / "claude-x" / "1"
        rep.mkdir(parents=True)
        cost = self.costs.get(case)
        usage = {} if cost is None else {"total_cost_usd": cost}
        (rep / "usage.json").write_text(json.dumps(usage))
        (rep / "result.json").write_text(json.dumps({"usage_path": "usage.json"}))
        (self.out / "run.json").write_text(
            json.dumps({"kit_under_test": {"commit": "k1"}})
        )
        return self.codes.get(case, 0)


def _args(corpus: Path, out: Path, *extra: str):
    return cli.parser().parse_args(
        [
            "run",
            "--suite",
            "review",
            "--variant",
            "claude:x",
            "--out",
            str(out),
            "--corpus",
            str(corpus),
            *extra,
        ]
    )


def test_run_calls_review_eval_per_case_and_writes_manifest(
    corpus: Path, tmp_path: Path
) -> None:
    out = tmp_path / "run-a"
    fake = FakeReviewEval(out, {"o.r-1": 0.5, "o.r-2": None, "o.r-3": 0.25})
    rc = cli.cmd_run(_args(corpus, out, "--repeat", "2"), execute=fake)
    assert rc == 0
    runs = [c for c in fake.calls if c[1] == "run"]
    assert [c[c.index("--cases") + 1] for c in runs] == ["o.r-1", "o.r-2", "o.r-3"]
    assert runs[0][runs[0].index("--repetitions") + 1] == "2"
    assert fake.calls[-1][1] == "metrics"
    m = json.loads((out / cli.MANIFEST).read_text())
    assert m["spent_usd"] == 0.75 and m["unpriced_calls"] == 1
    assert m["cases_run"] == ["o.r-1", "o.r-2", "o.r-3"]
    assert m["variant"]["label"] == "claude:x"
    assert m["kit_under_test"] == {"commit": "k1"}
    assert m["steward_rev"] and len(m["skills_sha256"]) == 64


def test_human_stop_leaves_a_partial_run(corpus: Path, tmp_path: Path) -> None:
    out = tmp_path / "run"
    fake = FakeReviewEval(out, {"o.r-1": 3.0, "o.r-2": 1.0})
    rc = cli.cmd_run(
        _args(corpus, out, "--budget-usd", "1"),
        budget=SoftBudget(1.0, ask=lambda p: "y"),
        execute=fake,
    )
    m = json.loads((out / cli.MANIFEST).read_text())
    assert rc == 0 and m["stopped_by"] == "human" and m["cases_run"] == ["o.r-1"]


def test_config_failure_stops_with_its_code(corpus: Path, tmp_path: Path) -> None:
    out = tmp_path / "run"
    fake = FakeReviewEval(out, {}, codes={"o.r-2": 2})
    assert cli.cmd_run(_args(corpus, out), execute=fake) == 2
    assert json.loads((out / cli.MANIFEST).read_text())["cases_run"] == ["o.r-1"]


def test_unknown_case_is_a_configuration_error(
    corpus: Path, tmp_path: Path, capsys
) -> None:
    rc = cli.cmd_run(
        _args(corpus, tmp_path / "o", "--cases", "nope"), execute=lambda a: 0
    )
    assert rc == 2 and "unknown cases: nope" in capsys.readouterr().err


def _manifest(path: Path, **over) -> Path:
    path.mkdir()
    m = {
        "schema": cli.SCHEMA,
        "suite": "review",
        "corpus_cases": ["a"],
        "repeat": 1,
        "cases": ["a"],
        "cases_run": ["a"],
        "stopped_by": None,
        **over,
    }
    (path / cli.MANIFEST).write_text(json.dumps(m))
    return path


def test_compare_delegates_or_refuses(tmp_path: Path, corpus: Path, capsys) -> None:
    a = _manifest(tmp_path / "a")
    b = _manifest(tmp_path / "b", stopped_by="human", cases_run=[])
    calls: list[list[str]] = []
    args = cli.parser().parse_args(["compare", str(a), str(b), "--corpus", str(corpus)])
    assert cli.cmd_compare(args, execute=lambda argv: calls.append(argv) or 1) == 1
    assert calls[0][:4] == ["review-eval", "compare", str(a), str(b)]
    assert "run B is partial" in capsys.readouterr().out
    c = _manifest(tmp_path / "c", repeat=3)
    args = cli.parser().parse_args(["compare", str(a), str(c), "--corpus", str(corpus)])
    assert cli.cmd_compare(args, execute=lambda argv: 0) == 2
    assert "differ in repeat" in capsys.readouterr().err
    args = cli.parser().parse_args(
        ["compare", str(a), str(tmp_path), "--corpus", str(corpus)]
    )
    assert cli.cmd_compare(args) == 2


def test_missing_review_eval_is_a_configuration_error(
    corpus: Path, tmp_path: Path
) -> None:
    def missing(argv: list[str]) -> int:
        raise review.SuiteError("review-eval: not found")

    assert cli.cmd_run(_args(corpus, tmp_path / "o"), execute=missing) == 2


def test_cli_rejects_bad_arguments(corpus: Path, tmp_path: Path) -> None:
    for extra in (["--repeat", "0"], ["--budget-usd", "-1"], ["--variant", "gpt"]):
        with pytest.raises(SystemExit):
            cli.parser().parse_args(
                [
                    "run",
                    "--suite",
                    "review",
                    "--variant",
                    "claude:x",
                    "--out",
                    "o",
                    "--corpus",
                    str(corpus),
                    *extra,
                ]
            )


def test_run_dir_holds_one_variant(corpus: Path, tmp_path: Path, capsys) -> None:
    out = tmp_path / "run"
    fake = FakeReviewEval(out, {"o.r-1": 0.1, "o.r-2": 0.1})
    assert cli.cmd_run(_args(corpus, out, "--cases", "o.r-1"), execute=fake) == 0
    # the same variant may extend its own run directory
    assert cli.cmd_run(_args(corpus, out, "--cases", "o.r-2"), execute=fake) == 0
    other = cli.parser().parse_args(
        ["run", "--suite", "review", "--variant", "codex:y", "--out", str(out)]
        + ["--corpus", str(corpus)]
    )
    calls = len(fake.calls)
    assert cli.cmd_run(other, execute=fake) == 2
    assert len(fake.calls) == calls
    assert "one variant per run directory" in capsys.readouterr().err
    assert json.loads((out / cli.MANIFEST).read_text())["variant"]["label"] == (
        "claude:x"
    )


def test_steward_rev_reads_the_uv_source(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.uv.sources]\nsteward = { git = "https://x/steward", rev = "abc1234" }\n'
    )
    assert cli.steward_rev(tmp_path) == "abc1234"
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    assert cli.steward_rev(tmp_path) is None
    assert cli.steward_rev(tmp_path / "missing") is None
