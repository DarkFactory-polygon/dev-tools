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
    assert eb.verify_export(
        repo, commit=export, trusted_ref="lan", release_ref="release"
    ) == _git(repo, "rev-parse", "lan")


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
    assert eb.verify_export(
        repo, commit=export, trusted_ref="lan", release_ref="release", paths=("src",)
    )


def test_path_export_carries_deletions_inside_the_path(repo: Path) -> None:
    _git(repo, "switch", "-q", "lan")
    _commit(repo, {"src/x.py": None}, "drop x")

    export = _make(repo, paths=("src",))

    names = _git(repo, "ls-tree", "-r", "--name-only", export).splitlines()
    assert names == ["a.txt", "src/y.py"]


def test_verify_rejects_content_that_differs_from_the_source(repo: Path) -> None:
    message = _git(repo, "show", "-s", "--format=%B", _make(repo))
    _git(repo, "switch", "-q", "-c", "edited", "lan")
    edited = _commit(repo, {"src/y.py": "y = 666\n"}, "edit")
    tree = _git(repo, "rev-parse", f"{edited}^{{tree}}")
    tampered = _git(repo, "commit-tree", tree, "-p", "release", "-m", message)

    with pytest.raises(eb.ExportError, match="is not exactly release with"):
        eb.verify_export(
            repo, commit=tampered, trusted_ref="lan", release_ref="release"
        )


def test_verify_rejects_a_commit_not_on_the_release_tip(repo: Path) -> None:
    """The candidate cannot pick its own base to hide an earlier export."""
    export = _make(repo, base="release~0")
    _git(repo, "switch", "-q", "release")
    _commit(repo, {"b.txt": "2\n"}, "release moved on")

    with pytest.raises(eb.ExportError, match="not a single commit on top of"):
        eb.verify_export(repo, commit=export, trusted_ref="lan", release_ref="release")


def test_verify_rejects_a_commit_without_trailers(repo: Path) -> None:
    tree = _git(repo, "rev-parse", "lan^{tree}")
    bare = _git(repo, "commit-tree", tree, "-p", "release", "-m", "no trailers")

    with pytest.raises(eb.ExportError, match="trailer Export-Source is missing"):
        eb.verify_export(repo, commit=bare, trusted_ref="lan", release_ref="release")


def test_verify_rejects_an_unknown_source_commit(repo: Path) -> None:
    tree = _git(repo, "rev-parse", "lan^{tree}")
    message = (
        f"x\n\nExport-Source: a\nExport-Source-Commit: {'0' * 40}\nExport-Evidence: b\n"
    )
    forged = _git(repo, "commit-tree", tree, "-p", "release", "-m", message)

    with pytest.raises(eb.ExportError, match="is not in this repository"):
        eb.verify_export(repo, commit=forged, trusted_ref="lan", release_ref="release")


def _forge(repo: Path, tree_of: str, parent: str, trailers: str) -> str:
    tree = _git(repo, "rev-parse", f"{tree_of}^{{tree}}")
    return _git(repo, "commit-tree", tree, "-p", parent, "-m", f"x\n\n{trailers}")


def test_verify_rejects_a_source_outside_the_trusted_ref(repo: Path) -> None:
    """A commit must not vouch for itself: the source has to be reviewed."""
    _git(repo, "switch", "-q", "-c", "rogue", "release")
    rogue = _commit(repo, {"src/evil.py": "evil = 1\n"}, "unreviewed")
    trailers = (
        f"Export-Source: Org/project\nExport-Source-Commit: {rogue}\n"
        "Export-Evidence: build #6\n"
    )
    forged = _forge(repo, rogue, "release", trailers)

    with pytest.raises(eb.ExportError, match="is not reachable from lan"):
        eb.verify_export(repo, commit=forged, trusted_ref="lan", release_ref="release")


def test_verify_rejects_an_abbreviated_source_sha(repo: Path) -> None:
    short = _git(repo, "rev-parse", "--short", "lan")
    trailers = f"Export-Source: a\nExport-Source-Commit: {short}\nExport-Evidence: b\n"
    forged = _forge(repo, "lan", "release", trailers)

    with pytest.raises(eb.ExportError, match="is not a full sha"):
        eb.verify_export(repo, commit=forged, trusted_ref="lan", release_ref="release")


def test_verify_rejects_a_repeated_trailer(repo: Path) -> None:
    sha = _git(repo, "rev-parse", "lan")
    trailers = (
        f"Export-Source: a\nExport-Source-Commit: {sha}\n"
        f"Export-Source-Commit: {sha}\nExport-Evidence: b\n"
    )
    forged = _forge(repo, "lan", "release", trailers)

    with pytest.raises(eb.ExportError, match="Export-Source-Commit is repeated"):
        eb.verify_export(repo, commit=forged, trusted_ref="lan", release_ref="release")


def test_verify_rejects_an_unexpected_source_name(repo: Path) -> None:
    export = _make(repo)

    with pytest.raises(eb.ExportError, match="Export-Source is not Other/project"):
        eb.verify_export(
            repo,
            commit=export,
            trusted_ref="lan",
            release_ref="release",
            source_name="Other/project",
        )


def test_second_export_forward_is_accepted(repo: Path) -> None:
    _git(repo, "branch", "-f", "release", _make(repo, source="lan~1"))
    second = _make(repo)

    assert eb.verify_export(
        repo, commit=second, trusted_ref="lan", release_ref="release"
    )


def test_make_refuses_a_rollback_to_an_older_reviewed_source(repo: Path) -> None:
    _git(repo, "branch", "-f", "release", _make(repo))

    with pytest.raises(eb.ExportError, match="rollback or stale source"):
        _make(repo, source="lan~2")


def test_verify_rejects_a_rollback_to_an_older_reviewed_source(repo: Path) -> None:
    _git(repo, "branch", "-f", "release", _make(repo))
    older = _git(repo, "rev-parse", "lan~2")
    trailers = (
        f"Export-Source: Org/project\nExport-Source-Commit: {older}\n"
        "Export-Evidence: build #6\n"
    )
    rollback = _forge(repo, older, "release", trailers)

    with pytest.raises(eb.ExportError, match="rollback or stale source"):
        eb.verify_export(
            repo, commit=rollback, trusted_ref="lan", release_ref="release"
        )


def test_trailer_text_in_a_commit_body_is_not_a_previous_export(repo: Path) -> None:
    """Only real trailers count; prose that mentions the key is ignored."""
    _git(repo, "switch", "-q", "release")
    _commit(repo, {"b.txt": "2\n"}, "note\n\nExport-Source-Commit: see docs\n\nmore")
    _git(repo, "switch", "-q", "lan")
    _git(repo, "merge", "-q", "--no-edit", "release")
    export = _make(repo)

    assert eb.verify_export(
        repo, commit=export, trusted_ref="lan", release_ref="release"
    )


def test_malformed_previous_export_record_fails_closed(repo: Path) -> None:
    _git(repo, "switch", "-q", "release")
    _commit(repo, {"b.txt": "2\n"}, "bad\n\nExport-Source-Commit: abc123\n")
    _git(repo, "switch", "-q", "lan")
    _git(repo, "merge", "-q", "--no-edit", "release")

    with pytest.raises(eb.ExportError, match="malformed Export-Source-Commit"):
        _make(repo)


def _release_export_then_direct_commit(repo: Path, files: dict[str, str]) -> None:
    """Release holds an export of lan~1, then a commit made directly on it."""
    _git(repo, "branch", "-f", "release", _make(repo, source="lan~1"))
    _git(repo, "switch", "-q", "release")
    _commit(repo, files, "hotfix made directly on the release remote")
    _git(repo, "switch", "-q", "lan")


def test_make_refuses_when_the_release_drifted(repo: Path) -> None:
    _release_export_then_direct_commit(repo, {"src/x.py": "x = 99\n"})

    with pytest.raises(eb.ExportError, match=r"release drifted .*: src/x\.py$"):
        _make(repo)


def test_verify_refuses_when_the_release_drifted(repo: Path) -> None:
    _release_export_then_direct_commit(repo, {"src/x.py": "x = 99\n"})
    message = _git(repo, "show", "-s", "--format=%B", "release~1").replace(
        _git(repo, "rev-parse", "lan~1"), _git(repo, "rev-parse", "lan")
    )
    tree = _git(repo, "rev-parse", "lan^{tree}")
    candidate = _git(repo, "commit-tree", tree, "-p", "release", "-m", message)

    with pytest.raises(eb.ExportError, match="release drifted"):
        eb.verify_export(
            repo, commit=candidate, trusted_ref="lan", release_ref="release"
        )


def test_drift_outside_the_exported_paths_is_not_reported(repo: Path) -> None:
    _git(repo, "branch", "-f", "release", _make(repo, source="lan~1", paths=("src",)))
    _git(repo, "switch", "-q", "release")
    _commit(repo, {"README.md": "release-only file\n"}, "release-only change")
    _git(repo, "switch", "-q", "lan")
    _commit(repo, {"src/z.py": "z = 1\n"}, "next block")

    export = _make(repo, paths=("src",))

    names = _git(repo, "ls-tree", "-r", "--name-only", export).splitlines()
    assert "README.md" in names and "src/z.py" in names


def test_nothing_to_export_is_an_error(repo: Path) -> None:
    with pytest.raises(eb.ExportError, match="nothing to export"):
        _make(repo, source="release")


def test_cli_make_then_verify(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make = ["--repo", str(repo), "make", "--source", "lan", "--base", "release"]
    make += ["--source-name", "Org/project", "--evidence", "build #6"]
    assert eb.main([*make, "--subject", "feat: block"]) == 0
    export = capsys.readouterr().out.strip()

    verify = ["--repo", str(repo), "verify", "--trusted-ref", "lan"]
    verify += ["--release-ref", "release", "--commit"]
    assert eb.main([*verify, export]) == 0
    assert eb.main([*verify, "lan"]) == 1
