"""kbfacts: facts from the sources and the vault check against them."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from kbfacts import check, facts
from kbfacts.__main__ import main
from kbfacts.search import Index, fragments

REPO = {
    "name": "devtools",
    "package": "devtools",
    "version": "5.0.0",
    "repository": "Org/dev-tools",
}
HISTORY = "---\ntype: history\n---\n\n# devtools\n\nv4.5.0 shipped in October.\n"
LIVING = "---\ntype: component\n---\n\n# devtools\n\nNow at v4.5.x, see github.com/old/devtools.\n"


def make_workspace(root: Path) -> tuple[Path, Path]:
    """A workspace with one clone and a manifest that names two repositories."""
    repo = root / "devtools"
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: ci\n")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "devtools"\nversion = "5.0.0"\n'
    )
    for args in (
        ["init", "-q", "-b", "master"],
        ["remote", "add", "origin", "git@github.com:Org/dev-tools.git"],
        ["add", "."],
        [
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-q",
            "-m",
            "x",
        ],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    manifest = root / "manifest.toml"
    manifest.write_text(
        '[tools.devtools]\npackage_name = "devtools"\ngit_dir = "devtools"\n'
        'pyproject_path = "devtools/pyproject.toml"\n'
        '[apps.absent]\npackage_name = "absent"\ngit_dir = "absent"\n'
    )
    return root, manifest


def test_slug_reads_ssh_and_https_remotes() -> None:
    assert facts.slug("git@github.com:Org/dev-tools.git") == "Org/dev-tools"
    assert facts.slug("https://github.com/Org/prograph.git") == "Org/prograph"
    assert facts.slug("/local/path") == "/local/path"


def test_version_comes_from_pyproject_then_cargo(tmp_path: Path) -> None:
    assert facts.declared_version(tmp_path, None) == ("", "")
    (tmp_path / "Cargo.toml").write_text('[workspace.package]\nversion = "0.3.0"\n')
    assert facts.declared_version(tmp_path, None) == ("0.3.0", "Cargo.toml")
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.2.3"\n')
    assert facts.declared_version(tmp_path, None) == ("1.2.3", "pyproject.toml")


def test_collect_reads_the_clone_and_skips_a_missing_one(tmp_path: Path) -> None:
    workspace, manifest = make_workspace(tmp_path)
    (found,) = facts.collect(workspace, manifest)
    assert (found["name"], found["version"], found["repository"]) == (
        "devtools",
        "5.0.0",
        "Org/dev-tools",
    )
    assert found["workflows"] == ["ci.yml"]
    page = facts.render([found], "2026-12-21")
    assert page.startswith("---\ngenerated: true\n")
    assert "| devtools | Org/dev-tools | 5.0.0 | unknown |" in page


def test_a_short_version_matches_by_prefix() -> None:
    assert check.claims(REPO, "version", "now v5.0") == [("5.0", True)]
    assert check.claims(REPO, "version", "at v4.5.x") == [("4.5", False)]
    assert check.claims(REPO, "version", "issue devtools#482, see §11.5") == []


def test_a_location_matches_any_known_name() -> None:
    line = "see github.com/old/devtools and github.com/Org/dev-tools.git"
    assert check.claims(REPO, "repository", line) == [
        ("old/devtools", False),
        ("Org/dev-tools", True),
    ]
    assert check.claims(REPO, "repository", "github.com/Org/other") == []


def test_mentions_needs_a_whole_word() -> None:
    assert check.mentions(REPO, "the dev-tools repo")
    assert not check.mentions(REPO, "mydevtools-fork")


def test_history_and_waived_lines_are_set_apart() -> None:
    notes = {"history/2026-10.md": HISTORY, "components/devtools.md": LIVING}
    rows = check.scan(notes, [REPO], {("components/devtools.md", "old/devtools")})
    assert [(row["value"], row["state"]) for row in rows] == [
        ("4.5.0", "history"),
        ("4.5", "review"),
        ("old/devtools", "waived"),
    ]


def test_retrieval_reports_what_search_offers() -> None:
    rows = check.retrieve({"components/devtools.md": LIVING}, [REPO], 8)
    assert [row["outcome"] for row in rows] == ["stale-only", "stale-only"]
    fixed = LIVING.replace("v4.5.x", "v5.0").replace("old/devtools", "Org/dev-tools")
    rows = check.retrieve({"components/devtools.md": fixed}, [REPO], 8)
    assert [row["outcome"] for row in rows] == ["current-only", "current-only"]


def test_notes_skip_hidden_and_template_folders(tmp_path: Path) -> None:
    for name in ("a.md", ".obsidian/b.md", "templates/c.md"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("x")
    assert list(check.read_notes(tmp_path)) == ["a.md"]


def test_search_ranks_the_matching_fragment_first() -> None:
    corpus = fragments(
        "a.md", "# One\n\nspec-runner is at 5.0.0\n\n# Two\n\nnothing here\n"
    )
    assert Index(corpus).search("version of spec-runner", 8)[0].heading == "# One"


def test_cli_exit_codes_and_history(tmp_path: Path, capsys) -> None:
    workspace, manifest = make_workspace(tmp_path / "ws")
    vault = tmp_path / "vault"
    (vault / "components").mkdir(parents=True)
    (vault / "components" / "devtools.md").write_text(LIVING)
    history = tmp_path / "history.jsonl"
    base = ["check", "--workspace", str(workspace), "--manifest", str(manifest)]
    args = [
        *base,
        "--vault",
        str(vault),
        "--history",
        str(history),
        "--date",
        "2026-12-21",
    ]
    waivers = tmp_path / "waivers.toml"
    waivers.write_text("")
    assert main([*args, "--waivers", str(waivers)]) == 1
    assert "| components/devtools.md | 7 | devtools | 4.5 |" in capsys.readouterr().out
    waivers.write_text(
        '[[waiver]]\nnote = "components/devtools.md"\nvalue = "4.5"\nreason = "r"\n'
        '[[waiver]]\nnote = "components/devtools.md"\nvalue = "old/devtools"\nreason = "r"\n'
    )
    assert main([*args, "--waivers", str(waivers)]) == 0
    first, second = (json.loads(line) for line in history.read_text().splitlines())
    assert (first["review"], second["review"], second["waived"]) == (2, 0, 2)
    assert main([*base, "--vault", str(tmp_path / "none")]) == 2
    assert (
        main(
            ["render", "--workspace", str(workspace), "--manifest", str(tmp_path / "x")]
        )
        == 2
    )
