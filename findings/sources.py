"""Collectors without an LLM: machine signals → observations (DF-024 D3).

Each source yields `Observation`s. An observation is a fact: what was seen,
where, when. Its `fingerprint` groups repeats into one finding; its `source`
names the single event, so a second collection of the same event adds
nothing (`findings.store` skips known sources).

Sources (devtools#22):

- spec-runner state DB: the last attempt of a task that failed, every gate
  waiver (`phase_waivers`) and every applied waiver (`waivers_applied`);
- edge-check decision journals of `dfl` runs: a human overrode or disagreed
  with a blocking finding;
- `dfl` failure history (`history.jsonl` next to `last.json`);
- issues labelled `finding` in the devtools repository (`dfl report`,
  the web form).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from findings import schema

_NORMALIZE = (
    (re.compile(r"https?://\S+"), "<url>"),
    (re.compile(r"'[^']*'|\"[^\"]*\""), "<q>"),
    (re.compile(r"(?:~|(?<![\w.])/)[^\s:'\"]*"), "<path>"),
    (re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{6,40}\b"), "<sha>"),
    (re.compile(r"#?\d+"), "<n>"),
)


@dataclass(frozen=True)
class Observation:
    """One observed event, ready to become a finding or an occurrence."""

    source: str  # unique id of the event: idempotency key
    observed_at: str  # ISO 8601 with a timezone
    reported_by: str
    kind: str
    scope: str
    product: str | None
    component: str
    stage: str
    signal: str | None
    title: str
    symptom: str
    evidence: tuple[str, ...] = field(default_factory=tuple)
    fingerprint: str = ""

    def with_fingerprint(self, *parts: str) -> Observation:
        key = "\n".join([self.component, self.stage, self.signal or "", *parts])
        fp = hashlib.sha256(key.encode()).hexdigest()[:16]
        return Observation(**{**self.__dict__, "fingerprint": fp})


def normalize(text: str) -> str:
    """Text without the parts that change between repeats (URLs, paths, numbers)."""
    for pattern, placeholder in _NORMALIZE:
        text = pattern.sub(placeholder, text)
    return " ".join(text.split())


def _first_line(text: str | None, limit: int = 200) -> str:
    lines = (text or "").strip().splitlines()
    return lines[0][:limit] if lines else ""


def _utc(ts: str) -> str:
    """spec-runner and dfl write naive UTC or Z/offset times; make them aware."""
    if not ts:
        return ""
    return ts if schema.aware_time(ts) else ts + "+00:00"


# --- spec-runner state DB ----------------------------------------------------


def spec_runner_db(db: Path, repo: str) -> Iterator[Observation]:
    """Failed last attempts, phase waivers and applied waivers of one repo."""
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except sqlite3.Error:
        return
    try:
        conn.row_factory = sqlite3.Row
        yield from _failed_tasks(conn, db, repo)
        yield from _phase_waivers(conn, db, repo)
        yield from _applied_waivers(conn, db, repo)
    finally:
        conn.close()


def _rows(conn: sqlite3.Connection, sql: str) -> list[sqlite3.Row]:
    try:
        return list(conn.execute(sql))
    except sqlite3.Error:  # a table missing in an older DB
        return []


def _failed_tasks(
    conn: sqlite3.Connection, db: Path, repo: str
) -> Iterator[Observation]:
    sql = (
        "SELECT a.id, a.task_id, a.timestamp, a.error_code, a.error "
        "FROM attempts a JOIN (SELECT task_id, MAX(id) AS last FROM attempts "
        "GROUP BY task_id) l ON a.id = l.last WHERE a.success = 0"
    )
    for row in _rows(conn, sql):
        code = row["error_code"] or "UNKNOWN"
        stage = "review" if code == "REVIEW_REJECTED" else "execute"
        obs = Observation(
            source=f"spec-runner-db:{repo}:{row['task_id']}:{row['id']}",
            observed_at=_utc(row["timestamp"]),
            reported_by="collector:spec-runner-db",
            kind="problem",
            scope="darkfactory",
            product=None,
            component="spec-runner",
            stage=stage,
            signal=f"error_code={code}",
            title=f"spec-runner task ends with {code} in {repo}",
            symptom=(
                f"task {row['task_id']} in {repo}: last attempt failed with {code}: "
                f"{_first_line(row['error']) or 'no error text'}"
            ),
            evidence=(f"{repo}:{db.name}#attempt={row['id']}",),
        )
        yield obs.with_fingerprint(repo.lower())


def _phase_waivers(
    conn: sqlite3.Connection, db: Path, repo: str
) -> Iterator[Observation]:
    sql = "SELECT id, task_id, phase, waived_outcome, reason, actor, timestamp FROM phase_waivers"
    for row in _rows(conn, sql):
        obs = Observation(
            source=f"spec-runner-db:{repo}:phase-waiver:{row['id']}",
            observed_at=_utc(row["timestamp"]),
            reported_by="collector:spec-runner-db",
            kind="problem",
            scope="darkfactory",
            product=None,
            component="spec-runner",
            stage="execute",
            signal=f"phase_waiver={row['phase']}:{row['waived_outcome']}",
            title=f"gate {row['phase']} waived ({row['waived_outcome']})",
            symptom=(
                f"{row['actor']} waived {row['phase']}={row['waived_outcome']} on "
                f"{row['task_id']} in {repo}: {_first_line(row['reason'])}"
            ),
            evidence=(f"{repo}:{db.name}#phase_waiver={row['id']}",),
        )
        yield obs.with_fingerprint()


def _applied_waivers(
    conn: sqlite3.Connection, db: Path, repo: str
) -> Iterator[Observation]:
    sql = "SELECT id, task_id, waiver_class, sanction, timestamp FROM waivers_applied"
    for row in _rows(conn, sql):
        obs = Observation(
            source=f"spec-runner-db:{repo}:waiver-applied:{row['id']}",
            observed_at=_utc(row["timestamp"]),
            reported_by="collector:spec-runner-db",
            kind="problem",
            scope="darkfactory",
            product=None,
            component="spec-runner",
            stage="execute",
            signal=f"waiver_applied={row['waiver_class']}",
            title=f"waiver {row['waiver_class']} applied",
            symptom=(
                f"waiver {row['waiver_class']} ({row['sanction']}) applied to "
                f"{row['task_id']} in {repo}"
            ),
            evidence=(f"{repo}:{db.name}#waiver_applied={row['id']}",),
        )
        yield obs.with_fingerprint()


# --- edge-check decision journals -------------------------------------------

#: Decisions where a human went against a blocking finding.
AGAINST = ("override", "disagree")


def edge_journals(
    runs_root: Path, journal: str = "edge-decisions.jsonl"
) -> Iterator[Observation]:
    """`override` / `disagree` decisions of every run under `runs_root`."""
    for path in sorted(runs_root.glob(f"*/{journal}")):
        run = path.parent.name
        mtime = path.stat().st_mtime
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for n, line in enumerate(lines, 1):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("kind") not in AGAINST:
                continue
            key = row.get("key") or ["", "", ""]
            node, edge, rule = (list(key) + ["", "", ""])[:3]
            obs = Observation(
                source=f"edge-journal:{run}:{n}",
                observed_at=_mtime_iso(mtime),
                reported_by="collector:edge-journal",
                kind="problem",
                scope="darkfactory",
                product=None,
                component="devtools",
                stage="review",
                signal=f"edge-check.{rule}.{row['kind']}",
                title=f"edge-check rule {rule}: human {row['kind']}",
                symptom=(
                    f"run {run}, wave {row.get('wave')}, node {node}, edge {edge}: "
                    f"the human chose {row['kind']} on rule {rule}: "
                    f"{_first_line(str(row.get('answer') or ''))}"
                ),
                evidence=(f"run:{run}/{journal}:{n}",),
            )
            yield obs.with_fingerprint()


def _mtime_iso(mtime: float) -> str:
    return dt.datetime.fromtimestamp(mtime, dt.UTC).isoformat(timespec="seconds")


# --- dfl failure history ----------------------------------------------------


def dfl_history(failures_root: Path) -> Iterator[Observation]:
    """Every recorded `dfl` failure (`<repo-key>/history.jsonl`)."""
    for path in sorted(failures_root.glob("*/history.jsonl")):
        key = path.parent.name
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or not rec.get("time"):
                continue
            command = str(rec.get("command") or "dfl")
            cause = str(rec.get("cause") or "")
            obs = Observation(
                source=f"dfl:{key}:{rec['time']}",
                observed_at=_utc(str(rec["time"])),
                reported_by="collector:dfl-history",
                kind="problem",
                scope="darkfactory",
                product=None,
                component="devtools",
                stage="other",
                signal=f"dfl.{command}.exit={rec.get('exit_code')}",
                title=f"dfl {command}: {_first_line(cause, 80)}",
                symptom=f"dfl {command} exited {rec.get('exit_code')} in {rec.get('cwd_repo') or 'an unknown repo'}: {_first_line(cause)}",
                evidence=(f"dfl-failure:{key}@{rec['time']}",),
            )
            yield obs.with_fingerprint(normalize(cause))


# --- issues labelled `finding` ---------------------------------------------

Api = Callable[[list[str]], str]
_FP_TITLE = re.compile(r"\(fp ([0-9a-f]{6,})\)\s*$")
_REPO_BODY = re.compile(r"(?:repo|репо) `([\w.-]+/[\w.-]+)`")
_FORM_FIELD = "### {label}\n\n"


def real_api(args: list[str]) -> str:
    done = subprocess.run(
        ["gh", "api", *args], capture_output=True, text=True, check=False
    )
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip() or f"gh api: code {done.returncode}")
    return done.stdout


def finding_issues(repo: str, api: Api = real_api) -> Iterator[Observation]:
    """Issues labelled `finding` in `repo` (pages of 100, all states)."""
    page = 1
    while True:
        items = json.loads(
            api(
                [
                    f"repos/{repo}/issues?labels=finding&state=all&per_page=100&page={page}"
                ]
            )
        )
        for item in items:
            if "pull_request" not in item:
                yield _issue(repo, item)
        if len(items) < 100:
            return
        page += 1


def _issue(repo: str, item: dict) -> Observation:
    labels = {lbl["name"] for lbl in item.get("labels", []) if isinstance(lbl, dict)}
    # A body edited in the browser comes with CRLF line ends (DFY-89).
    body = _lf(item.get("body") or "")
    title = _lf(str(item.get("title") or ""))
    kind = _label_value(labels, "kind") or _form(body, "Kind") or "problem"
    scope = _label_value(labels, "scope") or _form(body, "Scope") or "darkfactory"
    target = _form(body, "Repository") or _match(_REPO_BODY, body)
    product = _label_value(labels, "product")
    if scope == "product" and not product:
        product = _slug(target)
    component = _component(scope, target, title)
    match = _FP_TITLE.search(title)
    fp_part = match.group(1) if match else str(item.get("number"))
    obs = Observation(
        source=f"issue:{repo}#{item['number']}",
        observed_at=str(item.get("created_at") or ""),
        reported_by=f"issue:{repo}#{item['number']}",
        kind=kind if kind in schema.KINDS else "problem",
        scope=scope if scope in schema.SCOPES else "darkfactory",
        product=product if scope == "product" else None,
        component=component,
        stage="runtime" if scope == "product" else "other",
        signal=None,
        title=_FP_TITLE.sub("", title).strip() or f"issue #{item['number']}",
        symptom=_form(body, "What was observed") or _FP_TITLE.sub("", title).strip(),
        evidence=(str(item.get("html_url") or f"{repo}#{item['number']}"),),
    )
    return obs.with_fingerprint(repo.lower(), fp_part)


def _lf(text: str) -> str:
    """Text with CRLF and lone CR line ends turned into LF."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _label_value(labels: set[str], prefix: str) -> str | None:
    for name in sorted(labels):
        if name.startswith(prefix + ":"):
            return name.split(":", 1)[1]
    return None


def _form(body: str, label: str) -> str | None:
    start = body.find(_FORM_FIELD.format(label=label))
    if start < 0:
        return None
    rest = body[start + len(_FORM_FIELD.format(label=label)) :]
    value = rest.split("\n### ", 1)[0].strip()
    return None if value in ("", "_No response_") else value


def _match(pattern: re.Pattern[str], text: str) -> str | None:
    m = pattern.search(text)
    return m.group(1) if m else None


def _slug(repo: str | None) -> str:
    name = (repo or "").rsplit("/", 1)[-1].lower()
    return re.sub(r"[^a-z0-9._-]+", "-", name).strip("-") or "unknown"


def _component(scope: str, target: str | None, title: str) -> str:
    if scope == "product":
        return "product"
    name = (target or "").rsplit("/", 1)[-1].lower()
    if name == "dev-tools":
        name = "devtools"
    if name in schema.COMPONENTS:
        return name
    return "devtools"  # reported here; dfl report covers dfl, which lives here
