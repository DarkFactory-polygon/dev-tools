"""export_block: an export commit equals its source and says where it came from."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "export_block.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("export_block", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["export_block"] = module
    spec.loader.exec_module(module)
    return module


eb = _load()


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def _commit(repo: Path, files: dict[str, str | None], message: str) -> str:
    for name, body in files.items():
        target = repo / name
        if body is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "release")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "user.email", "t@example.invalid")
    _commit(tmp_path, {"a.txt": "1\n", "src/x.py": "x = 1\n"}, "base")
    _git(tmp_path, "switch", "-q", "-c", "lan")
    _commit(tmp_path, {"src/x.py": "x = 2\n"}, "step one")
    _commit(tmp_path, {"src/y.py": "y = 1\n", "a.txt": None}, "step two")
    _commit(tmp_path, {"notes/wip.md": "draft\n"}, "internal note")
    return tmp_path


def _make(repo: Path, **overrides: object) -> str:
    kwargs: dict[str, object] = {
        "source": "lan",
        "base": "release",
        "source_name": "Org/project",
        "evidence": "build #6",
        "subject": "feat: export block",
    }
    return eb.make_export(repo, **{**kwargs, **overrides})


def test_full_export_is_one_commit_equal_to_source(repo: Path) -> None:
    export = _make(repo)

    assert _git(repo, "rev-parse", f"{export}^") == _git(repo, "rev-parse", "release")
    assert _git(repo, "rev-parse", f"{export}^{{tree}}") == _git(
        repo, "rev-parse", "lan^{tree}"
    )
    assert eb.verify_export(repo, commit=export) == _git(repo, "rev-parse", "lan")


def test_trailers_name_source_commit_and_evidence(repo: Path) -> None:
    trailers = eb.read_trailers(repo, _make(repo))

    assert trailers == {
        "Export-Source": "Org/project",
        "Export-Source-Commit": _git(repo, "rev-parse", "lan"),
        "Export-Evidence": "build #6",
    }


def test_path_export_leaves_other_paths_at_base(repo: Path) -> None:
    export = _make(repo, paths=("src",))

    names = _git(repo, "ls-tree", "-r", "--name-only", export).splitlines()
    assert names == ["a.txt", "src/x.py", "src/y.py"]
    assert eb.verify_export(repo, commit=export, paths=("src",))


def test_path_export_carries_deletions_inside_the_path(repo: Path) -> None:
    _git(repo, "switch", "-q", "lan")
    _commit(repo, {"src/x.py": None}, "drop x")

    export = _make(repo, paths=("src",))

    names = _git(repo, "ls-tree", "-r", "--name-only", export).splitlines()
    assert names == ["a.txt", "src/y.py"]


def test_verify_rejects_a_commit_edited_after_export(repo: Path) -> None:
    export = _make(repo)
    _git(repo, "switch", "-q", "--detach", export)
    message = _git(repo, "show", "-s", "--format=%B", export)
    tampered = _commit(repo, {"src/y.py": "y = 666\n"}, message)

    with pytest.raises(eb.ExportError, match="differs from source"):
        eb.verify_export(repo, commit=tampered)


def test_verify_rejects_a_commit_without_trailers(repo: Path) -> None:
    with pytest.raises(eb.ExportError, match="trailer Export-Source is missing"):
        eb.verify_export(repo, commit="lan")


def test_verify_rejects_an_unknown_source_commit(repo: Path) -> None:
    tree = _git(repo, "rev-parse", "lan^{tree}")
    message = (
        f"x\n\nExport-Source: a\nExport-Source-Commit: {'0' * 40}\nExport-Evidence: b\n"
    )
    forged = _git(repo, "commit-tree", tree, "-p", "release", "-m", message)

    with pytest.raises(eb.ExportError, match="is not in this repository"):
        eb.verify_export(repo, commit=forged)


def test_nothing_to_export_is_an_error(repo: Path) -> None:
    with pytest.raises(eb.ExportError, match="nothing to export"):
        _make(repo, source="release")


def test_cli_make_then_verify(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make = ["--repo", str(repo), "make", "--source", "lan", "--base", "release"]
    make += ["--source-name", "Org/project", "--evidence", "build #6"]
    assert eb.main([*make, "--subject", "feat: block"]) == 0
    export = capsys.readouterr().out.strip()

    assert eb.main(["--repo", str(repo), "verify", "--commit", export]) == 0
    assert eb.main(["--repo", str(repo), "verify", "--commit", "lan"]) == 1
