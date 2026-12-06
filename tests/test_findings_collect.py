"""`findings.sources`, `findings.store`, `findings.collect` (devtools#22)."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from findings import check as fc
from findings import collect, sources, store

TODAY = dt.date(2026, 12, 6)


def _db(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE attempts (id INTEGER PRIMARY KEY, task_id TEXT, timestamp TEXT,
            success INTEGER, duration_seconds REAL, error TEXT, error_code TEXT);
        CREATE TABLE phase_waivers (id INTEGER PRIMARY KEY, task_id TEXT, phase TEXT,
            waived_outcome TEXT, reason TEXT, actor TEXT, timestamp TEXT, provenance TEXT);
        CREATE TABLE waivers_applied (id INTEGER PRIMARY KEY, task_id TEXT, namespace TEXT,
            waiver_class TEXT, sanction TEXT, removed TEXT, retained TEXT, lifecycle TEXT,
            baseline_sha TEXT, timestamp TEXT);
        INSERT INTO attempts VALUES
            (1, 'TASK-001', '2026-12-01T10:00:00', 0, 1, 'tests red', 'TEST_FAILURE'),
            (2, 'TASK-001', '2026-12-01T10:05:00', 1, 1, NULL, NULL),
            (3, 'TASK-002', '2026-12-01T11:00:00', 0, 1, 'review said no', 'REVIEW_REJECTED'),
            (4, 'TASK-003', '2026-12-02T11:00:00', 0, 1, 'review again', 'REVIEW_REJECTED');
        INSERT INTO phase_waivers VALUES
            (1, 'TASK-004', 'lint', 'fail', 'flaky linter', 'andrei', '2026-12-03T09:00:00+00:00', NULL);
        INSERT INTO waivers_applied VALUES
            (1, 'TASK-005', 'ns', 'characterisation', 'owner', '', '', 'active', 'abc', '2026-12-03T10:00:00Z');
        """
    )
    conn.commit()
    conn.close()
    return path


def test_spec_runner_db_takes_last_failed_attempt_and_waivers(tmp_path: Path) -> None:
    obs = list(sources.spec_runner_db(_db(tmp_path / "s.db"), "o/spec-runner"))
    signals = sorted(o.signal or "" for o in obs)
    assert signals == [
        "error_code=REVIEW_REJECTED",
        "error_code=REVIEW_REJECTED",
        "phase_waiver=lint:fail",
        "waiver_applied=characterisation",
    ]  # TASK-001 ended green: its failed first attempt is not a finding
    rejected = [o for o in obs if o.signal == "error_code=REVIEW_REJECTED"]
    assert {o.stage for o in rejected} == {"review"}
    assert len({o.fingerprint for o in rejected}) == 1  # one finding, two occurrences
    assert all(o.observed_at.endswith(("+00:00", "Z")) for o in obs)


def test_missing_db_or_tables_yield_nothing(tmp_path: Path) -> None:
    sqlite3.connect(tmp_path / "empty.db").close()
    assert list(sources.spec_runner_db(tmp_path / "empty.db", "o/r")) == []
    assert list(sources.spec_runner_db(tmp_path / "none.db", "o/r")) == []


def test_edge_journals_keep_only_decisions_against_findings(tmp_path: Path) -> None:
    run = tmp_path / "runs" / "r1"
    run.mkdir(parents=True)
    rows = [
        {"key": ["n", "e", "EC-03"], "kind": "option", "answer": "fix", "wave": 1},
        {"key": ["n", "e", "EC-03"], "kind": "override", "answer": "accept", "wave": 1},
        "not json",
        {
            "key": ["n2", "e2", "EC-03"],
            "kind": "disagree",
            "answer": "wrong",
            "wave": 2,
        },
    ]
    (run / "edge-decisions.jsonl").write_text(
        "\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows),
        encoding="utf-8",
    )
    obs = list(sources.edge_journals(tmp_path / "runs"))
    assert [o.signal for o in obs] == [
        "edge-check.EC-03.override",
        "edge-check.EC-03.disagree",
    ]
    assert [o.source for o in obs] == ["edge-journal:r1:2", "edge-journal:r1:4"]


def test_dfl_history_groups_by_normalised_cause(tmp_path: Path) -> None:
    hist = tmp_path / "failures" / "k1" / "history.jsonl"
    hist.parent.mkdir(parents=True)
    recs = [
        {
            "command": "run",
            "exit_code": 2,
            "time": "2026-12-01T00:00:00Z",
            "cause": "PR #12 not found",
            "cwd_repo": "o/r",
        },
        {
            "command": "run",
            "exit_code": 2,
            "time": "2026-12-02T00:00:00Z",
            "cause": "PR #99 not found",
            "cwd_repo": "o/r",
        },
    ]
    hist.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")
    obs = list(sources.dfl_history(tmp_path / "failures"))
    assert len(obs) == 2
    assert obs[0].fingerprint == obs[1].fingerprint


REPORT_ISSUE = {
    "number": 30,
    "title": "[dfl-report] run: no run (fp abc123def456)",
    "labels": [
        {"name": "finding"},
        {"name": "kind:problem"},
        {"name": "scope:product"},
        {"name": "product:my-app"},
    ],
    "body": "**Command:** ...",
    "created_at": "2026-12-05T10:00:00Z",
    "html_url": "https://github.com/o/dev-tools/issues/30",
}
FORM_ISSUE = {
    "number": 31,
    "title": "[finding] retry push",
    "labels": [{"name": "finding"}],
    "body": "### Kind\n\nopportunity\n\n### Scope\n\ndarkfactory\n\n### Repository\n\nDarkFactory-polygon/spec-runner\n\n### What was observed\n\npush is not retried\n\n### References\n\n_No response_",
    "created_at": "2026-12-05T11:00:00Z",
    "html_url": "https://github.com/o/dev-tools/issues/31",
}


def test_finding_issues_read_labels_and_form_fields() -> None:
    calls: list[list[str]] = []

    def api(args: list[str]) -> str:
        calls.append(args)
        return json.dumps(
            [REPORT_ISSUE, FORM_ISSUE, {"number": 32, "pull_request": {}}]
        )

    report, form = list(sources.finding_issues("o/dev-tools", api))
    assert (report.scope, report.product, report.component) == (
        "product",
        "my-app",
        "product",
    )
    assert report.title == "[dfl-report] run: no run"
    assert (form.kind, form.scope, form.product) == ("opportunity", "darkfactory", None)
    assert form.component == "spec-runner"
    assert form.symptom == "push is not retried"
    assert len(calls) == 1


# --- store ----------------------------------------------------------------


@pytest.fixture()
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    (root / "findings").mkdir(parents=True)
    (root / "findings" / "README.md").write_text("# schema\n", encoding="utf-8")
    return root


def _all(tmp_path: Path) -> list[sources.Observation]:
    return list(sources.spec_runner_db(_db(tmp_path / "s.db"), "o/spec-runner"))


def test_apply_writes_valid_findings_and_is_idempotent(
    vault: Path, tmp_path: Path
) -> None:
    obs = _all(tmp_path)
    first = store.apply(vault, obs, TODAY)
    assert first.new == ["F-2026-0001", "F-2026-0002", "F-2026-0003"]
    assert first.occurrences == 4
    assert fc.check(vault) == []
    second = store.apply(vault, obs, TODAY)
    assert not second.changed()
    assert second.skipped == 4


def test_new_occurrence_of_resolved_finding_reopens_it(
    vault: Path, tmp_path: Path
) -> None:
    obs = _all(tmp_path)
    store.apply(vault, obs[:1], TODAY)
    path = vault / "findings" / "F-2026-0001.md"
    text = path.read_text(encoding="utf-8")
    text = (
        text.replace("status: new", "status: resolved")
        .replace("resolved_by: null", "resolved_by: o/spec-runner#9")
        .replace("severity: null", "severity: minor")
        .replace("remedy_type: null", "remedy_type: prompt")
    )
    path.write_text(text, encoding="utf-8")
    again = [
        o
        for o in obs
        if o.fingerprint == obs[0].fingerprint and o.source != obs[0].source
    ]
    summary = store.apply(vault, again, TODAY)
    assert summary.reopened == ["F-2026-0001"]
    assert "status: new" in path.read_text(encoding="utf-8")
    assert fc.check(vault) == []


def test_occurrences_are_appended_not_rewritten(vault: Path, tmp_path: Path) -> None:
    occ = vault / "findings" / "_occurrences.jsonl"
    occ.write_text('{"keep": 1}', encoding="utf-8")  # no trailing newline
    store.apply(vault, _all(tmp_path)[:1], TODAY)
    lines = occ.read_text(encoding="utf-8").splitlines()
    assert lines[0] == '{"keep": 1}'
    assert len(lines) == 2


def test_ids_continue_after_existing(vault: Path, tmp_path: Path) -> None:
    obs = _all(tmp_path)
    store.apply(vault, obs[:1], TODAY)
    summary = store.apply(vault, obs[2:], TODAY)
    assert summary.new == ["F-2026-0002", "F-2026-0003"]


# --- collect --------------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
    )


def test_main_collects_from_workspace_and_passes_check(
    vault: Path, tmp_path: Path, capsys
) -> None:
    _git(vault, "init", "-q", "-b", "main")
    ws = tmp_path / "ws"
    (ws / "spec-runner" / "spec").mkdir(parents=True)
    _db(ws / "spec-runner" / "spec" / ".executor-state.db")
    assert collect.main(["--vault", str(vault), "--workspace", str(ws)]) == 0
    assert "new 3" in capsys.readouterr().out
    assert len(list((vault / "findings").glob("F-*.md"))) == 3


@pytest.mark.parametrize(
    "spec", ["no-equals", "=p.db", "o/r=", "noslash=p.db", "o/=p.db", "o/r/x=p.db"]
)
def test_malformed_spec_runner_db_is_a_usage_error(
    vault: Path, spec: str, capsys
) -> None:
    with pytest.raises(SystemExit) as exc:
        collect.main(["--vault", str(vault), "--spec-runner-db", spec])
    assert exc.value.code == 2
    assert "OWNER/NAME=PATH" in capsys.readouterr().err


def test_main_refuses_non_git_vault(tmp_path: Path) -> None:
    assert collect.main(["--vault", str(tmp_path)]) == 2


def test_broken_source_is_skipped(
    vault: Path, tmp_path: Path, capsys, monkeypatch
) -> None:
    _git(vault, "init", "-q", "-b", "main")

    def boom(repo: str):
        raise RuntimeError("no network")

    monkeypatch.setattr(sources, "finding_issues", boom)
    assert collect.main(["--vault", str(vault), "--issues", "o/r"]) == 0
    assert "issues: skipped: no network" in capsys.readouterr().err


def test_open_pr_commits_on_a_branch(vault: Path) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], cwd: Path) -> subprocess.CompletedProcess:
        calls.append(argv)
        out = "main\n" if argv[:2] == ["git", "rev-parse"] else "https://x/pull/5\n"
        return subprocess.CompletedProcess(argv, 0, out, "")

    summary = store.Summary(new=["F-2026-0001"], occurrences=1)
    now = dt.datetime(2026, 12, 6, 9, 30, tzinfo=dt.UTC)
    assert collect.open_pr(vault, summary, now, run) == "https://x/pull/5"
    assert calls[1] == ["git", "switch", "-c", "findings/2026-12-06-0930"]
    assert calls[-1][:3] == ["gh", "pr", "create"]
    assert "F-2026-0001" in calls[-1][calls[-1].index("--body") + 1]
