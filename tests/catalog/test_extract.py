"""Extraction of public entry points (catalog/extract.py, DF-025)."""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

import pytest

from catalog.extract import (
    ExtractError,
    Sources,
    argparse_commands,
    extract_repo,
    make_targets,
    skill_summary,
    typer_commands,
)


def _tree(src: str) -> ast.Module:
    return ast.parse(textwrap.dedent(src))


MAKEFILE = textwrap.dedent(
    """\
    help:
    \t@echo "Targets:"
    \t@echo "  make check ARGS='--x' — run the check"
    \t@echo "  make check ARGS='--y' — second variant, ignored"
    \t@echo "  make other— no space before the dash"
    \t@echo "  see also make bare for details"
    check: ; @uv run python -m pkg.check $(ARGS)
    other:
    \t./other.sh
    bare: ; @true
    hidden: ; @echo hidden
    """
)


def test_make_targets_only_those_help_names() -> None:
    got = {t[0]: t[1:] for t in make_targets(MAKEFILE)}
    assert set(got) == {"check", "other", "bare"}
    assert got["check"][0] == "make check ARGS='--x'"
    assert got["check"][1] == "run the check"
    assert got["other"][1] == "no space before the dash"
    assert got["bare"] == ("make bare", "", "true")


def test_argparse_nested_partial_and_custom_class() -> None:
    tree = _tree(
        """
        import functools
        def build():
            parser = MyParser(description="x")
            sub = parser.add_subparsers()
            add = functools.partial(sub.add_parser, parents=[])
            add("run", help=t("next step"))
            tdd = sub.add_parser("tdd", help="group")
            tdd_sub = tdd.add_subparsers()
            tdd_sub.add_parser("status", help="show")
            sub.add_parser("plain")
        """
    )
    assert argparse_commands(tree) == {
        ("run",): "next step",
        ("tdd", "status"): "show",
        ("plain",): "",
    }


def test_typer_mounts_and_lone_command() -> None:
    tree = _tree(
        '''
        app = typer.Typer()
        corpus = typer.Typer()
        app.add_typer(corpus, name="corpus")
        @app.command("run")
        def run_(): """Run it."""
        @corpus.command()
        def make_cache(): ...
        '''
    )
    assert typer_commands(tree, "app") == {
        ("run",): "Run it.",
        ("corpus", "make-cache"): "",
    }
    lone = _tree(
        '''
        app = typer.Typer()
        @app.command()
        def main(): """Lint a bundle."""
        '''
    )
    assert typer_commands(lone, "app") == {(): "Lint a bundle."}


def test_skill_summary_folded_scalar() -> None:
    text = "---\nname: x\ndescription: >\n  first line\n  second\n---\nbody\n"
    assert skill_summary(text) == ("x", "first line second")


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "r"
    (root / "src/pkg").mkdir(parents=True)
    (root / "src/pkg/__init__.py").write_text("")
    (root / "src/pkg/cli.py").write_text(
        "import argparse\n"
        "def main():\n"
        "    p = argparse.ArgumentParser()\n"
        "    s = p.add_subparsers()\n"
        "    s.add_parser('go', help='go now')\n"
    )
    # entry module re-exports main from cli
    (root / "src/pkg/entry.py").write_text("from .cli import main\n")
    (root / "pyproject.toml").write_text(
        '[project]\nname="p"\n[project.scripts]\ntool = "pkg.entry:main"\n'
    )
    (root / "skills/s").mkdir(parents=True)
    (root / "skills/s/SKILL.md").write_text("---\nname: s\ndescription: d\n---\n")
    (root / "examples/skills/e").mkdir(parents=True)
    (root / "examples/skills/e/SKILL.md").write_text("---\nname: e\n---\n")
    return root


def test_extract_repo_follows_reexport_and_excludes(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    sources = Sources(
        skill_globs=["skills/*/SKILL.md", "examples/skills/*/SKILL.md"],
        skill_exclude=["examples/*"],
        exclude={"r:skill:gone": "reason"},
    )
    tools = extract_repo("r", root, sources, ("src/pkg/cli.py",))
    by_id = {t.id: t for t in tools}
    assert set(by_id) == {"r:cli:tool go", "r:skill:s"}
    assert by_id["r:cli:tool go"].source == "src/pkg/cli.py"
    assert by_id["r:cli:tool go"].source_authority_root is True
    assert by_id["r:cli:tool go"].invoke == "tool go"


def test_exclude_glob(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    sources = Sources(skill_globs=[], exclude={"r:cli:tool *": "deprecated"})
    assert extract_repo("r", root, sources, ()) == []


def test_unresolvable_entry_is_an_error(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "pyproject.toml").write_text(
        '[project]\nname="p"\n[project.scripts]\nx = "pkg.missing:main"\n'
    )
    with pytest.raises(ExtractError):
        extract_repo("r", root, Sources(), ())


def test_help_dictionary_only_for_own_repo(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    sources = Sources(
        extra_clis={
            "r": [
                {
                    "name": "x",
                    "file": "src/pkg/cli.py",
                    "invoke": "x",
                    "help_en": "lite.i18n_en:EN",
                }
            ]
        }
    )
    with pytest.raises(ExtractError):
        extract_repo("r", root, sources, ())


@pytest.mark.parametrize(
    "ref", ["catalog.nope:EN", "catalog.extract:nope", "catalog.extract:OWN_REPO"]
)
def test_bad_help_dictionary_is_an_extract_error(ref: str) -> None:
    from catalog.extract import _help_dictionary

    with pytest.raises(ExtractError):
        _help_dictionary(ref, own=True)
