"""DFY-85: клон без локальной default-ветки не роняет salvage-скан.

Человек работает на фиче и снёс локальный `main`; `origin/main` на месте.
Раньше `scan_branches` звал `merge-base --is-ancestor … refs/heads/main`,
git падал с exit 128, и скан всего флота кончался exit 2.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

import salvage_scan
from salvage_scan import (
    GitError,
    default_branch,
    scan_branches,
    scan_repo,
    scan_unpushed,
)

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}

NOW = time.time()


def run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env=GIT_ENV,
        check=True,
    )
    return proc.stdout.strip()


def commit(repo: Path, fname: str, msg: str) -> None:
    (repo / fname).write_text(f"{msg}\n")
    run_git(repo, "add", fname)
    run_git(repo, "commit", "-q", "-m", msg)


def make_clone_without_local_main(tmp: Path) -> Path:
    """Клон: `merged` влита в origin/main, `unmerged` — нет; локального main нет."""
    src = tmp / "src"
    src.mkdir()
    run_git(src, "init", "-q", "-b", "main")
    commit(src, "README.md", "seed")
    origin = tmp / "origin.git"
    run_git(tmp, "clone", "-q", "--bare", str(src), str(origin))
    repo = tmp / "repo"
    run_git(tmp, "clone", "-q", str(origin), str(repo))

    run_git(repo, "switch", "-q", "-c", "merged")
    commit(repo, "merged.txt", "merged work")
    run_git(repo, "switch", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge merged", "merged")
    run_git(repo, "push", "-q", "origin", "main")

    run_git(repo, "switch", "-q", "-c", "unmerged")
    commit(repo, "unmerged.txt", "unmerged work")
    run_git(repo, "branch", "-q", "-D", "main")

    assert default_branch(repo) == "main"
    assert run_git(repo, "branch", "--list", "main") == ""
    assert run_git(repo, "rev-parse", "--verify", "-q", "refs/remotes/origin/main")
    return repo


def test_scan_repo_reports_only_unmerged_branch(tmp_path: Path) -> None:
    repo = make_clone_without_local_main(tmp_path)
    findings = scan_repo(repo, now=NOW, pr_heads=set(), lock_age_s=3600)
    assert [(f.klass, f.obj) for f in findings] == [("branch-no-pr", "unmerged")]


def test_scan_repo_respects_open_pr_without_local_main(tmp_path: Path) -> None:
    repo = make_clone_without_local_main(tmp_path)
    findings = scan_repo(repo, now=NOW, pr_heads={"unmerged"}, lock_age_s=3600)
    assert findings == []


def test_scan_unpushed_without_local_main_is_empty(tmp_path: Path) -> None:
    repo = make_clone_without_local_main(tmp_path)
    assert scan_unpushed(repo, "main", now=NOW) == []


def test_other_git_errors_still_raise(tmp_path: Path) -> None:
    repo = make_clone_without_local_main(tmp_path)
    # Ни локальной, ни remote-цели: это не случай DFY-85, молчать нельзя.
    with pytest.raises(GitError):
        scan_branches(repo, "no-such-default", now=NOW, pr_heads=set())


def make_clone_with_unpushed_main(tmp: Path) -> Path:
    """Обычный клон: локальный main на два коммита впереди origin/main."""
    src = tmp / "src"
    src.mkdir()
    run_git(src, "init", "-q", "-b", "main")
    commit(src, "README.md", "seed")
    origin = tmp / "origin.git"
    run_git(tmp, "clone", "-q", "--bare", str(src), str(origin))
    repo = tmp / "repo"
    run_git(tmp, "clone", "-q", str(origin), str(repo))
    commit(repo, "a.txt", "unpushed one")
    commit(repo, "b.txt", "unpushed two")
    return repo


def fail_local_ref_check(monkeypatch: pytest.MonkeyPatch, ref: str) -> None:
    """Проверка `ref` падает с exit 128; остальные вызовы git — настоящие."""
    real = salvage_scan._run_git

    def fake(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        if args[:1] == ("rev-parse",) and args[-1] == ref:
            return subprocess.CompletedProcess(
                ["git", *args], 128, "", "fatal: simulated failure"
            )
        return real(repo, *args)

    monkeypatch.setattr(salvage_scan, "_run_git", fake)


def test_scan_unpushed_local_ref_check_failure_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_clone_with_unpushed_main(tmp_path)
    assert [f.klass for f in scan_unpushed(repo, "main", now=NOW)]  # без сбоя — находка
    fail_local_ref_check(monkeypatch, "refs/heads/main")
    with pytest.raises(GitError):
        scan_unpushed(repo, "main", now=NOW)


def test_scan_branches_local_ref_check_failure_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_clone_with_unpushed_main(tmp_path)
    run_git(repo, "branch", "-q", "feature")
    fail_local_ref_check(monkeypatch, "refs/heads/main")
    with pytest.raises(GitError):
        scan_branches(repo, "main", now=NOW, pr_heads=set())
