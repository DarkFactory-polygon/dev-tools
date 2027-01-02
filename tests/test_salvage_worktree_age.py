"""DFY-91: возраст orphan-worktree берётся из СВОЕГО служебного каталога.

Git называет `.git/worktrees/<id>` по последней части пути и при коллизии
добавляет число: `one/wt` → `wt`, `two/wt` → `wt1`. Скан обязан находить
каталог по файлу `gitdir`, а не по имени.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from salvage_scan import _worktree_admin_age, scan_worktrees

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}

NOW = 2_000_000_000.0
DAY = 86_400.0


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


def admin_of(repo: Path, wt: Path) -> Path:
    """Служебный каталог worktree по его `.git`-файлу (`gitdir: …`)."""
    line = (wt / ".git").read_text().strip()
    assert line.startswith("gitdir: ")
    admin = Path(line[len("gitdir: ") :])
    if not admin.is_absolute():
        admin = wt / admin
    return admin.resolve()


def set_age(path: Path, age_s: float) -> None:
    os.utime(path, (NOW - age_s, NOW - age_s))


def add_worktree(repo: Path, wt: Path, branch: str) -> Path:
    wt.parent.mkdir(parents=True, exist_ok=True)
    run_git(repo, "worktree", "add", "-q", str(wt), "-b", branch)
    return admin_of(repo, wt)


def test_same_last_part_gets_age_of_own_admin_dir(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    wt_one = tmp_path / "one" / "wt"
    wt_two = tmp_path / "two" / "wt"
    admin_one = add_worktree(repo, wt_one, "b-one")
    admin_two = add_worktree(repo, wt_two, "b-two")
    assert admin_one != admin_two
    assert admin_one.name == "wt"  # ловушка: имя второго — не `wt`

    shutil.rmtree(wt_one)
    shutil.rmtree(wt_two)
    set_age(admin_one, 1 * DAY)
    set_age(admin_two, 5 * DAY)

    findings = scan_worktrees(repo, now=NOW)
    ages = {}
    for f in findings:
        assert f.klass == "orphan-worktree"
        if f"{os.sep}one{os.sep}wt " in f.obj:
            ages["one"] = f.age_seconds
        elif f"{os.sep}two{os.sep}wt " in f.obj:
            ages["two"] = f.age_seconds
    assert ages == {"one": 1 * DAY, "two": 5 * DAY}


def test_relative_gitdir_is_resolved_against_admin_dir(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    decoy = tmp_path / "decoy" / "wt"
    wt = tmp_path / "real" / "wt"
    admin_decoy = add_worktree(repo, decoy, "b-decoy")
    admin = add_worktree(repo, wt, "b-real")
    # Как пишет `git worktree add --relative-paths`: путь к `<wt>/.git`
    # относительно служебного каталога — независимо от версии git.
    rel = os.path.relpath(wt / ".git", admin)
    assert not os.path.isabs(rel)
    (admin / "gitdir").write_text(rel + "\n")

    shutil.rmtree(wt)
    set_age(admin_decoy, 1 * DAY)
    set_age(admin, 7 * DAY)

    assert _worktree_admin_age(repo, str(wt), NOW) == 7 * DAY


def test_no_matching_admin_dir_gives_none(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    other = tmp_path / "other" / "wt"
    add_worktree(repo, other, "b-other")
    unknown = tmp_path / "unknown" / "wt"
    assert _worktree_admin_age(repo, str(unknown), NOW) is None


def test_no_worktrees_dir_gives_none(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    assert _worktree_admin_age(repo, str(tmp_path / "wt"), NOW) is None
