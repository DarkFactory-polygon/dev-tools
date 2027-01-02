"""DFY-92: stale-lock ищется не только в корне git-папки, но и под refs/ и worktrees/.

Замок ветки (`refs/heads/topic.lock`) ломает каждое следующее обновление
этой ветки, `worktrees/<name>/index.lock` — коммиты в том worktree.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from salvage_scan import scan_locks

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
LIMIT = 3600


def run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env=GIT_ENV,
        check=True,
    )
    return proc.stdout.strip()


def make_repo(tmp: Path) -> Path:
    repo = tmp / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("seed\n")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "seed")
    return repo


def put_lock(path: Path, *, age: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    ts = NOW - age
    os.utime(path, (ts, ts))
    return path


def stale_objects(repo: Path) -> list[str]:
    findings = scan_locks(repo, now=NOW, lock_age_s=LIMIT)
    assert {f.klass for f in findings} <= {"stale-lock"}
    return [f.obj for f in findings]


def test_old_branch_lock_in_refs_heads_is_reported(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    put_lock(repo / ".git" / "refs" / "heads" / "topic.lock", age=2 * LIMIT)
    assert stale_objects(repo) == ["refs/heads/topic.lock"]


def test_old_lock_in_nested_branch_folder_is_reported(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    put_lock(repo / ".git" / "refs" / "heads" / "feature" / "x.lock", age=2 * LIMIT)
    assert stale_objects(repo) == ["refs/heads/feature/x.lock"]


def test_old_index_lock_of_worktree_is_reported(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    run_git(repo, "worktree", "add", "-q", "-b", "wt", str(tmp_path / "wt"))
    wt_admin = repo / ".git" / "worktrees" / "wt"
    assert wt_admin.is_dir()
    put_lock(wt_admin / "index.lock", age=2 * LIMIT)
    assert stale_objects(repo) == ["worktrees/wt/index.lock"]


def test_top_level_lock_keeps_its_plain_name(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    put_lock(repo / ".git" / "index.lock", age=2 * LIMIT)
    put_lock(repo / ".git" / "refs" / "heads" / "topic.lock", age=2 * LIMIT)
    assert stale_objects(repo) == ["index.lock", "refs/heads/topic.lock"]


def test_fresh_nested_locks_are_not_reported(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    run_git(repo, "worktree", "add", "-q", "-b", "wt", str(tmp_path / "wt"))
    put_lock(repo / ".git" / "refs" / "heads" / "topic.lock", age=10)
    put_lock(repo / ".git" / "refs" / "heads" / "feature" / "x.lock", age=10)
    put_lock(repo / ".git" / "worktrees" / "wt" / "index.lock", age=10)
    assert scan_locks(repo, now=NOW, lock_age_s=LIMIT) == []


def test_lock_vanishing_before_its_age_is_read_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    gone = put_lock(repo / ".git" / "refs" / "heads" / "gone.lock", age=2 * LIMIT)
    put_lock(repo / ".git" / "refs" / "heads" / "topic.lock", age=2 * LIMIT)

    real_stat = Path.stat

    def racy_stat(self: Path, *args: object, **kwargs: object) -> os.stat_result:
        # git завершил обновление ветки между листингом и чтением mtime.
        if self.name == gone.name and os.path.lexists(self):
            os.unlink(self)
        return real_stat(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "stat", racy_stat)
    assert stale_objects(repo) == ["refs/heads/topic.lock"]
    monkeypatch.undo()
    assert not gone.exists()
