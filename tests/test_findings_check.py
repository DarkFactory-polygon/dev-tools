"""`findings.schema` and `findings.check` (devtools#21, DF-024)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from findings import check as fc
from findings import schema

VALID = """\
---
schema: finding/v1
id: F-2026-0001
kind: problem
title: "push fails on 502"
scope: product
product: my-app
observed_at: 2026-12-06T05:00:00Z
reported_by: issue:DarkFactory-polygon/dev-tools#30
component: product
stage: runtime
signal: null
fingerprint: "abc123"
evidence: ["me/my-app@abc1234:src/push.py:42"]
symptom: "git push returned 502 twice"
severity: null
cause: {status: unknown, text: ""}
remedy_type: null
status: new
action: null
resolved_by: null
duplicate_of: null
regression: none
verified: false
---

## Context
"""


def _meta(**kw: object) -> dict:
    meta = dict(schema.parse(VALID).meta)
    meta.update(kw)
    return meta


def test_valid_finding_has_no_violations() -> None:
    assert schema.violations(_meta()) == []


def test_missing_field_is_reported_alone() -> None:
    meta = _meta()
    del meta["symptom"]
    assert schema.violations(meta) == ["missing field: symptom"]


@pytest.mark.parametrize(
    ("change", "needle"),
    [
        ({"kind": "bug"}, "kind:"),
        ({"schema": "finding/v2"}, "schema:"),
        ({"id": "F-26-1"}, "id:"),
        ({"scope": "darkfactory"}, "product: must be null"),
        ({"product": "My App"}, "product: a lower-case slug"),
        ({"observed_at": "2026-12-06T05:00:00"}, "observed_at"),
        ({"reported_by": "bob"}, "reported_by"),
        ({"evidence": "a:1"}, "evidence"),
        ({"symptom": " "}, "symptom"),
        ({"cause": {"status": "hypothesis", "text": ""}}, "cause.text"),
        ({"cause": "unknown"}, "cause:"),
        ({"status": "accepted", "severity": "major", "remedy_type": "test"}, "action:"),
        (
            {"status": "resolved", "severity": "major", "remedy_type": "test"},
            "resolved_by",
        ),
        ({"status": "duplicate"}, "duplicate_of"),
        ({"status": "duplicate", "duplicate_of": "F-2026-0001"}, "own duplicate"),
        ({"status": "triaged"}, "severity, remedy_type"),
        ({"regression": "case:review"}, "regression"),
        ({"verified": "no"}, "verified"),
    ],
)
def test_each_violation_class(change: dict, needle: str) -> None:
    problems = schema.violations(_meta(**change))
    assert any(needle in p for p in problems), problems


def test_offset_time_and_darkfactory_scope_are_valid() -> None:
    meta = _meta(
        scope="darkfactory",
        product=None,
        component="spec-runner",
        observed_at="2026-12-06T09:00:00+04:00",
        reported_by="collector:spec-runner-db",
    )
    assert schema.violations(meta) == []


def test_changed_facts_compares_times_as_instants() -> None:
    old = _meta()
    new = _meta(observed_at="2026-12-06T09:00:00+04:00", status="triaged")
    assert schema.changed_facts(old, new) == []
    assert schema.changed_facts(old, _meta(symptom="other")) == ["symptom"]


def test_parse_rejects_missing_frontmatter() -> None:
    with pytest.raises(schema.FindingError):
        schema.parse("no frontmatter")
    with pytest.raises(schema.FindingError):
        schema.parse("---\nid: x\n")


# --- the vault check -------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture()
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    (root / "findings").mkdir(parents=True)
    (root / "findings" / "README.md").write_text("# schema\n", encoding="utf-8")
    (root / "findings" / "F-2026-0001.md").write_text(VALID, encoding="utf-8")
    occ = {
        "fingerprint": "abc123",
        "observed_at": "2026-12-06T05:00:00Z",
        "source": "x",
    }
    (root / "findings" / "_occurrences.jsonl").write_text(
        json.dumps(occ) + "\n", encoding="utf-8"
    )
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    return root


def test_clean_vault(vault: Path) -> None:
    assert fc.check(vault, "main") == []
    assert fc.main(["--vault", str(vault), "--base", "main"]) == 0


def test_id_must_match_file_name_and_be_unique(vault: Path) -> None:
    (vault / "findings" / "F-2026-0002.md").write_text(VALID, encoding="utf-8")
    problems = fc.check(vault)
    assert any("differs from the file name" in p for p in problems)
    assert any("used twice" in p for p in problems)


def test_duplicate_of_must_exist(vault: Path) -> None:
    text = (
        VALID.replace("id: F-2026-0001", "id: F-2026-0002")
        .replace("status: new", "status: duplicate")
        .replace("duplicate_of: null", "duplicate_of: F-2026-0009")
    )
    (vault / "findings" / "F-2026-0002.md").write_text(text, encoding="utf-8")
    assert fc.check(vault) == [
        "findings/F-2026-0002.md: duplicate_of F-2026-0009 does not exist"
    ]


def test_fact_change_against_base(vault: Path) -> None:
    path = vault / "findings" / "F-2026-0001.md"
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace("returned 502 twice", "returned 500"), encoding="utf-8"
    )
    assert fc.check(vault, "main") == [
        "findings/F-2026-0001.md: fact field symptom changed"
    ]
    assert fc.check(vault) == []  # without a base only the schema is checked


def test_interpretation_change_is_allowed(vault: Path) -> None:
    path = vault / "findings" / "F-2026-0001.md"
    text = path.read_text(encoding="utf-8")
    text = (
        text.replace("status: new", "status: triaged")
        .replace("severity: null", "severity: minor")
        .replace("remedy_type: null", "remedy_type: script-fix")
    )
    path.write_text(text, encoding="utf-8")
    assert fc.check(vault, "main") == []


def test_deleted_finding_against_base(vault: Path) -> None:
    (vault / "findings" / "F-2026-0001.md").unlink()
    assert fc.check(vault, "main") == [
        "findings/F-2026-0001.md: deleted; a finding is never removed (use status)"
    ]


def test_occurrences_are_append_only_and_well_formed(vault: Path) -> None:
    occ = vault / "findings" / "_occurrences.jsonl"
    occ.write_text(
        occ.read_text(encoding="utf-8") + '{"fingerprint": "x"}\n', encoding="utf-8"
    )
    assert fc.check(vault, "main") == [
        "findings/_occurrences.jsonl:2: needs fingerprint, source and observed_at with a timezone"
    ]
    occ.write_text("", encoding="utf-8")
    assert any("append-only" in p for p in fc.check(vault, "main"))


def test_unreadable_inputs_exit_2(vault: Path, tmp_path: Path) -> None:
    assert fc.main(["--vault", str(tmp_path / "none")]) == 2
    assert fc.main(["--vault", str(vault), "--base", "no-such-ref"]) == 2


def test_violations_exit_1(vault: Path, capsys) -> None:
    (vault / "findings" / "F-2026-0001.md").write_text("broken", encoding="utf-8")
    assert fc.main(["--vault", str(vault)]) == 1
    assert "F-2026-0001.md: no frontmatter" in capsys.readouterr().out


def test_unreadable_finding_exits_2(vault: Path) -> None:
    (vault / "findings" / "F-2026-0001.md").write_bytes(b"\xff\xfe---")
    assert fc.main(["--vault", str(vault)]) == 2
