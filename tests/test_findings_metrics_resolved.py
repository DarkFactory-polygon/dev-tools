"""`resolved_at` for every form of a top-level `status: resolved` (DFY-90)."""

from __future__ import annotations

import datetime as dt
import subprocess
from pathlib import Path

import pytest

from findings import metrics as m
from findings import sources, store

UTC = dt.UTC


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    (root / "findings").mkdir(parents=True)
    _git(root, "2026-12-01T00:00:00+00:00", "init", "-q", "-b", "main")
    store.apply(root, [_obs()], dt.date(2026, 12, 6))
    _git(root, "2026-12-06T00:00:00+00:00", "add", ".")
    _git(root, "2026-12-06T00:00:00+00:00", "commit", "-qm", "new")
    return root


def _git(vault: Path, date: str, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-C",
            str(vault),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
        env={
            "GIT_AUTHOR_DATE": date,
            "GIT_COMMITTER_DATE": date,
            "PATH": "/usr/bin:/bin",
        },
    )


def _obs() -> sources.Observation:
    return sources.Observation(
        source="s:1",
        observed_at="2026-12-01T00:00:00+00:00",
        reported_by="collector:spec-runner-db",
        kind="problem",
        scope="darkfactory",
        product=None,
        component="spec-runner",
        stage="runtime",
        signal="sig1",
        title="t1",
        symptom="s1",
        evidence=("e",),
    ).with_fingerprint("1")


def _path(vault: Path) -> Path:
    return vault / "findings" / "F-2026-0001.md"


def _edit(vault: Path, old: str, new: str, date: str) -> None:
    path = _path(vault)
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    _git(vault, date, "commit", "-qam", "edit")


def _resolved_at(vault: Path) -> dt.datetime | None:
    i = m.Inputs()
    m.load_findings(vault, i)
    (rec,) = i.findings
    assert rec.status == "resolved"
    return rec.resolved_at


@pytest.mark.parametrize(
    "line",
    [
        "status: resolved",
        "status: 'resolved'",
        'status: "resolved"',
        "status: resolved  # PR 12",
    ],
)
def test_resolved_at_for_every_form_of_the_status(vault: Path, line: str) -> None:
    _edit(vault, "\nstatus: new\n", f"\n{line}\n", "2026-12-07T08:00:00+00:00")
    assert _resolved_at(vault) == dt.datetime(2026, 12, 7, 8, tzinfo=UTC)


def test_another_status_does_not_match(vault: Path) -> None:
    _edit(
        vault,
        "\nstatus: new\n",
        "\nstatus: resolved-later\n",
        "2026-12-07T08:00:00+00:00",
    )
    assert m._resolved_at(vault, _path(vault), m._git) is None


def test_indented_cause_status_does_not_move_the_time(vault: Path) -> None:
    _edit(vault, "\nstatus: new\n", "\nstatus: resolved\n", "2026-12-07T08:00:00+00:00")
    _edit(
        vault,
        "  status: unknown\n",
        "  status: resolved\n",
        "2026-12-20T10:00:00+00:00",
    )
    assert "\n  status: resolved\n" in _path(vault).read_text(encoding="utf-8")
    assert _resolved_at(vault) == dt.datetime(2026, 12, 7, 8, tzinfo=UTC)


@pytest.mark.parametrize("line", ["status: resolved", 'status: "resolved"'])
def test_status_line_in_the_body_does_not_move_the_time(vault: Path, line: str) -> None:
    _edit(vault, "\nstatus: new\n", "\nstatus: resolved\n", "2026-12-07T08:00:00+00:00")
    path = _path(vault)
    text = path.read_text(encoding="utf-8")
    path.write_text(f"{text.rstrip()}\n\nExample:\n\n{line}\n", encoding="utf-8")
    _git(vault, "2027-01-02T10:00:00+00:00", "commit", "-qam", "body")
    assert _resolved_at(vault) == dt.datetime(2026, 12, 7, 8, tzinfo=UTC)


def test_resolved_again_after_reopening_takes_the_latest_time(vault: Path) -> None:
    _edit(vault, "\nstatus: new\n", "\nstatus: resolved\n", "2026-12-07T08:00:00+00:00")
    _edit(vault, "\nstatus: resolved\n", "\nstatus: new\n", "2026-12-10T08:00:00+00:00")
    _edit(
        vault, "\nstatus: new\n", "\nstatus: 'resolved'\n", "2026-12-12T08:00:00+00:00"
    )
    _edit(
        vault,
        "\nstatus: 'resolved'\n",
        "\nstatus: resolved  # PR 12\n",
        "2026-12-20T08:00:00+00:00",
    )
    assert _resolved_at(vault) == dt.datetime(2026, 12, 12, 8, tzinfo=UTC)


@pytest.mark.parametrize("separator", ["\u2028", "\u0085", "\x0c", "\r"])
def test_a_date_in_the_body_is_not_a_commit(vault: Path, separator: str) -> None:
    _edit(vault, "\nstatus: new\n", "\nstatus: resolved\n", "2026-12-07T08:00:00+00:00")
    line = f"\nstatus: example{separator}2027-01-02\n"
    _path(vault).write_bytes(_path(vault).read_bytes() + line.encode())
    _git(vault, "2027-01-02T10:00:00+00:00", "commit", "-qam", "body")
    assert _resolved_at(vault) == dt.datetime(2026, 12, 7, 8, tzinfo=UTC)


def test_an_old_revision_that_is_not_utf8_does_not_stop_the_load(vault: Path) -> None:
    path = _path(vault)
    good = path.read_bytes()
    other = good.replace(b"F-2026-0001", b"F-2026-0002")
    path.with_name("F-2026-0002.md").write_bytes(other)
    path.write_bytes(good + b"\n\xff\n")
    _git(vault, "2026-12-06T10:00:00+00:00", "add", ".")
    _git(vault, "2026-12-06T10:00:00+00:00", "commit", "-qm", "not UTF-8")
    path.write_bytes(good.replace(b"\nstatus: new\n", b"\nstatus: resolved\n"))
    _git(vault, "2026-12-07T08:00:00+00:00", "commit", "-qam", "resolved")
    i = m.Inputs()
    m.load_findings(vault, i)
    assert [f.id for f in i.findings] == ["F-2026-0001", "F-2026-0002"]
    assert i.findings[0].resolved_at == dt.datetime(2026, 12, 7, 8, tzinfo=UTC)
