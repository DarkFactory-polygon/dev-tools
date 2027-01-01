"""`findings.collect`: a `--spec-runner-db` path that is not a file (DFY-87)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from findings import collect
from tests.test_findings_collect import _db


@pytest.fixture()
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    (root / "findings").mkdir(parents=True)
    (root / "findings" / "README.md").write_text("# schema\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(root), "init", "-q", "-b", "main"],
        check=True,
        capture_output=True,
    )
    return root


def test_missing_db_is_reported_and_skipped(
    vault: Path, tmp_path: Path, capsys
) -> None:
    missing = tmp_path / "no" / "such" / "file.db"
    code = collect.main(["--vault", str(vault), "--spec-runner-db", f"o/r={missing}"])
    assert code == 0
    out, err = capsys.readouterr()
    assert "new 0" in out
    assert f"findings.collect: spec-runner db {missing}: skipped: " in err
    assert len(err.strip().splitlines()) == 1


def test_directory_as_db_is_reported(vault: Path, tmp_path: Path, capsys) -> None:
    code = collect.main(["--vault", str(vault), "--spec-runner-db", f"o/r={tmp_path}"])
    assert code == 0
    err = capsys.readouterr().err
    assert f"spec-runner db {tmp_path}: skipped: " in err


def test_missing_db_does_not_stop_a_good_one(
    vault: Path, tmp_path: Path, capsys
) -> None:
    good = _db(tmp_path / "good.db")
    missing = tmp_path / "typo.db"
    code = collect.main(
        [
            "--vault",
            str(vault),
            "--spec-runner-db",
            f"o/missing={missing}",
            "--spec-runner-db",
            f"o/good={good}",
        ]
    )
    assert code == 0
    out, err = capsys.readouterr()
    assert "new 3" in out
    assert len(list((vault / "findings").glob("F-*.md"))) == 3
    lines = err.strip().splitlines()
    assert len(lines) == 1
    assert f"spec-runner db {missing}: skipped: " in lines[0]
    assert str(good) not in err


def test_good_db_prints_nothing_on_stderr(vault: Path, tmp_path: Path, capsys) -> None:
    good = _db(tmp_path / "good.db")
    code = collect.main(["--vault", str(vault), "--spec-runner-db", f"o/r={good}"])
    assert code == 0
    out, err = capsys.readouterr()
    assert "new 3" in out
    assert err == ""
