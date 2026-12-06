"""Metrics report v1 (devtools#23): fixture inputs, numbers checked by hand."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from findings import metrics as m
from findings import sources, store

DEC = m.Period.month("2026-12")
PROJECT = {"o/spec-runner", "o/dev-tools"}
DARK, APP = "darkfactory", "product:app"


def t(month: int, day: int, hour: int = 0) -> dt.datetime:
    return dt.datetime(2026, month, day, hour, tzinfo=dt.UTC)


def att(group, task, at, ok, sec=0.0, cost=None, code=None, reviewed=False):
    return m.Attempt(group, task, at, ok, sec, cost, code, reviewed)


def fr(
    fid,
    group,
    kind,
    stage,
    status,
    observed,
    resolved=None,
    cause="unknown",
    regression="none",
    occ=(),
):
    return m.FindingRec(
        fid,
        group,
        kind,
        stage,
        status,
        observed,
        resolved,
        cause,
        regression,
        tuple(occ),
    )


@pytest.fixture
def inp() -> m.Inputs:
    i = m.Inputs()
    i.attempts = [
        att(DARK, "T1", t(12, 1), False, 600, 1.0, "TEST_FAILURE"),
        att(DARK, "T1", t(12, 1, 1), True, 1200, 2.0),
        att(DARK, "T2", t(12, 2), True, 1800, 0.5, reviewed=True),
        att(DARK, "T3", t(12, 3), False, 60, None, "REVIEW_REJECTED", reviewed=True),
        att(DARK, "T4", t(11, 30), False),
        att(DARK, "T4", t(12, 1), True),
        att(APP, "T5", t(12, 5), True, 3600, 4.0),
    ]
    i.phase_runs = [m.Event(DARK, t(12, d), "lint") for d in (1, 2, 3)]
    i.waivers = [m.Event(DARK, t(12, 2), "lint")]
    i.edge_decisions = [
        m.Event(DARK, t(12, 4), "override"),
        m.Event(DARK, t(12, 4), "option"),
        m.Event(m.UNATTRIBUTED, t(12, 6), "own"),
    ]
    i.merges = [
        m.Event(DARK, t(12, 5), "human"),
        m.Event(DARK, t(12, 6), "agent"),
        m.Event(DARK, t(12, 7), "agent"),
        m.Event(APP, t(12, 8), "agent"),
    ]
    i.findings = [
        fr("F1", DARK, "problem", "runtime", "new", t(12, 2), occ=[t(12, 2)]),
        fr(
            "F2",
            DARK,
            "problem",
            "execute",
            "resolved",
            t(11, 1),
            resolved=t(12, 4),
            occ=[t(11, 1), t(12, 3)],
        ),
        fr("F3", APP, "opportunity", "runtime", "triaged", t(12, 5), occ=[t(12, 5)]),
        fr(
            "F4",
            DARK,
            "problem",
            "execute",
            "accepted",
            t(10, 1),
            cause="confirmed",
            regression="case:review/r1",
        ),
    ]
    return i


def test_headline_counts_decisions_waivers_and_human_merges(inp: m.Inputs) -> None:
    assert m.headline(inp, DEC, "all") == m.Ratio(5, 4)  # 3 + 1 + 1 over 4
    assert m.headline(inp, DEC, DARK) == m.Ratio(4, 3)
    assert m.headline(inp, DEC, APP) == m.Ratio(0, 1)
    assert m.headline(inp, DEC.previous(), "all") == m.Ratio(0, 0)


def test_task_metrics(inp: m.Inputs) -> None:
    assert m.first_pass_yield(inp, DEC, DARK) == m.Ratio(1, 3)  # T4 started in Nov
    assert m.first_pass_yield(inp, DEC, "all") == m.Ratio(2, 4)
    assert m.attempts_per_success(inp, DEC, DARK) == m.Ratio(5, 3)
    assert m.cost_per_success(inp, DEC, DARK) == m.Ratio(3.5, 3)
    assert m.hours_per_success(inp, DEC, DARK) == m.Ratio(1.0, 3)
    assert m.review_rejection(inp, DEC, "all") == m.Ratio(1, 2)
    assert m.gate_override(inp, DEC, DARK, "lint") == m.Ratio(1, 3)


def test_finding_metrics(inp: m.Inputs) -> None:
    assert m.escape_rate(inp, DEC, "all") == m.Ratio(1, 1)  # F1 at runtime
    assert m.recurrence(inp, DEC, "all") == m.Ratio(1, 3)  # F2 seen in Nov too
    assert m.untriaged(inp, DEC, "all") == m.Ratio(1, 3)
    assert m.regression_coverage(inp, DEC, "all") == m.Ratio(1, 1)
    ages = m.open_by_age(inp, t(12, 10), "all")
    assert ages == [("< 7 d", 1), ("7-30 d", 1), ("30-90 d", 1), ("> 90 d", 0)]
    assert m.days_to_resolve(inp, DEC, "all") == [33.0]
    # On Dec 3 F2 was still open: resolved later counts as open then.
    assert sum(n for _, n in m.open_by_age(inp, t(12, 3), DARK)) == 3


def test_trend_needs_min_n_on_both_sides() -> None:
    small = m.Row("P", "x", "all", m.Ratio(1, 2), m.Ratio(1, 30), "percent")
    assert small.trend == "n < 20"
    big = m.Row("P", "x", "all", m.Ratio(15, 20), m.Ratio(10, 20), "percent")
    assert big.trend == "+25 pp"
    ratio = m.Row("P", "x", "all", m.Ratio(30, 20), m.Ratio(20, 20), "ratio")
    assert ratio.trend == "+0.50"


def test_period_and_groups() -> None:
    assert m.Period.month("2026-12").end == t(12, 1).replace(year=2027, month=1)
    assert m.Period.month("2026-01").previous().label == "2025-12"
    assert m.group_of("O/Spec-Runner", PROJECT) == DARK
    assert m.group_of("devtools", PROJECT) == DARK  # clone dir of o/dev-tools
    assert m.group_of("me/My App", PROJECT) == "product:my-app"


def test_render_has_numbers_and_gaps(inp: m.Inputs) -> None:
    inp.read = ["vault findings"]
    text = m.render(inp, DEC, t(12, 10))
    assert text.startswith("---\ntitle: Metrics 2026-12\n")
    assert "| human touches per merged change | all | 5 | 4 | 1.25 | n < 20 |" in text
    assert "| first-pass yield | darkfactory | 1 | 3 | 33% | n < 20 |" in text
    assert "| gate override rate: lint | darkfactory | 1 | 3 | 33% | n < 20 |" in text
    assert "| all | 1 | 33.0 | 33.0 |" in text
    assert "devtools#24" in text and "devtools#25" in text
    assert "Sources read: vault findings." in text


# --- loaders ---------------------------------------------------------------------


def test_load_db_reads_old_schema_without_cost_columns(tmp_path: Path) -> None:
    db = tmp_path / "s.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE attempts (id INTEGER PRIMARY KEY, task_id TEXT, timestamp TEXT,
            success INTEGER, duration_seconds REAL, error TEXT, error_code TEXT);
        INSERT INTO attempts VALUES
            (1, 'A', '2026-12-01T10:00:00', 0, 5, 'x', 'REVIEW_REJECTED'),
            (2, 'A', 'garbage', 1, 5, NULL, NULL);
        CREATE TABLE phase_results (id INTEGER PRIMARY KEY, task_id TEXT, phase TEXT,
            outcome TEXT, detail TEXT, timestamp TEXT);
        INSERT INTO phase_results VALUES (1, 'A', 'tests', 'pass', NULL, '2026-12-01T10:00:00Z');
        """
    )
    conn.commit()
    conn.close()
    i = m.Inputs()
    m.load_db(db, "o/spec-runner", PROJECT, i)
    assert [(a.task, a.cost, a.reviewed) for a in i.attempts] == [
        ("o/spec-runner:A", None, True)
    ]
    assert i.phase_runs == [m.Event(DARK, t(12, 1, 10), "tests")]
    assert i.waivers == []
    m.load_db(tmp_path / "missing.db", "o/x", PROJECT, i)
    assert any("not found" in n for n in i.notes)


def test_load_edge_groups_by_target_origin(tmp_path: Path) -> None:
    for run, target in (("r1", "/t/sr"), ("r2", None)):
        d = tmp_path / run
        d.mkdir()
        if target:
            (d / "run.json").write_text(json.dumps({"target_dir": target}))
        rows = [{"kind": "override"}, {"kind": "option"}, "junk", {"x": 1}]
        (d / "edge-decisions.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\nnot json\n"
        )
    i = m.Inputs()
    m.load_edge(
        tmp_path, PROJECT, i, remote=lambda p: "git@github.com:o/spec-runner.git"
    )
    assert sorted((e.group, e.label) for e in i.edge_decisions) == [
        (DARK, "option"),
        (DARK, "override"),
        (m.UNATTRIBUTED, "option"),
        (m.UNATTRIBUTED, "override"),
    ]


def test_load_merges_with_and_without_agent_login() -> None:
    calls: list[str] = []

    def api(args: list[str]) -> str:
        calls.append(args[0])
        if args[0].startswith("search/"):
            return json.dumps(
                {
                    "items": [
                        {
                            "number": 1,
                            "pull_request": {"merged_at": "2026-12-02T10:00:00Z"},
                        },
                        {
                            "number": 2,
                            "pull_request": {"merged_at": "2026-12-03T10:00:00Z"},
                        },
                        {"number": 3, "pull_request": {}},
                    ]
                }
            )
        login = "bot" if args[0].endswith("/1") else "Andrei"
        return json.dumps({"merged_by": {"login": login}})

    i = m.Inputs()
    m.load_merges(["o/dev-tools"], DEC, PROJECT, i, "Bot", api)
    assert [e.label for e in i.merges] == ["agent", "human"]
    assert "merged:2026-12-01..2026-12-31" in calls[0]
    j = m.Inputs()
    m.load_merges(["me/app"], DEC, PROJECT, j, None, api)
    assert [(e.group, e.label) for e in j.merges] == [(APP, ""), (APP, "")]
    assert any("--agent-login" in n for n in j.notes)


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    (root / "findings").mkdir(parents=True)
    return root


def _obs(n: int, scope: str = "darkfactory") -> sources.Observation:
    return sources.Observation(
        source=f"s:{n}",
        observed_at=f"2026-12-0{n}T00:00:00+00:00",
        reported_by="collector:spec-runner-db",
        kind="problem",
        scope=scope,
        product="app" if scope == "product" else None,
        component="product" if scope == "product" else "spec-runner",
        stage="runtime",
        signal=f"sig{n}",
        title=f"t{n}",
        symptom=f"s{n}",
        evidence=("e",),
    ).with_fingerprint(str(n))


def test_load_findings_reads_files_occurrences_and_resolution(vault: Path) -> None:
    store.apply(vault, [_obs(1), _obs(2, "product")], dt.date(2026, 12, 6))
    path = vault / "findings" / "F-2026-0001.md"
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("status: new", "status: resolved"), encoding="utf-8")
    (vault / "findings" / "F-2026-0009.md").write_text("no frontmatter\n")
    seen: list[list[str]] = []

    def git(argv: list[str], cwd: Path) -> str:
        seen.append(argv)
        return "2026-12-05T00:00:00+00:00\n"

    i = m.Inputs()
    m.load_findings(vault, i, git)
    by_id = {f.id: f for f in i.findings}
    assert by_id["F-2026-0001"].resolved_at == t(12, 5)
    assert by_id["F-2026-0001"].occurrences == (t(12, 1),)
    assert by_id["F-2026-0002"].group == APP
    assert by_id["F-2026-0002"].resolved_at is None
    assert len(seen) == 1 and seen[0][-1] == "findings/F-2026-0001.md"
    assert any("F-2026-0009.md" in n for n in i.notes)


def test_resolved_at_from_real_git_history(vault: Path) -> None:
    def g(*args: str) -> None:
        subprocess.run(
            [
                "git",
                "-C",
                str(vault),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                *args,
            ],
            check=True,
            capture_output=True,
            env={
                "GIT_COMMITTER_DATE": "2026-12-07T08:00:00+00:00",
                "PATH": "/usr/bin:/bin",
            },
        )

    g("init", "-q", "-b", "main")
    store.apply(vault, [_obs(1)], dt.date(2026, 12, 6))
    g("add", ".")
    g("commit", "-qm", "new")
    path = vault / "findings" / "F-2026-0001.md"
    path.write_text(path.read_text().replace("status: new", "status: resolved"))
    g("commit", "-qam", "resolve")
    i = m.Inputs()
    m.load_findings(vault, i)
    assert i.findings[0].resolved_at == t(12, 7, 8)


def test_main_writes_the_month_report(vault: Path, tmp_path: Path, capsys) -> None:
    subprocess.run(["git", "init", "-q", str(vault)], check=True)
    store.apply(vault, [_obs(1)], dt.date(2026, 12, 6))
    rc = m.main(
        [
            "--vault",
            str(vault),
            "--month",
            "2026-12",
            "--project",
            "o/spec-runner",
            "--no-merges",
        ]
    )
    assert rc == 0
    out = vault / "runs" / "metrics" / "2026-12.md"
    assert str(out) in capsys.readouterr().out
    text = out.read_text(encoding="utf-8")
    assert "| escape rate | all | 1 | 1 | 100% | n < 20 |" in text


def test_main_refuses_bad_month_and_non_git_vault(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        m.main(["--vault", str(tmp_path), "--month", "2026-13"])
    assert exc.value.code == 2
    assert (
        m.main(["--vault", str(tmp_path), "--month", "2026-12", "--project", "o/x"])
        == 2
    )
