"""Collect findings into a vault checkout (devtools#22, DF-024 D3).

    uv run --frozen python -m findings.collect --vault <vault> \\
        [--workspace <dir>] [--spec-runner-db <owner/name>=<path>]... \\
        [--runs-root <dir>] [--dfl-failures <dir>] [--issues <owner/name>] [--pr]

Every source is opt-in by its flag. `--workspace` finds
`<dir>/<repo>/spec/.executor*state.db` and names the repo by its directory.
Without `--pr` the vault working tree is changed and nothing is committed;
with `--pr` the changes go to a new branch `findings/<date>-<time>` and one PR.
A failing source is reported on stderr and skipped; the others still run.
Exit 0 — done (changed or not), 2 — the vault is not usable or the PR failed.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

from findings import sources, store
from findings.check import FINDINGS_DIR, check
from findings.sources import Observation

Run = Callable[[list[str], Path], subprocess.CompletedProcess]


def _workspace_dbs(workspace: Path) -> Iterator[tuple[str, Path]]:
    for db in sorted(workspace.glob("*/spec/.executor*state.db")):
        yield db.parent.parent.name, db


def db_spec(spec: str) -> tuple[str, Path]:
    """Parse OWNER/NAME=PATH; anything else is a usage error, never a scan of '.'."""
    repo, sep, path = spec.partition("=")
    owner, slash, name = repo.partition("/")
    if not (sep and path and owner and slash and name and "/" not in name):
        raise argparse.ArgumentTypeError(f"expected OWNER/NAME=PATH, got {spec!r}")
    return repo, Path(path)


def _spec_runner_db(db: Path, repo: str) -> Iterable[Observation]:
    """`sources.spec_runner_db`, but a path that is not a file is an error.

    `sources.spec_runner_db` yields nothing for a DB it cannot open, which
    makes a typo in `--spec-runner-db` look like "no findings".
    """
    if not db.is_file():
        reason = "not a file" if db.exists() else "no such file"
        raise FileNotFoundError(reason)
    return sources.spec_runner_db(db, repo)


def gather(args: argparse.Namespace) -> list[Observation]:
    """All observations of the requested sources; a broken source is skipped."""
    jobs: list[tuple[str, Callable[[], Iterable[Observation]]]] = []
    dbs = list(_workspace_dbs(args.workspace)) if args.workspace else []
    dbs.extend(args.spec_runner_db or [])
    for repo, db in dbs:
        jobs.append(
            (f"spec-runner db {db}", lambda r=repo, d=db: _spec_runner_db(d, r))
        )
    if args.runs_root:
        jobs.append(("edge journals", lambda: sources.edge_journals(args.runs_root)))
    if args.dfl_failures:
        jobs.append(("dfl history", lambda: sources.dfl_history(args.dfl_failures)))
    if args.issues:
        jobs.append(("issues", lambda: sources.finding_issues(args.issues)))
    out: list[Observation] = []
    for name, job in jobs:
        try:
            out.extend(job())
        except (
            OSError,
            ValueError,
            RuntimeError,
            KeyError,
            TypeError,
            sqlite3.Error,
        ) as exc:
            print(f"findings.collect: {name}: skipped: {exc}", file=sys.stderr)
    return out


def _run(argv: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)


def open_pr(
    vault: Path, summary: store.Summary, now: dt.datetime, run: Run = _run
) -> str:
    """Commit `findings/` on a new branch, push it, open one PR; return its URL."""
    body = (
        f"Collected {now:%Y-%m-%d %H:%M} UTC by `findings.collect` (DF-024).\n\n"
        f"- new findings: {', '.join(summary.new) or 'none'}\n"
        f"- reopened: {', '.join(summary.reopened) or 'none'}\n"
        f"- occurrences added: {summary.occurrences}\n\n"
        "Fact fields come from machine signals. Interpretation is empty: "
        "triage is a separate PR.\n"
    )
    return vault_pr(
        vault,
        branch=f"findings/{now:%Y-%m-%d-%H%M}",
        paths=[FINDINGS_DIR],
        title=f"findings: collected {now:%Y-%m-%d %H:%M}",
        body=body,
        run=run,
    )


def vault_pr(
    vault: Path,
    *,
    branch: str,
    paths: list[str],
    title: str,
    body: str,
    run: Run = _run,
) -> str:
    """Commit `paths` on a new branch of `vault`, push, open a PR; return its URL."""
    base = _ok(run(["git", "rev-parse", "--abbrev-ref", "HEAD"], vault)).strip()
    steps = [
        ["git", "switch", "-c", branch],
        ["git", "add", "--", *paths],
        ["git", "commit", "-m", title],
        ["git", "push", "-u", "origin", branch],
    ]
    for argv in steps:
        _ok(run(argv, vault))
    return _ok(
        run(
            [
                "gh",
                "pr",
                "create",
                "--base",
                base,
                "--head",
                branch,
                "--title",
                title,
                "--body",
                body,
            ],
            vault,
        )
    ).strip()


def _ok(done: subprocess.CompletedProcess) -> str:
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip()
        raise RuntimeError(f"{' '.join(map(str, done.args))}: {detail}")
    return done.stdout or ""


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="findings.collect")
    parser.add_argument("--vault", type=Path, required=True)
    parser.add_argument("--workspace", type=Path)
    parser.add_argument(
        "--spec-runner-db", action="append", type=db_spec, metavar="OWNER/NAME=PATH"
    )
    parser.add_argument("--runs-root", type=Path)
    parser.add_argument("--dfl-failures", type=Path)
    parser.add_argument("--issues", metavar="OWNER/NAME")
    parser.add_argument(
        "--pr", action="store_true", help="commit to a branch and open a PR"
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    if not (args.vault / ".git").exists():
        print(f"findings.collect: {args.vault}: not a git checkout", file=sys.stderr)
        return 2
    now = dt.datetime.now(dt.UTC)
    summary = store.apply(args.vault, gather(args), now.date())
    print(
        f"new {len(summary.new)}, reopened {len(summary.reopened)}, "
        f"occurrences {summary.occurrences}, already known {summary.skipped}"
    )
    problems = check(args.vault)
    for line in problems:
        print(
            f"findings.collect: written file fails the check: {line}", file=sys.stderr
        )
    if problems:
        return 2
    if args.pr and summary.changed():
        try:
            print(open_pr(args.vault, summary, now))
        except RuntimeError as exc:
            print(f"findings.collect: PR not opened: {exc}", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
