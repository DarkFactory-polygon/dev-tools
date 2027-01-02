"""DFY-83: a request saved in the GitHub web UI has CRLF line ends.

Such a body must read exactly like the same body with LF line ends; before the
fix `slug: abc\\r\\n` did not match and the request read as malformed.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import inbox

LF_BODY = "slug: benchmark-2\nfrom: arbiter#crossover-gate\n\nProse here.\n"
CRLF_BODY = LF_BODY.replace("\n", "\r\n")


def _issue(number: int, body: str, repo: str = "atp-platform") -> dict:
    return {
        "repository": {"name": repo},
        "number": number,
        "title": "t",
        "body": body,
    }


def test_crlf_body_reads_slug_and_from() -> None:
    assert inbox.parse_field(CRLF_BODY, "slug") == "benchmark-2"
    assert inbox.parse_field(CRLF_BODY, "from") == "arbiter#crossover-gate"


@pytest.mark.parametrize("name", ["slug", "from"])
def test_crlf_body_matches_lf_body(name: str) -> None:
    value = inbox.parse_field(CRLF_BODY, name)
    assert value == inbox.parse_field(LF_BODY, name)
    assert value is not None and "\r" not in value


def test_crlf_trailing_spaces_before_line_end() -> None:
    assert inbox.parse_field("slug: abc \t\r\nfrom: a#b\r\n", "slug") == "abc"


def test_crlf_body_without_final_newline() -> None:
    assert inbox.parse_field("from: a#b\r\nslug: abc", "slug") == "abc"


def test_crlf_inline_mention_is_not_a_field() -> None:
    assert inbox.parse_field("see slug: x in the docs\r\n", "slug") is None


def test_crlf_empty_field_is_absent() -> None:
    body = "slug:\r\nfrom: a#b\r\n"
    assert inbox.parse_field(body, "slug") is None
    assert inbox.parse_field(body, "from") == "a#b"


def test_crlf_empty_field_with_spaces_is_absent() -> None:
    assert inbox.parse_field("slug:  \r\nfrom: a#b\r\n", "slug") is None


def test_render_crlf_request_not_in_todo_is_pending(tmp_path: Path) -> None:
    todo = tmp_path / "TODO.md"
    todo.write_text("- [ ] Something unrelated @id:other\n", encoding="utf-8")
    body = "slug: benchmark-2\r\nfrom: arbiter#crossover-gate\r\n"
    lines, pending = inbox.render([_issue(1, body)], {"atp-platform": todo})
    assert pending == 1
    assert len(lines) == 1
    assert "НЕ ПРИНЯТ" in lines[0]
    assert "МАЛФОРМИРОВАН" not in lines[0]
    assert "от arbiter#crossover-gate" in lines[0]
    assert "\r" not in lines[0]
