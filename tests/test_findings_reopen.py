"""`findings.store`: reopening a resolved finding rewrites its status (DFY-88)."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from pathlib import Path

import pytest

from findings import schema, sources, store

TODAY = dt.date(2026, 12, 6)
FID = "F-2026-0001"

FIRST = sources.Observation(
    source="test:1",
    observed_at="2026-12-01T10:00:00+00:00",
    reported_by="collector:spec-runner",
    kind="problem",
    scope="darkfactory",
    product=None,
    component="spec-runner",
    stage="review",
    signal="error_code=REVIEW_REJECTED",
    title="Review rejected",
    symptom="review said no",
).with_fingerprint("review said no")
AGAIN = dataclasses.replace(
    FIRST, source="test:2", observed_at="2026-12-02T10:00:00+00:00"
)


@pytest.fixture()
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    (root / "findings").mkdir(parents=True)
    return root


def _resolved(vault: Path, status_line: str, body: str = "") -> Path:
    """A finding collected once, then resolved by hand with `status_line`."""
    store.apply(vault, [FIRST], TODAY)
    path = vault / "findings" / f"{FID}.md"
    text = path.read_text(encoding="utf-8")
    assert text.count("\nstatus: new\n") == 1
    text = text.replace("\nstatus: new\n", f"\n{status_line}\n")
    text = text.replace("resolved_by: null", "resolved_by: o/spec-runner#12")
    path.write_text(text + body, encoding="utf-8")
    assert schema.parse(path.read_text(encoding="utf-8")).meta["status"] == "resolved"
    return path


def _frontmatter(text: str) -> list[str]:
    lines = text.splitlines(keepends=True)
    end = next(i for i, line in enumerate(lines[1:], 1) if line.strip() == "---")
    return lines[: end + 1]


@pytest.mark.parametrize(
    "status_line",
    [
        "status: resolved",
        "status: 'resolved'",
        'status: "resolved"',
        "status: resolved  # PR 12",
    ],
    ids=["plain", "single-quoted", "double-quoted", "comment"],
)
def test_reopen_sets_status_new_for_every_form(vault: Path, status_line: str) -> None:
    path = _resolved(vault, status_line)
    summary = store.apply(vault, [AGAIN], TODAY)
    assert summary.reopened == [FID]
    finding = schema.parse(path.read_text(encoding="utf-8"))
    assert finding.meta["status"] == "new"
    assert finding.meta["cause"]["status"] == "unknown"
    assert "Reopened:" in finding.body


def test_reopen_leaves_status_line_in_body_alone(vault: Path) -> None:
    body = "\nNotes:\n\nstatus: resolved\n"
    path = _resolved(vault, 'status: "resolved"', body)
    store.apply(vault, [AGAIN], TODAY)
    finding = schema.parse(path.read_text(encoding="utf-8"))
    assert finding.meta["status"] == "new"
    assert "\nstatus: resolved\n" in finding.body
    assert finding.body.count("status: resolved") == 1


def test_reopen_leaves_nested_cause_status_alone(vault: Path) -> None:
    path = _resolved(vault, "status: resolved  # PR 12")
    text = path.read_text(encoding="utf-8")
    text = text.replace("  status: unknown", "  status: resolved")
    path.write_text(text, encoding="utf-8")
    store.apply(vault, [AGAIN], TODAY)
    meta = schema.parse(path.read_text(encoding="utf-8")).meta
    assert meta["status"] == "new"
    assert meta["cause"]["status"] == "resolved"


@pytest.mark.parametrize(
    ("status_line", "expected"),
    [
        ("status: resolved", "status: new"),
        ("status: 'resolved'", "status: new"),
        ("status: resolved # x", "status: new # x"),
    ],
)
def test_reopen_keeps_other_frontmatter_lines(
    vault: Path, status_line: str, expected: str
) -> None:
    path = _resolved(vault, status_line)
    before = _frontmatter(path.read_bytes().decode("utf-8"))
    store.apply(vault, [AGAIN], TODAY)
    after = _frontmatter(path.read_bytes().decode("utf-8"))
    assert len(after) == len(before)
    changed = [(b, a) for b, a in zip(before, after, strict=True) if b != a]
    assert changed == [(f"{status_line}\n", f"{expected}\n")]


def test_reopen_keeps_crlf_line_endings(vault: Path) -> None:
    path = _resolved(vault, 'status: "resolved"', "\nNotes by hand.\n")
    original = path.read_bytes().replace(b"\n", b"\r\n")
    path.write_bytes(original)
    summary = store.apply(vault, [AGAIN], TODAY)
    assert summary.reopened == [FID]
    data = path.read_bytes()
    assert b"\n" not in data.replace(b"\r\n", b"")
    assert schema.parse(data.decode("utf-8")).meta["status"] == "new"
    head, _, added = data.partition(b"\r\n\r\nReopened:")
    assert added
    assert head + b"\r\n" == original.replace(
        b'\r\nstatus: "resolved"\r\n', b"\r\nstatus: new\r\n"
    )


def test_reopen_handles_indented_frontmatter(vault: Path) -> None:
    path = _resolved(vault, 'status: "resolved"')
    text = path.read_bytes().decode("utf-8")
    lines = text.splitlines(keepends=True)
    end = next(i for i, line in enumerate(lines[1:], 1) if line.strip() == "---")
    for i in range(1, end):
        lines[i] = "  " + lines[i]
    indented = "".join(lines)
    path.write_text(indented, encoding="utf-8")
    meta = schema.parse(indented).meta
    assert (meta["status"], meta["cause"]["status"]) == ("resolved", "unknown")
    summary = store.apply(vault, [AGAIN], TODAY)
    assert summary.reopened == [FID]
    after = path.read_text(encoding="utf-8")
    meta = schema.parse(after).meta
    assert (meta["status"], meta["cause"]["status"]) == ("new", "unknown")
    assert _frontmatter(after) == _frontmatter(
        indented.replace('\n  status: "resolved"\n', "\n  status: new\n")
    )


def test_reopen_keeps_other_fields_on_the_status_line(vault: Path) -> None:
    path = _resolved(vault, "status: resolved")
    finding = schema.parse(path.read_text(encoding="utf-8"))
    flow = json.dumps(dict(finding.meta), default=str)
    path.write_text(f"---\n{flow}\n---\n{finding.body}\n", encoding="utf-8")
    before = schema.parse(path.read_text(encoding="utf-8")).meta
    assert before["status"] == "resolved"
    summary = store.apply(vault, [AGAIN], TODAY)
    assert summary.reopened == [FID]
    after = schema.parse(path.read_text(encoding="utf-8")).meta
    assert after == {**before, "status": "new"}


def test_reopen_without_a_rewritable_status_is_not_reported(vault: Path) -> None:
    path = _resolved(vault, "status: &s resolved")
    text = path.read_text(encoding="utf-8").replace("status: &s resolved", "status: *s")
    text = text.replace("---\n", "---\nshadow: &s resolved\n", 1)
    path.write_text(text, encoding="utf-8")
    assert schema.parse(text).meta["status"] == "resolved"
    summary = store.apply(vault, [AGAIN], TODAY)
    assert summary.reopened == []
    assert path.read_text(encoding="utf-8") == text
