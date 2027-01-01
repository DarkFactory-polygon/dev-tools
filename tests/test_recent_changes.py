"""DFY-86: recent_changes отдаёт настоящие имена незакоммиченных файлов.

`git status --porcelain` без -z берёт в кавычки и экранирует имена с
пробелом и кириллицей, а rename пишет как "orig -> new". Тесты гоняются
на настоящих временных git-репо.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from recent_changes import MAX_FILES, recent_changes

SINCE = "2020-01-01"


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch: pytest.MonkeyPatch) -> None:
    # recent_changes зовёт git с окружением процесса: изолируем от конфигов
    # машины (в т.ч. core.quotepath), чтобы проверялось поведение git по умолчанию.
    for key, value in {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+0000",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+0000",
    }.items():
        monkeypatch.setenv(key, value)


def run_git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, check=True)


def make_repo(root: Path, name: str = "repo") -> Path:
    repo = root / name
    repo.mkdir()
    run_git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("seed\n")
    run_git(repo, "add", "README.md")
    run_git(repo, "commit", "-q", "-m", "seed")
    return repo


def only_repo(root: Path) -> dict:
    # коммиты датированы 2000 годом и в окно не попадают: смотрим незакоммиченное
    [entry] = recent_changes(root, since=SINCE)
    return entry


def test_cyrillic_and_space_names_are_not_escaped(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / "отчёт.md").write_text("x\n")
    (repo / "my file.md").write_text("x\n")

    entry = only_repo(tmp_path)

    assert sorted(entry["uncommitted_files"]) == ["my file.md", "отчёт.md"]
    assert entry["uncommitted"] == 2
    assert entry["truncated"] is False


def test_untracked_name_with_arrow_is_kept_whole(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / "a -> b.md").write_text("x\n")

    entry = only_repo(tmp_path)

    assert entry["uncommitted_files"] == ["a -> b.md"]
    assert entry["uncommitted"] == 1


def test_staged_rename_is_one_entry_with_new_name(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    run_git(repo, "mv", "README.md", "новое имя.md")

    entry = only_repo(tmp_path)

    assert entry["uncommitted_files"] == ["новое имя.md"]
    assert entry["uncommitted"] == 1


def test_more_than_limit_is_truncated(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    total = MAX_FILES + 5
    for n in range(total):
        (repo / f"файл {n:02d}.md").write_text("x\n")

    entry = only_repo(tmp_path)

    assert MAX_FILES == 20
    assert len(entry["uncommitted_files"]) == MAX_FILES
    assert entry["uncommitted"] == total
    assert entry["truncated"] is True
    assert all(f.startswith("файл ") for f in entry["uncommitted_files"])


def test_clean_repo_without_recent_commits_is_omitted(tmp_path: Path) -> None:
    make_repo(tmp_path)
    assert recent_changes(tmp_path, since=SINCE) == []
