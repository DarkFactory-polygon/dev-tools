"""`.onedev-buildspec.yml`: what OneDev reads differently from YAML."""

from __future__ import annotations

from pathlib import Path

BUILDSPEC = Path(__file__).resolve().parent.parent / ".onedev-buildspec.yml"


def test_no_single_at_sign() -> None:
    """OneDev reads `@name@` as a variable and `@@` as the character.

    With a single one it starts no build and reports no error.
    """
    lines = BUILDSPEC.read_text().splitlines()
    assert [line for line in lines if "@" in line.replace("@@", "")] == []
