"""Overlay contract checks and the committed catalog itself (DF-025)."""

from __future__ import annotations

from pathlib import Path

import yaml

from catalog import __main__ as cli
from catalog import overlay

GOOD = {
    "when": "w",
    "outputs": "o",
    "side_effects": ["read-only"],
    "cost": "free",
    "authority": "agent",
    "status": "active",
}


def test_valid_entry() -> None:
    assert overlay.check_entry("a:b:c", dict(GOOD)) == []


def test_entry_violations() -> None:
    bad = dict(GOOD, side_effects=["read-only", "merges"], cost="cheap", extra=1)
    out = overlay.check_entry("a:b:c", bad)
    assert any("read-only excludes" in o for o in out)
    assert any("cost must be" in o for o in out)
    assert any("unknown field extra" in o for o in out)
    llm = dict(GOOD, side_effects=["llm-call"])
    assert any(
        "llm-call implies cost: paid" in o for o in overlay.check_entry("x", llm)
    )
    assert any(
        "unknown side effect" in o
        for o in overlay.check_entry("x", dict(GOOD, side_effects=["teleports"]))
    )


def test_overlay_key_set_and_scope() -> None:
    data = {"schema": overlay.SCHEMA, "tools": {"a:make:x": GOOD, "b:make:gone": GOOD}}
    out = overlay.check_overlay(data, {"a:make:x", "a:make:new", "b:make:y"})
    assert "overlay a:make:new: no contract for a generated tool" in out
    assert "overlay b:make:gone: contract for a tool the code no longer has" in out
    scoped = overlay.check_overlay(data, {"a:make:x", "b:make:y"}, {"a"})
    assert scoped == []


def test_committed_catalog_matches_this_repo(capsys) -> None:  # type: ignore[no-untyped-def]
    """The devtools part of the catalog is in sync with this checkout.

    The other repositories are checked by `make catalog-check` over a fleet
    clone; this test keeps a devtools PR that adds a Make target, a `dfl`
    subcommand or a skill from landing without its catalog entry."""
    root = Path(cli.REPO_ROOT)
    assert cli.main(["check", "--repo", f"devtools={root}"]) == 0, capsys.readouterr()


def test_generated_file_is_canonical() -> None:
    """Hand edits are visible: the file equals its own re-serialisation."""
    text = cli.GENERATED.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    assert cli.dump_generated(data["tools"]) == text


def test_non_string_side_effect_is_a_violation_not_a_crash() -> None:
    out = overlay.check_entry("x", dict(GOOD, side_effects=[["nested"], 3]))
    assert sum("unknown side effect" in o for o in out) == 2
    assert overlay.check_entry("x", dict(GOOD, side_effects="llm-call"))
