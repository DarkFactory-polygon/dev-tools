"""The vault notes against the facts: two views, neither calls a model.

The scan lists every line that states a version or a GitHub location of a
manifest repository and says whether it agrees with the source. The retrieval
view asks one question per fact and reports what the top fragments offer an
agent: the current value, a stale one, both or neither.
"""

from __future__ import annotations

import re
import tomllib
from collections import Counter
from pathlib import Path
from typing import Any

from kbfacts.search import Fragment, Index, fragments

VERSION = re.compile(r"(?<![\w.§-])v?(\d+\.\d+(?:\.\d+)?)(?:\.x)?(?![\w-]|\.\d)")
LOCATION = re.compile(
    r"github\.com[:/]([\w.-]+)/([\w-]+(?:\.[\w-]+)*?)(?:\.git)?(?![\w-])"
)
FIELD = re.compile(r"(?m)^(type|status):\s*\"?([\w-]+)")
DATED = {("type", "history"), ("status", "superseded"), ("status", "deprecated")}
SKIP = ("templates",)
OUTCOMES = ("current-only", "current-first", "stale-first", "stale-only", "neither")
QUESTIONS = {
    "version": "What is the current version of {name}?",
    "repository": "Which GitHub repository hosts {name}?",
}


def names(repo: dict[str, Any]) -> set[str]:
    """Every name a note may use for the repository, lowercased."""
    tail = repo["repository"].rsplit("/", 1)[-1]
    return {repo["name"].lower(), repo["package"].lower(), tail.lower()}


def mentions(repo: dict[str, Any], text: str) -> bool:
    """Whether the text names the repository as a whole word."""
    low = text.lower()
    return any(
        re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", low) for name in names(repo)
    )


def claims(repo: dict[str, Any], kind: str, line: str) -> list[tuple[str, bool]]:
    """Values of one kind stated on a line, each with whether it is current."""
    if kind == "version":
        if not repo["version"]:
            return []
        return [
            (found, repo["version"] == found or repo["version"].startswith(found + "."))
            for found in VERSION.findall(line)
        ]
    return [
        (f"{owner}/{name}", f"{owner}/{name}".lower() == repo["repository"].lower())
        for owner, name in LOCATION.findall(line)
        if name.lower() in names(repo)
    ]


def read_notes(vault: Path) -> dict[str, str]:
    """Every markdown note outside hidden and template folders."""
    result = {}
    for path in sorted(vault.rglob("*.md")):
        parts = path.relative_to(vault).parts
        if any(part.startswith(".") or part in SKIP for part in parts):
            continue
        result["/".join(parts)] = path.read_text(encoding="utf-8")
    return result


def dated(text: str) -> bool:
    """Whether a note declares itself a record of the past."""
    head = text.partition("\n---\n")[0] if text.startswith("---") else ""
    return any(found in DATED for found in FIELD.findall(head))


def read_waivers(path: Path | None) -> set[tuple[str, str]]:
    """`(note, value)` pairs the owner accepted as deliberate."""
    if path is None or not path.is_file():
        return set()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return {(item["note"], item["value"]) for item in data.get("waiver", [])}


def scan(
    notes: dict[str, str], repos: list[dict[str, Any]], waived: set[tuple[str, str]]
) -> list[dict[str, Any]]:
    """Every line that states a version or location of a repository.

    A version counts for a repository when the line, its heading or the name
    of the note mentions it. A location names its repository by itself.
    """
    rows = []
    for note, text in notes.items():
        heading = ""
        stem = Path(note).stem
        past = dated(text)
        for number, line in enumerate(text.splitlines(), 1):
            if line.startswith("#"):
                heading = line
            for repo in repos:
                near = mentions(repo, f"{stem}\n{heading}\n{line}")
                for kind in QUESTIONS:
                    if kind == "version" and not near:
                        continue
                    for value, current in claims(repo, kind, line):
                        state = "current" if current else "review"
                        if not current and past:
                            state = "history"
                        elif not current and (note, value) in waived:
                            state = "waived"
                        rows.append(
                            {
                                "note": note,
                                "line": number,
                                "repository": repo["name"],
                                "kind": kind,
                                "value": value,
                                "state": state,
                                "text": line.strip()[:160],
                            }
                        )
    return rows


def offers(repo: dict[str, Any], kind: str, item: Fragment) -> tuple[bool, bool]:
    """Whether a fragment states the current value, and a stale one."""
    stem = Path(item.note).stem
    found: list[bool] = []
    for line in item.text.splitlines():
        if kind == "version" and not mentions(repo, f"{stem}\n{item.heading}\n{line}"):
            continue
        found += [current for _, current in claims(repo, kind, line)]
    return any(found), not all(found)


def first(flags: list[bool]) -> int | None:
    """The 1-based rank of the first true flag."""
    return flags.index(True) + 1 if True in flags else None


def outcome(current_rank: int | None, stale_rank: int | None) -> str:
    """What the retrieved set offers: current, stale, both or neither."""
    if current_rank is None and stale_rank is None:
        return "neither"
    if stale_rank is None:
        return "current-only"
    if current_rank is None:
        return "stale-only"
    return "current-first" if current_rank <= stale_rank else "stale-first"


def retrieve(
    notes: dict[str, str], repos: list[dict[str, Any]], k: int
) -> list[dict[str, Any]]:
    """One question per fact, scored on the top k fragments."""
    index = Index(
        [item for note, text in notes.items() for item in fragments(note, text)]
    )
    rows = []
    for repo in repos:
        for kind, template in QUESTIONS.items():
            if kind == "version" and not repo["version"]:
                continue
            found = index.search(template.format(name=repo["name"]), k)
            flags = [offers(repo, kind, item) for item in found]
            rows.append(
                {
                    "repository": repo["name"],
                    "kind": kind,
                    "reference": repo[kind],
                    "outcome": outcome(
                        first([current for current, _ in flags]),
                        first([stale for _, stale in flags]),
                    ),
                    "notes": [item.note for item in found],
                }
            )
    return rows


def summary(
    day: str, found: list[dict[str, Any]], asked: list[dict[str, Any]]
) -> dict[str, Any]:
    """The counts of one run, the line the history file keeps."""
    states = Counter(row["state"] for row in found)
    outcomes = Counter(row["outcome"] for row in asked)
    return {
        "date": day,
        "claims": len(found),
        "review": states["review"],
        "waived": states["waived"],
        "history": states["history"],
        "questions": len(asked),
        **{key: outcomes[key] for key in OUTCOMES},
    }


def report(day: str, found: list[dict[str, Any]], asked: list[dict[str, Any]]) -> str:
    """Both views as markdown."""
    counts = summary(day, found, asked)
    lines = [
        f"# Vault facts check · {day}",
        "",
        f"Lines stating a version or location: {counts['claims']}. Disagreeing with",
        f"the source: {counts['review']} to review, {counts['waived']} waived,",
        f"{counts['history']} in notes that declare themselves history.",
        "",
        "## What search offers an agent",
        "",
        "| Repository | Fact | Source says | Outcome |",
        "| --- | --- | --- | --- |",
    ]
    lines += [
        f"| {row['repository']} | {row['kind']} | {row['reference']} | {row['outcome']} |"
        for row in asked
    ]
    lines += [
        "",
        "## Lines to review",
        "",
        "Candidates, not verdicts: fix the note, or waive the line in",
        "`kbfacts/waivers.toml` with a reason.",
        "",
        "| Note | Line | Repository | States | Text |",
        "| --- | --- | --- | --- | --- |",
    ]
    lines += [
        f"| {row['note']} | {row['line']} | {row['repository']} | {row['value']} | "
        f"{row['text'].replace('|', '/')} |"
        for row in found
        if row["state"] == "review"
    ]
    return "\n".join(lines) + "\n"
