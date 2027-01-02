"""Monthly product and process metrics into the vault (DF-024 D8, devtools#23).

`python -m findings.metrics --vault <vault> --month YYYY-MM [sources...]`
writes `runs/metrics/YYYY-MM.md`. Every metric is a numerator over a
denominator, split by group: `darkfactory`, `product:<slug>` and, where the
source does not say whose event it was, `unattributed`. A change against the
previous month is shown only when both denominators are at least `MIN_N`
(the threshold is chosen, not derived).

Sources (all optional; a missing one leaves its metrics at n = 0 and the
report says which sources were read):

- spec-runner state DBs: attempts, phase results, phase waivers;
- edge-check decision journals of `dfl` runs (each decision is a human touch);
- merged pull requests of the given repositories (GitHub API);
- the vault itself: findings, `_occurrences.jsonl`, and git history for the
  moment a finding became `resolved`.

Not measured yet, and said so in the report: gate-repair questions (no
journal), the share of triage proposals the owner changed (needs triage PRs,
devtools#24) and eval metrics (devtools#25).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sqlite3
import statistics
import subprocess
import sys
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from findings import schema
from findings.check import FINDINGS_DIR, OCCURRENCES, SKIP
from findings.collect import db_spec, vault_pr
from findings.sources import Api, real_api

MIN_N = 20
OPEN = ("new", "triaged", "accepted")
ESCAPE_STAGES = ("install", "runtime")
AGE_BUCKETS = ((7, "< 7 d"), (30, "7-30 d"), (90, "30-90 d"), (None, "> 90 d"))
UNATTRIBUTED = "unattributed"
METRICS_DIR = "runs/metrics"

Git = Callable[[list[str], Path], str]
Remote = Callable[[Path], str | None]


# --- records -----------------------------------------------------------------


@dataclass(frozen=True)
class Attempt:
    group: str
    task: str  # repo-qualified task id
    at: dt.datetime
    success: bool
    seconds: float
    cost: float | None
    error_code: str | None
    reviewed: bool


@dataclass(frozen=True)
class Event:
    """A timestamped fact with a group and a label (a gate, a decision kind)."""

    group: str
    at: dt.datetime
    label: str = ""


@dataclass(frozen=True)
class FindingRec:
    id: str
    group: str
    kind: str
    stage: str
    status: str
    observed_at: dt.datetime
    resolved_at: dt.datetime | None
    cause_status: str
    regression: str
    occurrences: tuple[dt.datetime, ...]


@dataclass
class Inputs:
    attempts: list[Attempt] = field(default_factory=list)
    phase_runs: list[Event] = field(default_factory=list)
    waivers: list[Event] = field(default_factory=list)
    edge_decisions: list[Event] = field(default_factory=list)
    merges: list[Event] = field(default_factory=list)  # label: "agent"|"human"|""
    findings: list[FindingRec] = field(default_factory=list)
    read: list[str] = field(default_factory=list)  # sources actually read
    notes: list[str] = field(default_factory=list)


# --- groups and time -----------------------------------------------------------


def group_of(repo: str, project: set[str]) -> str:
    """`darkfactory` for a project repo, `product:<slug>` for any other.

    A bare name (a workspace clone directory) matches a project repo by name,
    dashes ignored: the `devtools` clone is the `dev-tools` repository."""
    if repo.lower() in project:
        return "darkfactory"
    if "/" not in repo:
        names = {p.rsplit("/", 1)[-1].replace("-", "") for p in project}
        if repo.lower().replace("-", "") in names:
            return "darkfactory"
    name = repo.rsplit("/", 1)[-1].lower()
    return "product:" + (re.sub(r"[^a-z0-9._-]+", "-", name).strip("-") or "unknown")


def _when(value: object) -> dt.datetime | None:
    """An aware UTC datetime; naive input is UTC (spec-runner writes it so)."""
    if isinstance(value, dt.datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


@dataclass(frozen=True)
class Period:
    start: dt.datetime
    end: dt.datetime  # exclusive

    @classmethod
    def month(cls, text: str) -> Period:
        start = dt.datetime.strptime(text, "%Y-%m").replace(tzinfo=dt.UTC)
        year, month = divmod(start.month, 12)
        return cls(start, start.replace(year=start.year + year, month=month + 1))

    def previous(self) -> Period:
        last = self.start - dt.timedelta(days=1)
        return Period.month(f"{last:%Y-%m}")

    def __contains__(self, at: dt.datetime | None) -> bool:
        return at is not None and self.start <= at < self.end

    @property
    def label(self) -> str:
        return f"{self.start:%Y-%m}"


# --- loading -------------------------------------------------------------------


def load_db(db: Path, repo: str, project: set[str], into: Inputs) -> None:
    """Attempts, phase results and waivers of one spec-runner state DB."""
    if not db.is_file():
        into.notes.append(f"spec-runner DB {repo}: {db} not found")
        return
    group = group_of(repo, project)
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        cols = _columns(conn, "attempts")
        pick = ", ".join(
            c if c in cols else f"NULL AS {c}"
            for c in (
                "task_id",
                "timestamp",
                "success",
                "duration_seconds",
                "cost_usd",
                "error_code",
                "review_status",
            )
        )
        for row in _rows(conn, f"SELECT {pick} FROM attempts ORDER BY id"):
            at = _when(row["timestamp"])
            if at is None:
                continue
            into.attempts.append(
                Attempt(
                    group=group,
                    task=f"{repo}:{row['task_id']}",
                    at=at,
                    success=bool(row["success"]),
                    seconds=float(row["duration_seconds"] or 0.0),
                    cost=row["cost_usd"],
                    error_code=row["error_code"],
                    reviewed=row["review_status"] is not None
                    or row["error_code"] == "REVIEW_REJECTED",
                )
            )
        for table, target in (
            ("phase_results", into.phase_runs),
            ("phase_waivers", into.waivers),
        ):
            for row in _rows(conn, f"SELECT phase, timestamp FROM {table}"):
                at = _when(row["timestamp"])
                if at is not None:
                    target.append(Event(group, at, str(row["phase"])))
    finally:
        conn.close()
    into.read.append(f"spec-runner DB {repo}")


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in _rows(conn, f"PRAGMA table_info({table})")}


def _rows(conn: sqlite3.Connection, sql: str) -> list[sqlite3.Row]:
    try:
        return list(conn.execute(sql))
    except sqlite3.Error:  # a table missing in an older DB
        return []


def _remote(target: Path) -> str | None:
    done = subprocess.run(
        ["git", "-C", str(target), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        return None
    return done.stdout.strip() or None


_SLUG = re.compile(r"[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$")


def load_edge(
    runs_root: Path,
    project: set[str],
    into: Inputs,
    remote: Remote = _remote,
    journal: str = "edge-decisions.jsonl",
) -> None:
    """Every human decision in edge-check journals; the group comes from the
    run's target checkout (`run.json` `target_dir` → its origin)."""
    for path in sorted(runs_root.glob(f"*/{journal}")):
        group = _run_group(path.parent, project, remote)
        at = dt.datetime.fromtimestamp(path.stat().st_mtime, dt.UTC)
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("kind"):
                into.edge_decisions.append(Event(group, at, str(row["kind"])))
    into.read.append(f"edge journals under {runs_root}")


def _run_group(run: Path, project: set[str], remote: Remote) -> str:
    try:
        raw = json.loads((run / "run.json").read_text(encoding="utf-8"))
        url = remote(Path(raw["target_dir"]))
    except (OSError, ValueError, KeyError, TypeError):
        return UNATTRIBUTED
    match = _SLUG.search(url or "")
    return group_of(match.group(1), project) if match else UNATTRIBUTED


def load_merges(
    repos: Iterable[str],
    span: Period,
    project: set[str],
    into: Inputs,
    agent_login: str | None,
    api: Api = real_api,
) -> None:
    """Pull requests merged in `span`; with `agent_login`, who merged each."""
    day = dt.timedelta(days=1)
    window = f"{span.start:%Y-%m-%d}..{span.end - day:%Y-%m-%d}"
    for repo in repos:
        group = group_of(repo, project)
        page = 1
        while True:
            query = f"repo:{repo}+is:pr+is:merged+merged:{window}"
            data = json.loads(
                api([f"search/issues?q={query}&per_page=100&page={page}"])
            )
            items = data.get("items") or []
            for item in items:
                merged = _when((item.get("pull_request") or {}).get("merged_at"))
                if merged is None:
                    continue
                into.merges.append(
                    Event(group, merged, _merger(repo, item, agent_login, api))
                )
            if len(items) < 100:
                break
            page += 1
        into.read.append(f"merged PRs of {repo}")
    if not agent_login:
        into.notes.append(
            "manual merges not counted: no agent login given (--agent-login)"
        )


def _merger(repo: str, item: dict, agent_login: str | None, api: Api) -> str:
    if not agent_login:
        return ""
    pull = json.loads(api([f"repos/{repo}/pulls/{item['number']}"]))
    login = ((pull.get("merged_by") or {}).get("login") or "").lower()
    return "agent" if login == agent_login.lower() else "human"


def _git(argv: list[str], cwd: Path) -> str:
    # Bytes, not `text=True`: an old revision may not be UTF-8, and a lone CR
    # inside a line must not become a line end.
    done = subprocess.run(["git", *argv], cwd=cwd, capture_output=True, check=False)
    return done.stdout.decode("utf-8", "replace") if done.returncode == 0 else ""


def load_findings(vault: Path, into: Inputs, git: Git = _git) -> None:
    """Findings of the vault, their occurrences and when each was resolved."""
    root = vault / FINDINGS_DIR
    occ: dict[str, list[dt.datetime]] = defaultdict(list)
    occ_path = root / OCCURRENCES
    if occ_path.is_file():
        for line in occ_path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            at = _when(rec.get("observed_at")) if isinstance(rec, dict) else None
            if at is not None and rec.get("finding"):
                occ[str(rec["finding"])].append(at)
    for path in sorted(root.glob("F-*.md")):
        if path.name in SKIP:
            continue
        try:
            meta = schema.parse(path.read_text(encoding="utf-8")).meta
        except (OSError, UnicodeDecodeError, schema.FindingError):
            into.notes.append(f"{path.name}: not readable as a finding, skipped")
            continue
        observed = _when(meta.get("observed_at"))
        if observed is None:
            continue
        status = str(meta.get("status"))
        scope = str(meta.get("scope"))
        cause = meta.get("cause") if isinstance(meta.get("cause"), dict) else {}
        into.findings.append(
            FindingRec(
                id=str(meta.get("id")),
                group="darkfactory"
                if scope == "darkfactory"
                else f"product:{meta.get('product')}",
                kind=str(meta.get("kind")),
                stage=str(meta.get("stage")),
                status=status,
                observed_at=observed,
                resolved_at=_resolved_at(vault, path, git)
                if status == "resolved"
                else None,
                cause_status=str(cause.get("status", "unknown")),
                regression=str(meta.get("regression")),
                occurrences=tuple(sorted(occ.get(str(meta.get("id")), []))),
            )
        )
    into.read.append("vault findings")


# Commits that touch a line which may be the top-level `status`. Git's `-G`
# takes a POSIX extended regex; `^` anchors at column 0, so a change of only
# the indented `cause.status` is not a candidate. A candidate can still be a
# line in the Markdown body, so each one is checked by parsing the frontmatter.
STATUS_LINE = r"^status:"
# Enough context lines for the diff to hold the whole file on both sides.
WHOLE_FILE = "--unified=1000000"


def _status(lines: list[str]) -> str | None:
    """The frontmatter `status` as `load_findings` reads it, if any."""
    try:
        return str(schema.parse("\n".join(lines)).meta.get("status"))
    except schema.FindingError:
        return None


def _resolved_at(vault: Path, path: Path, git: Git) -> dt.datetime | None:
    """Commit time of the latest change that made the frontmatter `resolved`.

    One `git log -p` with whole-file context gives, for each candidate commit
    (newest first), the file before and after it; the first commit whose
    status becomes `resolved` wins. A commit whose diff git did not show
    cannot be checked and is taken as is.
    """
    out = git(
        [
            "log",
            "--format=%cI",
            "-p",
            "--no-color",
            "--no-ext-diff",
            WHOLE_FILE,
            "-G",
            STATUS_LINE,
            "--",
            str(path.relative_to(vault)),
        ],
        vault,
    )
    commits: list[tuple[dt.datetime, list[str], list[str], bool]] = []
    in_hunk = False
    # Only "\n" ends a line of git's output. `splitlines()` would also cut a
    # file line at U+2028 or CR, and its rest could look like a commit date.
    for line in out.split("\n"):
        at = _when(line.strip()) if line[:1].isdigit() else None
        if at is not None:
            commits.append((at, [], [], False))
            in_hunk = False
        elif not commits:
            continue
        elif line.startswith("@@"):
            in_hunk = True
            at, old, new, _ = commits[-1]
            commits[-1] = (at, old, new, True)
        elif in_hunk and line[:1] in (" ", "-"):
            commits[-1][1].append(line[1:])
            if line[:1] == " ":
                commits[-1][2].append(line[1:])
        elif in_hunk and line[:1] == "+":
            commits[-1][2].append(line[1:])
    for at, old, new, shown in commits:
        if not shown:
            return at
        if _status(new) == "resolved" and _status(old) != "resolved":
            return at
    return None


# --- metrics -------------------------------------------------------------------


@dataclass(frozen=True)
class Ratio:
    num: float
    den: float

    @property
    def value(self) -> float | None:
        return self.num / self.den if self.den else None


@dataclass(frozen=True)
class Row:
    """One line of the report: a metric for one group (and maybe one gate)."""

    section: str
    metric: str
    group: str
    now: Ratio
    before: Ratio
    unit: str = "ratio"  # "ratio" | "percent"

    @property
    def trend(self) -> str:
        if self.now.den < MIN_N or self.before.den < MIN_N:
            return f"n < {MIN_N}"
        a, b = self.now.value, self.before.value
        if a is None or b is None:
            return "—"
        return f"{a - b:+.2f}" if self.unit == "ratio" else f"{(a - b) * 100:+.0f} pp"


def _groups(*seqs: Iterable[object]) -> list[str]:
    found = {getattr(x, "group") for seq in seqs for x in seq}
    return ["all", *sorted(found)]


def _in(group: str, rec: object) -> bool:
    return group == "all" or getattr(rec, "group") == group


def headline(inp: Inputs, span: Period, group: str) -> Ratio:
    """Human touches per merged change."""
    touches = sum(
        1
        for seq in (inp.edge_decisions, inp.waivers)
        for e in seq
        if _in(group, e) and e.at in span
    )
    merges = [m for m in inp.merges if _in(group, m) and m.at in span]
    touches += sum(1 for m in merges if m.label == "human")
    return Ratio(touches, len(merges))


def _tasks(inp: Inputs, group: str) -> dict[str, list[Attempt]]:
    out: dict[str, list[Attempt]] = defaultdict(list)
    for a in inp.attempts:
        if _in(group, a):
            out[a.task].append(a)
    for attempts in out.values():
        attempts.sort(key=lambda a: a.at)
    return out


def _succeeded_in(tasks: dict[str, list[Attempt]], span: Period) -> list[list[Attempt]]:
    """Tasks whose first successful attempt falls in `span`, up to it."""
    out = []
    for attempts in tasks.values():
        for i, a in enumerate(attempts):
            if a.success:
                if a.at in span:
                    out.append(attempts[: i + 1])
                break
    return out


def first_pass_yield(inp: Inputs, span: Period, group: str) -> Ratio:
    started = [t for t in _tasks(inp, group).values() if t[0].at in span]
    return Ratio(sum(1 for t in started if t[0].success), len(started))


def attempts_per_success(inp: Inputs, span: Period, group: str) -> Ratio:
    done = _succeeded_in(_tasks(inp, group), span)
    return Ratio(sum(len(t) for t in done), len(done))


def cost_per_success(inp: Inputs, span: Period, group: str) -> Ratio:
    done = _succeeded_in(_tasks(inp, group), span)
    return Ratio(sum(a.cost or 0.0 for t in done for a in t), len(done))


def hours_per_success(inp: Inputs, span: Period, group: str) -> Ratio:
    done = _succeeded_in(_tasks(inp, group), span)
    return Ratio(sum(a.seconds for t in done for a in t) / 3600, len(done))


def review_rejection(inp: Inputs, span: Period, group: str) -> Ratio:
    seen = [a for a in inp.attempts if _in(group, a) and a.at in span and a.reviewed]
    return Ratio(sum(1 for a in seen if a.error_code == "REVIEW_REJECTED"), len(seen))


def gate_override(inp: Inputs, span: Period, group: str, gate: str) -> Ratio:
    def count(seq: list[Event]) -> int:
        return sum(1 for e in seq if _in(group, e) and e.label == gate and e.at in span)

    return Ratio(count(inp.waivers), count(inp.phase_runs))


def escape_rate(inp: Inputs, span: Period, group: str) -> Ratio:
    problems = [
        f
        for f in inp.findings
        if _in(group, f) and f.kind == "problem" and f.observed_at in span
    ]
    return Ratio(sum(1 for f in problems if f.stage in ESCAPE_STAGES), len(problems))


def _open_at(f: FindingRec, at: dt.datetime) -> bool:
    if f.observed_at >= at:
        return False
    if f.status in OPEN:
        return True
    return f.status == "resolved" and f.resolved_at is not None and f.resolved_at >= at


def untriaged(inp: Inputs, span: Period, group: str) -> Ratio:
    """`new` among open findings — a snapshot of today's files, not of `span`."""
    live = [f for f in inp.findings if _in(group, f) and f.status in OPEN]
    return Ratio(sum(1 for f in live if f.status == "new"), len(live))


def recurrence(inp: Inputs, span: Period, group: str) -> Ratio:
    """Findings seen in `span` that had been seen before (a repeat or a reopen)."""
    seen = [
        f
        for f in inp.findings
        if _in(group, f) and any(at in span for at in f.occurrences)
    ]
    again = sum(1 for f in seen if any(at < span.start for at in f.occurrences))
    return Ratio(again, len(seen))


def regression_coverage(inp: Inputs, span: Period, group: str) -> Ratio:
    """Confirmed problems that have a regression case (a snapshot of today)."""
    confirmed = [
        f
        for f in inp.findings
        if _in(group, f) and f.kind == "problem" and f.cause_status == "confirmed"
    ]
    return Ratio(
        sum(1 for f in confirmed if f.regression.startswith("case:")), len(confirmed)
    )


def open_by_age(inp: Inputs, at: dt.datetime, group: str) -> list[tuple[str, int]]:
    live = [f for f in inp.findings if _in(group, f) and _open_at(f, at)]
    out = []
    low = 0
    for high, label in AGE_BUCKETS:
        n = sum(
            1
            for f in live
            if low <= (at - f.observed_at).days
            and (high is None or (at - f.observed_at).days < high)
        )
        out.append((label, n))
        low = high or low
    return out


def days_to_resolve(inp: Inputs, span: Period, group: str) -> list[float]:
    return sorted(
        (f.resolved_at - f.observed_at).total_seconds() / 86400
        for f in inp.findings
        if _in(group, f) and f.resolved_at in span and f.resolved_at is not None
    )


Metric = Callable[[Inputs, Period, str], Ratio]

PRODUCT: tuple[tuple[str, Metric, str], ...] = (
    ("first-pass yield", first_pass_yield, "percent"),
    ("attempts per successful task", attempts_per_success, "ratio"),
    ("review rejection rate", review_rejection, "percent"),
    ("escape rate", escape_rate, "percent"),
    ("cost per successful task, USD", cost_per_success, "ratio"),
    ("hours per successful task", hours_per_success, "ratio"),
)
PROCESS: tuple[tuple[str, Metric, str], ...] = (
    ("recurrence rate", recurrence, "percent"),
    ("untriaged backlog (today)", untriaged, "percent"),
    ("regression coverage (today)", regression_coverage, "percent"),
)


def rows(inp: Inputs, span: Period) -> list[Row]:
    prev = span.previous()
    out: list[Row] = []

    def add(section: str, name: str, fn: Metric, unit: str, groups: list[str]) -> None:
        for g in groups:
            now = fn(inp, span, g)
            if g != "all" and now.den == 0 and now.num == 0:
                continue
            out.append(Row(section, name, g, now, fn(inp, prev, g), unit))

    touch_groups = _groups(inp.edge_decisions, inp.waivers, inp.merges)
    add("Headline", "human touches per merged change", headline, "ratio", touch_groups)
    task_groups = _groups(inp.attempts, inp.findings)
    for name, fn, unit in PRODUCT:
        add("Product", name, fn, unit, task_groups)
    for gate in sorted({e.label for e in (*inp.phase_runs, *inp.waivers)}):

        def fn(i: Inputs, s: Period, g: str, gate: str = gate) -> Ratio:
            return gate_override(i, s, g, gate)

        add(
            "Product",
            f"gate override rate: {gate}",
            fn,
            "percent",
            _groups(inp.phase_runs, inp.waivers),
        )
    for name, fn, unit in PROCESS:
        add("Process", name, fn, unit, _groups(inp.findings))
    return out


# --- rendering -----------------------------------------------------------------


def _num(x: float) -> str:
    return f"{x:g}" if float(x).is_integer() else f"{x:.2f}"


def _value(r: Ratio, unit: str) -> str:
    v = r.value
    if v is None:
        return "—"
    return f"{v * 100:.0f}%" if unit == "percent" else f"{v:.2f}"


def render(inp: Inputs, span: Period, generated: dt.datetime) -> str:
    asof = min(generated, span.end)
    lines = [
        "---",
        f"title: Metrics {span.label}",
        "type: metrics",
        "generated: true",
        f"period: {span.label}",
        f"generated_at: {generated.isoformat(timespec='seconds')}",
        "---",
        "",
        f"# Metrics {span.label}",
        "",
        (
            "Computed by `findings.metrics` (DF-024 D8). Each value is numerator / "
            f"denominator; the change against {span.previous().label} is shown only "
            f"when both denominators are at least {MIN_N}. Metrics marked *today* "
            "describe the vault as it is now, not at the end of the month."
        ),
        "",
        "Sources read: " + ("; ".join(inp.read) or "none") + ".",
        "",
    ]
    by_section: dict[str, list[Row]] = defaultdict(list)
    for r in rows(inp, span):
        by_section[r.section].append(r)
    for section in ("Headline", "Product", "Process"):
        lines += [f"## {section}", ""]
        if section == "Headline":
            lines += [
                (
                    "Touches = edge-check decisions + gate waivers + merges by a "
                    "human; denominator = merged pull requests."
                ),
                "",
            ]
        lines += [
            f"| metric | group | num | den | value | vs {span.previous().label} |",
            "|---|---|---:|---:|---:|---|",
        ]
        for r in by_section.get(section, []):
            lines.append(
                f"| {r.metric} | {r.group} | {_num(r.now.num)} | {_num(r.now.den)} "
                f"| {_value(r.now, r.unit)} | {r.trend} |"
            )
        lines.append("")
        if section == "Process":
            lines += _process_extra(inp, span, asof)
    lines += [
        "## Not measured yet",
        "",
        "- gate-repair questions in the headline: `dfl` keeps no journal of them;",
        "- share of triage proposals the owner changed: needs triage PRs (devtools#24);",
        (
            "- eval pass rate, regressions, steward `blocking_recall` / `precision`"
            " / `false_block_rate`: needs `df-eval` (devtools#25)."
        ),
    ]
    lines += [f"- {n}" for n in inp.notes]
    return "\n".join(lines) + "\n"


def _process_extra(inp: Inputs, span: Period, asof: dt.datetime) -> list[str]:
    out = [
        f"Open findings by age at {asof:%Y-%m-%d %H:%M} UTC:",
        "",
        "| group | " + " | ".join(label for _, label in AGE_BUCKETS) + " |",
        "|---|" + "---:|" * len(AGE_BUCKETS),
    ]
    for g in _groups(inp.findings):
        counts = open_by_age(inp, asof, g)
        out.append(f"| {g} | " + " | ".join(str(n) for _, n in counts) + " |")
    out += ["", "Time to resolve, findings resolved in the month (days):", ""]
    out += ["| group | n | median | max |", "|---|---:|---:|---:|"]
    for g in _groups(inp.findings):
        days = days_to_resolve(inp, span, g)
        med = f"{statistics.median(days):.1f}" if days else "—"
        top = f"{days[-1]:.1f}" if days else "—"
        out.append(f"| {g} | {len(days)} | {med} | {top} |")
    return [*out, ""]


# --- CLI -----------------------------------------------------------------------


def _month(text: str) -> str:
    try:
        Period.month(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM, got {text!r}") from None
    return text


def _default_project() -> set[str]:
    from lite.report import project_slugs

    return project_slugs()


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="findings.metrics")
    parser.add_argument("--vault", type=Path, required=True)
    parser.add_argument("--month", type=_month, required=True, metavar="YYYY-MM")
    parser.add_argument("--workspace", type=Path)
    parser.add_argument(
        "--spec-runner-db", action="append", type=db_spec, metavar="OWNER/NAME=PATH"
    )
    parser.add_argument("--runs-root", type=Path)
    parser.add_argument(
        "--repo",
        action="append",
        default=[],
        metavar="OWNER/NAME",
        help="count merged PRs of this repository (default: every project repo)",
    )
    parser.add_argument(
        "--no-merges", action="store_true", help="do not read merged PRs (offline)"
    )
    parser.add_argument("--agent-login", help="the agent's GitHub login")
    parser.add_argument(
        "--project",
        action="append",
        metavar="OWNER/NAME",
        help="a DarkFactory repository (default: devtools origin + components)",
    )
    parser.add_argument("--pr", action="store_true", help="commit and open a vault PR")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if not (args.vault / ".git").exists():
        print(f"findings.metrics: {args.vault}: not a git checkout", file=sys.stderr)
        return 2
    project = {p.lower() for p in args.project} if args.project else _default_project()
    span = Period.month(args.month)
    inp = gather(args, span, project)
    now = dt.datetime.now(dt.UTC)
    out = args.vault / METRICS_DIR / f"{span.label}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(inp, span, now), encoding="utf-8")
    print(out)
    if args.pr:
        try:
            print(
                vault_pr(
                    args.vault,
                    branch=f"metrics/{span.label}-{now:%Y%m%d%H%M}",
                    paths=[str(out.relative_to(args.vault))],
                    title=f"metrics: {span.label}",
                    body=f"Generated {now:%Y-%m-%d %H:%M} UTC by `findings.metrics` "
                    "(DF-024 D8).\n",
                )
            )
        except RuntimeError as exc:
            print(f"findings.metrics: PR not opened: {exc}", file=sys.stderr)
            return 2
    return 0


def gather(args: argparse.Namespace, span: Period, project: set[str]) -> Inputs:
    """Read every requested source; a broken one is a note, not a crash."""
    inp = Inputs()
    dbs: list[tuple[str, Path]] = list(args.spec_runner_db or [])
    if args.workspace:
        for db in sorted(args.workspace.glob("*/spec/.executor*state.db")):
            dbs.append((db.parent.parent.name, db))
    jobs: list[tuple[str, Callable[[], None]]] = [
        (f"spec-runner DB {repo}", lambda r=repo, d=db: load_db(d, r, project, inp))
        for repo, db in dbs
    ]
    if args.runs_root:
        jobs.append(("edge journals", lambda: load_edge(args.runs_root, project, inp)))
    repos = args.repo or sorted(project)
    if repos and not args.no_merges:
        both = Period(span.previous().start, span.end)
        jobs.append(
            (
                "merged PRs",
                lambda: load_merges(repos, both, project, inp, args.agent_login),
            )
        )
    jobs.append(("vault findings", lambda: load_findings(args.vault, inp)))
    for name, job in jobs:
        try:
            job()
        except (
            OSError,
            ValueError,
            RuntimeError,
            KeyError,
            TypeError,
            sqlite3.Error,
        ) as exc:
            inp.notes.append(f"{name}: skipped: {exc}")
            print(f"findings.metrics: {name}: skipped: {exc}", file=sys.stderr)
    return inp


if __name__ == "__main__":
    sys.exit(main())
