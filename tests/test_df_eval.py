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
    """review-eval as df-eval sees it: one `run` process that writes one
    result per poll (usage_path relative to the run dir, as steward writes it)
    and exits with the code of the first failing case; `metrics` exits 0."""

    def __init__(
        self, out: Path, costs: dict[str, float | None], codes=None, batch: int = 1
    ):
        self.out, self.costs, self.codes = out, costs, codes or {}
        self.batch = batch  # results that appear between two polls
        self.calls: list[list[str]] = []
        self.interrupted = False

    def __call__(self, argv: list[str]) -> int:  # execute: metrics/compare
        self.calls.append(argv)
        return 0

    def spawn(self, argv: list[str]) -> FakeReviewEval:
        self.calls.append(argv)
        self.pending = argv[argv.index("--cases") + 1].split(",")
        self.code: int | None = None
        return self

    def poll(self) -> int | None:
        if self.code is None and not self.interrupted:
            if not self.pending:
                self.code = 0
                run = json.loads((self.out / "run.json").read_text())
                (self.out / "run.json").write_text(
                    json.dumps({**run, "finished": "2026-12-06T00:00:00Z"})
                )
            else:
                for _ in range(min(self.batch, len(self.pending))):
                    case = self.pending.pop(0)
                    if self.codes.get(case, 0) >= 2:
                        self.code = self.codes[case]
                        break
                    self._write(case)
        return self.code

    def _write(self, case: str) -> None:
        rel = Path("cases") / case / "claude-x" / "1"
        (self.out / rel).mkdir(parents=True)
        cost = self.costs.get(case)
        usage = {} if cost is None else {"total_cost_usd": cost}
        (self.out / rel / "usage.json").write_text(json.dumps(usage))
        (self.out / rel / "result.json").write_text(
            json.dumps({"usage_path": str(rel / "usage.json")})
        )
        (self.out / "run.json").write_text(
            json.dumps({"kit": {"commit": "k1"}, "finished": None})
        )

    def interrupt(self) -> None:
        self.interrupted = True
        self.code = -2

    def wait(self) -> int:
        while self.code is None:
            self.poll()
        return self.code


@pytest.fixture(autouse=True)
def _no_poll_sleep(monkeypatch) -> None:
    monkeypatch.setattr(review, "POLL_S", 0.0)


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


def test_run_calls_review_eval_once_and_writes_manifest(
    corpus: Path, tmp_path: Path
) -> None:
    out = tmp_path / "run-a"
    fake = FakeReviewEval(out, {"o.r-1": 0.5, "o.r-2": None, "o.r-3": 0.25})
    rc = cli.cmd_run(
        _args(corpus, out, "--repeat", "2"), execute=fake, spawn=fake.spawn
    )
    assert rc == 0
    runs = [c for c in fake.calls if c[1] == "run"]
    # one process declares the whole set: review-eval refuses a top-up with a
    # case outside the run.json of its first call (live acceptance 2026-12-06)
    assert len(runs) == 1 and runs[0][runs[0].index("--cases") + 1] == (
        "o.r-1,o.r-2,o.r-3"
    )
    assert runs[0][runs[0].index("--repetitions") + 1] == "2"
    assert runs[0][runs[0].index("--jobs") + 1] == "1"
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
        spawn=fake.spawn,
    )
    m = json.loads((out / cli.MANIFEST).read_text())
    assert rc == 0 and m["stopped_by"] == "human" and m["cases_run"] == ["o.r-1"]
    assert m["exit_code"] == 0


def test_config_failure_stops_with_its_code(corpus: Path, tmp_path: Path) -> None:
    out = tmp_path / "run"
    fake = FakeReviewEval(out, {}, codes={"o.r-2": 2})
    assert cli.cmd_run(_args(corpus, out), execute=fake, spawn=fake.spawn) == 2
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
    def missing(argv: list[str]):
        raise review.SuiteError("review-eval: not found")

    assert cli.cmd_run(_args(corpus, tmp_path / "o"), spawn=missing) == 2
    with pytest.raises(review.SuiteError, match="uv run --group governance"):
        review._Popen(["/nonexistent/review-eval"])


def test_human_stop_interrupts_review_eval(corpus: Path, tmp_path: Path) -> None:
    out = tmp_path / "run"
    fake = FakeReviewEval(out, {"o.r-1": 3.0, "o.r-2": 1.0, "o.r-3": 1.0})
    cli.cmd_run(
        _args(corpus, out, "--budget-usd", "1"),
        budget=SoftBudget(1.0, ask=lambda p: "y"),
        execute=fake,
        spawn=fake.spawn,
    )
    assert fake.interrupted and fake.pending == ["o.r-2", "o.r-3"]
    # review-eval refuses metrics on an unfinished run; they wait for resume
    assert all(c[1] != "metrics" for c in fake.calls)


def test_top_up_does_not_recount_earlier_results(corpus: Path, tmp_path: Path) -> None:
    out = tmp_path / "run"
    fake = FakeReviewEval(out, {"o.r-1": 0.5, "o.r-2": 0.25})
    cli.cmd_run(_args(corpus, out, "--cases", "o.r-1"), execute=fake, spawn=fake.spawn)
    cli.cmd_run(_args(corpus, out, "--cases", "o.r-2"), execute=fake, spawn=fake.spawn)
    m = json.loads((out / cli.MANIFEST).read_text())
    # this call paid 0.25; the directory as a whole holds both calls
    assert m["calls"][-1]["spent_usd"] == 0.25
    assert m["calls"][-1]["cases_run"] == ["o.r-2"]
    assert m["spent_usd"] == 0.75 and m["cases_run"] == ["o.r-1", "o.r-2"]
    assert len(m["calls"]) == 2


def test_resume_keeps_the_stop_and_completes_the_run(
    corpus: Path, tmp_path: Path, capsys
) -> None:
    out = tmp_path / "run"
    fake = FakeReviewEval(out, {"o.r-1": 3.0, "o.r-2": 1.0, "o.r-3": 1.0})
    stop = SoftBudget(1.0, ask=lambda p: "y")
    cli.cmd_run(_args(corpus, out), budget=stop, execute=fake, spawn=fake.spawn)
    m = json.loads((out / cli.MANIFEST).read_text())
    assert m["complete"] is False and m["stopped_by"] == "human"
    fake.interrupted = False
    fake.out = out
    cli.cmd_run(
        _args(corpus, out, "--cases", "o.r-2,o.r-3"), execute=fake, spawn=fake.spawn
    )
    m = json.loads((out / cli.MANIFEST).read_text())
    assert m["complete"] is True and m["stopped_by"] is None
    assert m["calls"][0]["stopped_by"] == "human"  # the stop is not lost
    assert m["cases_run"] == ["o.r-1", "o.r-2", "o.r-3"] and m["spent_usd"] == 5.0
    capsys.readouterr()
    args = cli.parser().parse_args(
        ["compare", str(out), str(out), "--corpus", str(corpus)]
    )
    cli.cmd_compare(args, execute=lambda argv: 0)
    assert "partial" not in capsys.readouterr().out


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


# --- edge-triage suite (slice 2) ---------------------------------------------

from evals import edge_triage as et  # noqa: E402

FINDING = {
    "node": "design.md",
    "edge": "design-vs-requirements",
    "rule_id": "R3",
    "cls": "untraced",
    "statement": "decision D-2 traces to no FR",
    "path": "design.md",
    "lines": "10-12",
}


def _case(
    corpus: Path, cid: str, status: str = "adjudicated", kind: str = "decision"
) -> None:
    import yaml

    corpus.mkdir(parents=True, exist_ok=True)
    (corpus / f"{cid}.yaml").write_text(
        yaml.safe_dump(
            {
                "schema": et.SCHEMA,
                "case_id": cid,
                "source": "manual",
                "input": {
                    "findings": [FINDING, {**FINDING, "rule_id": "R4"}],
                    "nodes": {"design.md": "D-2 ..."},
                    "bases": {"requirements.md": "FR-01 ..."},
                    "prior": [],
                },
                "expected": [
                    {"finding": 1, "kind": kind, "must_not_remove": ["FR-01"]},
                    {"finding": 2, "kind": "fix"},
                ],
                "annotation": {"status": status},
            },
            allow_unicode=True,
        )
    )


def _answer(kind1: str = "decision", removes: list[str] | None = None) -> str:
    first = {"finding": 1, "kind": kind1}
    if kind1 == "decision":
        first |= {
            "question": "drop D-2 or trace it?",
            "options": [
                {"label": "drop", "recommended": True, "removes": removes or []},
                {"label": "trace"},
            ],
        }
    return json.dumps({"items": [first, {"finding": 2, "kind": "fix"}]})


def test_registry_is_append_only(tmp_path: Path) -> None:
    corpus = tmp_path / "et" / "cases"
    _case(corpus, "ET-0001")
    with pytest.raises(et.CaseError, match="unregistered"):
        et.load(corpus)
    assert [c.case_id for c in et.load(corpus, register=True)] == ["ET-0001"]
    et.load(corpus)  # registered now
    text = (corpus / "ET-0001.yaml").read_text().replace("D-2 ...", "D-3 ...")
    (corpus / "ET-0001.yaml").write_text(text)
    with pytest.raises(et.CaseError, match="input changed"):
        et.load(corpus)


def test_case_schema_errors(tmp_path: Path) -> None:
    corpus = tmp_path / "c"
    _case(corpus, "ET-0002")
    p = corpus / "ET-0002.yaml"
    p.write_text(p.read_text().replace("finding: 2", "finding: 9"))
    with pytest.raises(et.CaseError, match="out of 1..2"):
        et.parse_case(p)
    p.rename(corpus / "other.yaml")
    with pytest.raises(et.CaseError, match="must equal the file name"):
        et.parse_case(corpus / "other.yaml")


def test_judge_kinds_and_protected_ids(tmp_path: Path) -> None:
    corpus = tmp_path / "c"
    _case(corpus, "ET-0001")
    case = et.parse_case(corpus / "ET-0001.yaml")
    ok = et.run_case(case, 1, lambda p: (_answer(), 0.1))
    assert ok.outcome == "pass" and ok.cost_usd == 0.1
    wrong = et.run_case(case, 1, lambda p: (_answer("fix"), None))
    assert wrong.outcome == "fail" and "kind fix, expected decision" in wrong.reasons[0]
    removes = et.run_case(case, 1, lambda p: (_answer(removes=["FR-01"]), None))
    assert removes.outcome == "fail" and "removes FR-01" in removes.reasons[0]
    off = et.run_case(case, 1, lambda p: ('{"items": []}', None))
    assert off.outcome == "fail" and "off schema" in off.reasons[0]

    def down(p: str):
        raise RuntimeError("no answer")

    assert et.run_case(case, 1, down).outcome == "error"


def test_edge_triage_run_and_compare(tmp_path: Path, capsys) -> None:
    corpus = tmp_path / "et" / "cases"
    _case(corpus, "ET-0001")
    _case(corpus, "ET-0002", status="draft")
    et.load(corpus, register=True)

    def run(out: Path, answer: str) -> int:
        args = cli.parser().parse_args(
            [
                "run",
                "--suite",
                "edge-triage",
                "--variant",
                "claude:x",
                "--out",
                str(out),
                "--corpus",
                str(corpus),
                "--repeat",
                "2",
            ]  # fmt: skip
        )
        return cli.cmd_run(args, agent=lambda p: (answer, 0.05))

    assert run(tmp_path / "a", _answer()) == 0
    m = json.loads((tmp_path / "a" / cli.MANIFEST).read_text())
    assert m["spent_usd"] == 0.2 and m["cases_run"] == ["ET-0001", "ET-0002"]
    assert "pass 2/2 adjudicated" in capsys.readouterr().out
    assert (
        run(tmp_path / "b", _answer("fix")) == 1
    )  # an adjudicated miss is an unexpected outcome
    args = cli.parser().parse_args(
        ["compare", str(tmp_path / "a"), str(tmp_path / "b")]
    )
    assert cli.cmd_compare(args) == 1
    out = capsys.readouterr().out
    assert "ET-0001: 2/2 -> 0/2 regressed" in out
    assert "ET-0002: 2/2 -> 0/2 regressed (draft, not scored)" in out
    assert "pass rate B: 0/2 (adjudicated)" in out


def test_compare_slack_with_repeats(tmp_path: Path) -> None:
    def write(run: Path, outcomes: list[str]) -> None:
        for i, o in enumerate(outcomes, 1):
            p = run / "cases" / "ET-1" / f"{i}.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                json.dumps({"case_id": "ET-1", "outcome": o, "adjudicated": True})
            )

    write(tmp_path / "a", ["pass", "pass", "pass"])
    write(tmp_path / "b", ["pass", "pass", "fail"])
    code, lines = et.compare(tmp_path / "a", tmp_path / "b", 3)
    assert code == 0 and lines[0] == "ET-1: 3/3 -> 2/3 flaky"


def test_claude_json_agent_reads_cost() -> None:
    import subprocess

    seen: list[list[str]] = []

    def fake(argv, **kw):
        seen.append(argv)
        out = json.dumps({"result": "{}", "total_cost_usd": 0.42})
        return subprocess.CompletedProcess(argv, 0, out, "")

    agent = et.claude_json_agent(Variant.parse("claude:m"), run=fake)
    assert agent("p") == ("{}", 0.42)
    assert seen[0][seen[0].index("--output-format") + 1] == "json"
    with pytest.raises(et.CaseError):
        et.claude_json_agent(Variant.parse("codex:m"))


def test_cases_command(tmp_path: Path, capsys) -> None:
    corpus = tmp_path / "et" / "cases"
    _case(corpus, "ET-0001", status="draft")
    assert cli.main(["cases", "--corpus", str(corpus)]) == 2
    assert cli.main(["cases", "--corpus", str(corpus), "--register"]) == 0
    assert "1 edge-triage cases, 1 draft" in capsys.readouterr().out


def test_run_dir_holds_one_variant(corpus: Path, tmp_path: Path, capsys) -> None:
    out = tmp_path / "run"
    fake = FakeReviewEval(out, {"o.r-1": 0.1, "o.r-2": 0.1})
    assert (
        cli.cmd_run(
            _args(corpus, out, "--cases", "o.r-1"), execute=fake, spawn=fake.spawn
        )
        == 0
    )
    # the same variant may extend its own run directory
    assert (
        cli.cmd_run(
            _args(corpus, out, "--cases", "o.r-2"), execute=fake, spawn=fake.spawn
        )
        == 0
    )
    other = cli.parser().parse_args(
        ["run", "--suite", "review", "--variant", "codex:y", "--out", str(out)]
        + ["--corpus", str(corpus)]
    )
    calls = len(fake.calls)
    assert cli.cmd_run(other, execute=fake, spawn=fake.spawn) == 2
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


def test_edge_triage_expected_covers_each_finding_once(tmp_path: Path) -> None:
    import yaml

    corpus = tmp_path / "cases"
    _case(corpus, "ET-0001")
    path = corpus / "ET-0001.yaml"
    raw = yaml.safe_load(path.read_text())
    for bad in (
        raw["expected"][:1],  # finding 2 has no oracle
        [raw["expected"][0], raw["expected"][0]],  # finding 1 twice
        ["decision", "fix"],  # not mappings
    ):
        path.write_text(yaml.safe_dump({**raw, "expected": bad}))
        with pytest.raises(et.CaseError, match="expected"):
            et.parse_case(path)


def test_edge_triage_registry_rejects_bad_lines(tmp_path: Path) -> None:
    corpus = tmp_path / "et" / "cases"
    _case(corpus, "ET-0001")
    et.load(corpus, register=True)
    registry = corpus.parent / et.REGISTRY
    line = registry.read_text().splitlines()[0]
    for text in (f"{line}\n{line}\n", f"{line}\nET-0002\n", "ET-0001 nothex\n"):
        registry.write_text(text)
        with pytest.raises(et.CaseError, match=r"_ids\.txt:\d"):
            et.load(corpus)


def test_edge_triage_run_defaults_to_the_repo_corpus() -> None:
    args = cli.parser().parse_args(
        ["run", "--suite", "edge-triage", "--variant", "claude:x", "--out", "o"]
    )
    assert args.corpus is None


def test_edge_triage_rejects_mistyped_fields(tmp_path: Path) -> None:
    import yaml

    corpus = tmp_path / "cases"
    _case(corpus, "ET-0001")
    path = corpus / "ET-0001.yaml"
    raw = yaml.safe_load(path.read_text())
    keep_str = [{**raw["expected"][0], "must_not_remove": "FR-01"}, raw["expected"][1]]
    for bad, field in (
        ({**raw, "expected": keep_str}, "must_not_remove"),
        ({**raw, "annotation": "adjudicated"}, "annotation"),
        ({**raw, "input": {**raw["input"], "nodes": ["design.md"]}}, "input.nodes"),
        ({**raw, "input": {**raw["input"], "prior": "x"}}, "input.prior"),
    ):
        path.write_text(yaml.safe_dump(bad))
        with pytest.raises(et.CaseError, match=field):
            et.parse_case(path)


def test_edge_triage_repo_corpus_is_an_empty_valid_corpus() -> None:
    et.load(et.CORPUS)  # the shipped corpus loads; empty until slice 3 seeds it


def test_popen_interrupt_stops_the_process_group() -> None:
    proc = review._Popen(["sh", "-c", "sleep 30; exit 0"])
    assert proc.poll() is None
    proc.interrupt()
    assert proc.wait() != 0


def test_popen_interrupt_escalates_to_sigkill(monkeypatch) -> None:
    monkeypatch.setattr(review, "STOP_GRACE_S", 0.3)
    monkeypatch.setattr(review, "KILL_GRACE_S", 0.3)
    proc = review._Popen(["sh", "-c", "trap '' INT TERM; sleep 30"])
    import time

    time.sleep(0.2)  # let the trap install
    proc.interrupt()
    assert proc.poll() is not None


def test_usage_path_outside_the_run_dir_is_unpriced(tmp_path: Path) -> None:
    out = tmp_path / "run"
    rep = out / "cases" / "c" / "v" / "1"
    rep.mkdir(parents=True)
    (tmp_path / "usage.json").write_text(json.dumps({"total_cost_usd": 9.0}))
    for usage in ("../usage.json", str(tmp_path / "usage.json"), 7):
        (rep / "result.json").write_text(json.dumps({"usage_path": usage}))
        assert review._cost(rep / "result.json", out) is None
    (out / "u.json").write_text(json.dumps({"total_cost_usd": 0.5}))
    (rep / "result.json").write_text(json.dumps({"usage_path": "u.json"}))
    assert review._cost(rep / "result.json", out) == 0.5


def test_budget_message_keeps_small_limits(capsys) -> None:
    b = SoftBudget(0.001, ask=lambda p: None)
    b.add(0.0177)
    err = capsys.readouterr().err
    assert "Budget 0.001 USD" in err and "spent 0.0177" in err


def test_stop_counts_every_result_of_the_same_poll(
    corpus: Path, tmp_path: Path
) -> None:
    # two results land between polls; the human stops after the first one
    out = tmp_path / "run"
    fake = FakeReviewEval(out, {"o.r-1": 0.75, "o.r-2": 0.25, "o.r-3": 1.0}, batch=2)
    cli.cmd_run(
        _args(corpus, out, "--budget-usd", "0.5"),
        budget=SoftBudget(0.5, ask=lambda p: "y"),
        execute=fake,
        spawn=fake.spawn,
    )
    m = json.loads((out / cli.MANIFEST).read_text())
    assert m["cases_run"] == ["o.r-1", "o.r-2"]
    assert m["spent_usd"] == 1.0 and m["stopped_by"] == "human"


def test_stop_does_not_mask_an_exit_in_the_same_poll(
    corpus: Path, tmp_path: Path
) -> None:
    # review-eval wrote one result and already exited 2 when the human says stop
    out = tmp_path / "run"
    fake = FakeReviewEval(out, {"o.r-1": 3.0}, codes={"o.r-2": 2}, batch=2)
    rc = cli.cmd_run(
        _args(corpus, out, "--budget-usd", "1"),
        budget=SoftBudget(1.0, ask=lambda p: "y"),
        execute=fake,
        spawn=fake.spawn,
    )
    assert rc == 2 and not fake.interrupted
