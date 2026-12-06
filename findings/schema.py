"""`finding/v1`: the schema of a vault finding, as code.

Source of the contract: `darkfactory-vault/findings/README.md` (DF-024),
copied here by value at vault commit 78ec616 + PR #4. A change of the schema
is a change in both places.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import yaml

SCHEMA = "finding/v1"
ID_RE = re.compile(r"^F-\d{4}-\d{4}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
REPORTED_BY_RE = re.compile(
    r"^(collector:[\w.-]+|issue:[\w.-]+/[\w.-]+#\d+|agent:\S+|human:[\w-]+)$"
)
REGRESSION_RE = re.compile(r"^(none|candidate|case:[\w.-]+/[\w.-]+)$")

KINDS = ("problem", "opportunity")
SCOPES = ("darkfactory", "product")
COMPONENTS = (
    "devtools",
    "discovery",
    "discovery-toolkit",
    "spec-runner",
    "steward",
    "harness",
    "model",
    "product",
)
STAGES = (
    "need",
    "brief",
    "spec",
    "tasks",
    "execute",
    "review",
    "merge",
    "install",
    "runtime",
    "other",
)
SEVERITIES = ("blocker", "major", "minor")
CAUSE_STATUSES = ("unknown", "hypothesis", "confirmed")
REMEDIES = (
    "script-fix",
    "new-solution",
    "skill",
    "rule",
    "prompt",
    "contract",
    "test",
    "none",
)
STATUSES = ("new", "triaged", "accepted", "resolved", "wontfix", "duplicate")

#: Written once by the reporter; a PR may not change them (rule 1).
FACT_KEYS = (
    "id",
    "kind",
    "scope",
    "product",
    "observed_at",
    "reported_by",
    "component",
    "stage",
    "signal",
    "fingerprint",
    "evidence",
    "symptom",
)
INTERPRETATION_KEYS = ("severity", "cause", "remedy_type")
LIFECYCLE_KEYS = (
    "status",
    "action",
    "resolved_by",
    "duplicate_of",
    "regression",
    "verified",
)
REQUIRED = ("schema", "title", *FACT_KEYS, *INTERPRETATION_KEYS, *LIFECYCLE_KEYS)


class FindingError(Exception):
    """The file is not a finding at all (no frontmatter, not YAML)."""


@dataclass(frozen=True)
class Finding:
    """A parsed finding: its frontmatter and the free text below it."""

    meta: Mapping[str, Any]
    body: str


def parse(text: str) -> Finding:
    """Split `---` frontmatter from the body and load the YAML mapping."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise FindingError("no frontmatter: the file must start with '---'")
    try:
        end = next(i for i, line in enumerate(lines[1:], 1) if line.strip() == "---")
    except StopIteration:
        raise FindingError("frontmatter is not closed by '---'") from None
    try:
        meta = yaml.safe_load("\n".join(lines[1:end]))
    except yaml.YAMLError as exc:
        raise FindingError(f"frontmatter is not YAML: {exc}") from exc
    if not isinstance(meta, dict):
        raise FindingError("frontmatter is not a mapping")
    return Finding(meta=meta, body="\n".join(lines[end + 1 :]))


def violations(meta: Mapping[str, Any]) -> list[str]:
    """Every way `meta` breaks `finding/v1`; empty means valid."""
    out = [f"missing field: {k}" for k in REQUIRED if k not in meta]
    if out:
        return out
    out += _enum(meta, "kind", KINDS)
    out += _enum(meta, "scope", SCOPES)
    out += _enum(meta, "component", COMPONENTS)
    out += _enum(meta, "stage", STAGES)
    out += _enum(meta, "status", STATUSES)
    out += _enum(meta, "severity", SEVERITIES, nullable=True)
    out += _enum(meta, "remedy_type", REMEDIES, nullable=True)
    if meta["schema"] != SCHEMA:
        out.append(f"schema: expected {SCHEMA!r}, got {meta['schema']!r}")
    if not _text(meta["title"]):
        out.append("title: empty")
    if not (isinstance(meta["id"], str) and ID_RE.match(meta["id"])):
        out.append(f"id: expected F-YYYY-NNNN, got {meta['id']!r}")
    out += _product(meta)
    if not aware_time(meta["observed_at"]):
        out.append("observed_at: not an ISO 8601 time with Z or an offset")
    if not (
        isinstance(meta["reported_by"], str)
        and REPORTED_BY_RE.match(meta["reported_by"])
    ):
        out.append(f"reported_by: unknown form {meta['reported_by']!r}")
    if meta["signal"] is not None and not _text(meta["signal"]):
        out.append("signal: null or a non-empty string")
    if not _text(meta["fingerprint"]):
        out.append("fingerprint: empty")
    evidence = meta["evidence"]
    if not (isinstance(evidence, list) and all(_text(e) for e in evidence)):
        out.append("evidence: a list of non-empty strings")
    if not _text(meta["symptom"]):
        out.append("symptom: empty")
    out += _cause(meta["cause"])
    out += _lifecycle(meta)
    regression = meta["regression"]
    if not (isinstance(regression, str) and REGRESSION_RE.match(regression)):
        out.append(
            f"regression: none | candidate | case:<suite>/<id>, got {regression!r}"
        )
    if not isinstance(meta["verified"], bool):
        out.append("verified: true or false")
    return out


def changed_facts(old: Mapping[str, Any], new: Mapping[str, Any]) -> list[str]:
    """Fact fields whose value differs between two versions of one finding."""
    return [k for k in FACT_KEYS if _norm(old.get(k)) != _norm(new.get(k))]


def _enum(
    meta: Mapping[str, Any],
    key: str,
    allowed: tuple[str, ...],
    *,
    nullable: bool = False,
) -> list[str]:
    value = meta[key]
    if (nullable and value is None) or value in allowed:
        return []
    choices = " | ".join(("null", *allowed) if nullable else allowed)
    return [f"{key}: expected {choices}, got {value!r}"]


def _product(meta: Mapping[str, Any]) -> list[str]:
    product = meta["product"]
    if meta["scope"] == "product":
        if not (isinstance(product, str) and SLUG_RE.match(product)):
            return [f"product: a lower-case slug for scope: product, got {product!r}"]
    elif product is not None:
        return ["product: must be null unless scope: product"]
    return []


def _cause(cause: object) -> list[str]:
    if not isinstance(cause, dict) or set(cause) != {"status", "text"}:
        return ["cause: a mapping {status, text}"]
    out = []
    if cause["status"] not in CAUSE_STATUSES:
        out.append(f"cause.status: expected {' | '.join(CAUSE_STATUSES)}")
    if not isinstance(cause["text"], str):
        out.append("cause.text: a string")
    elif cause["status"] != "unknown" and not cause["text"].strip():
        out.append("cause.text: empty for a hypothesis or confirmed cause")
    return out


def _lifecycle(meta: Mapping[str, Any]) -> list[str]:
    status = meta["status"]
    out = []
    for key in ("action", "resolved_by", "duplicate_of"):
        if meta[key] is not None and not _text(meta[key]):
            out.append(f"{key}: null or a non-empty string")
    if status == "accepted" and meta["action"] is None:
        out.append("action: required when status is accepted")
    if status == "resolved" and meta["resolved_by"] is None:
        out.append("resolved_by: required when status is resolved")
    duplicate_of = meta["duplicate_of"]
    if status == "duplicate":
        if not (isinstance(duplicate_of, str) and ID_RE.match(duplicate_of)):
            out.append("duplicate_of: a finding id required when status is duplicate")
        elif duplicate_of == meta["id"]:
            out.append("duplicate_of: a finding is not its own duplicate")
    if status in ("triaged", "accepted", "resolved", "wontfix"):
        if meta["severity"] is None or meta["remedy_type"] is None:
            out.append(f"severity, remedy_type: required once status is {status}")
    return out


def aware_time(value: object) -> bool:
    if isinstance(value, dt.datetime):
        return value.tzinfo is not None
    if not isinstance(value, str):
        return False
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _norm(value: object) -> object:
    """YAML loads times as datetimes; compare them as instants."""
    if isinstance(value, str) and aware_time(value):
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value
