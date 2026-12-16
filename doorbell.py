#!/usr/bin/env python3
"""doorbell — notice work waiting for an agent and call the existing entry point.

Nobody should have to tell an agent by hand that a review or a task waits for
it. One `tick` looks at two sources of truth and triggers what the fleet
already has; it adds no reviewer, no publisher and no merge of its own.

* **Review.** The forge says who must review: an open, non-draft pull request
  in a manifest repository with a review requested from the agent account.
  The doorbell runs the standard two-step flow of `review-pr.sh` (`--dry-run
  --write-verdict`, then `--use-verdict`). The paid-round budget and the stop
  rule stay where they are, in that script: exit 6 is recorded as "owner
  decision needed" and is not retried.
* **Review on OneDev.** With `--onedev-root` and `--onedev-env` the same is
  done for the LAN forge: `scripts/forge/onedev-pending.sh` lists the open
  pull requests whose review record for the account of the env file is
  pending, and `review-pr.sh` runs against the clone under `--onedev-root`.
  The env file is passed by path and never read here.
* **Author.** The tracker says who must write: a Backlog card assigned to the
  author account whose title carries `[todo://<repo>/<id>]`. The doorbell runs
  `todo_worker.py --mode execute`; its context gate decides whether execution
  is allowed, and it never commits, pushes or opens a pull request. The edited
  checkout and the result file wait for a person. A dirty checkout makes the
  worker refuse the next item of that repository, which is the lane rule.

Every (pull request, head) and every card is handled once and remembered in
the state file, whatever the outcome; only "head moved" (exit 4) is retried.
To run something again, delete its key from the state file. Card titles and
pull request data are untrusted: a title is used only through one strict
pattern, and nothing from the forge reaches a shell.

The tracker is read through its MCP launcher over stdio (`--tracker-cmd`), so
this file holds no tracker credentials and reads none.

Usage:

    doorbell.py tick --root .. --reviewer <agent-login>
    doorbell.py tick --root .. --reviewer <agent-login> \\
        --tracker-cmd ~/.config/huly/huly-mcp.sh --project DFY \\
        --author-assignee codex@openai.com
    doorbell.py tick --root .. --reviewer <agent-login> --dry-run
    doorbell.py tick --root .. --reviewer <agent-login> \\
        --onedev-root ../onedev-fleet --onedev-env ~/.config/onedev/<agent>.env

Stop switch: if the file given by `--stop-file` exists, a tick does nothing.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import re
import subprocess
import sys
import tempfile
import threading
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DEFAULT_STATE = Path.home() / ".local/state/doorbell"
DEFAULT_STOP = Path.home() / ".config/doorbell/STOP"
READY_STATUS = "Backlog"
HEAD_MOVED = 4
REVIEW_MEANING = {
    0: "approve published",
    1: "request-changes published",
    2: "configuration or PR state",
    3: "reviewer did not run",
    6: "owner decision needed: budget or stop rule",
}
WORKER_MEANING = {
    0: "worker finished; checkout and result wait for a person",
    2: "bad input or dirty checkout",
    3: "harness did not return a result",
    4: "context gate refused execution",
}
_TODO_URI = re.compile(
    r"\[(todo://[a-z0-9][a-z0-9._-]{0,63}/[a-z0-9][a-z0-9._-]{0,63})\]"
)
_PENDING_LINE = re.compile(r"([1-9][0-9]{0,8}) ([0-9a-f]{40})")
_GH_REPO = re.compile(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?$")
GH_TIMEOUT_S = 60
RUN_TIMEOUT_S = 3600
TRACKER_TIMEOUT_S = 120

Run = Callable[[list[str], int], subprocess.CompletedProcess[str]]
Cards = Callable[[], list[dict[str, Any]]]


class DoorbellError(Exception):
    """A source could not be read; the message is for the operator."""


@dataclass(frozen=True)
class Repo:
    """One manifest repository: clone directory and GitHub `owner/name`."""

    git_dir: str
    slug: str


@dataclass(frozen=True)
class Settings:
    """What one tick needs; built from the command line."""

    root: Path
    repos: list[Repo]
    reviewer: str
    state_file: Path
    dry_run: bool = False
    onedev_root: Path | None = None
    onedev_env: Path | None = None


def main(argv: list[str] | None = None) -> int:
    """Entry point; returns the process exit code."""
    args = _parse(argv)
    if args.stop_file.exists():
        print(f"doorbell: stop file {args.stop_file} exists, nothing done")
        return 0
    settings = Settings(
        root=args.root.resolve(),
        repos=manifest_repos(args.manifest),
        reviewer=args.reviewer,
        state_file=args.state / "state.json",
        dry_run=args.dry_run,
        onedev_root=args.onedev_root and args.onedev_root.resolve(),
        onedev_env=args.onedev_env and args.onedev_env.expanduser().resolve(),
    )
    if (settings.onedev_root is None) != (settings.onedev_env is None):
        print("doorbell: --onedev-root and --onedev-env go together", file=sys.stderr)
        return 2
    cards: Cards | None = None
    if args.tracker_cmd is not None:
        if not args.author_assignee:
            print("doorbell: --tracker-cmd needs --author-assignee", file=sys.stderr)
            return 2
        cards = tracker_cards(args.tracker_cmd, args.project, args.author_assignee)
    with single_instance(args.state) as acquired:
        if not acquired:
            print("doorbell: another tick is running, nothing done")
            return 0
        report, failed = tick(settings, run_command, cards)
    for line in report:
        print(f"doorbell: {line}")
    return 1 if failed else 0


def tick(settings: Settings, run: Run, cards: Cards | None) -> tuple[list[str], bool]:
    """One pass over both sources; returns report lines and a failure flag."""
    state = _load_state(settings.state_file)
    report: list[str] = []
    failed = False
    steps: list[Callable[[], list[str]]] = [lambda: ring_reviews(settings, run, state)]
    if settings.onedev_root is not None:
        steps.append(lambda: ring_onedev_reviews(settings, run, state))
    if cards is not None:
        steps.append(lambda: ring_authors(settings, run, cards, state))
    for step in steps:
        try:
            report += step()
        except DoorbellError as err:
            report.append(f"error: {err}")
            failed = True
    return report, failed


def ring_reviews(settings: Settings, run: Run, state: dict[str, str]) -> list[str]:
    """Run the review script for every pull request that asks for the agent."""
    report: list[str] = []
    for repo in settings.repos:
        for number, head in pending_reviews(repo, settings.reviewer, run):
            key = f"review:{repo.slug}#{number}@{head}"
            label = f"{repo.slug}#{number} at {head[:12]}"
            if key in state:
                continue
            if settings.dry_run:
                report.append(f"would review {label}")
                continue
            code = review(repo.git_dir, number, run)
            report.append(_review_outcome(settings, state, key, label, code))
    return report


def ring_onedev_reviews(
    settings: Settings, run: Run, state: dict[str, str]
) -> list[str]:
    """The same for the LAN forge, for every manifest repository cloned there."""
    assert settings.onedev_root is not None and settings.onedev_env is not None
    prefix = [
        "env",
        f"FLEET_ROOT={settings.onedev_root}",
        f"REVIEW_ONEDEV_ENV={settings.onedev_env}",
    ]
    report: list[str] = []
    for repo in settings.repos:
        if not (settings.onedev_root / repo.git_dir / ".git").exists():
            continue
        for number, head in onedev_pending(repo.git_dir, prefix, run):
            key = f"review:onedev:{repo.git_dir}#{number}@{head}"
            label = f"onedev {repo.git_dir}#{number} at {head[:12]}"
            if key in state:
                continue
            if settings.dry_run:
                report.append(f"would review {label}")
                continue
            code = review(repo.git_dir, number, run, prefix)
            report.append(_review_outcome(settings, state, key, label, code))
    return report


def onedev_pending(git_dir: str, prefix: list[str], run: Run) -> list[tuple[int, str]]:
    """Open pull requests on OneDev that wait for the profile's account."""
    script = str(HERE / "scripts" / "forge" / "onedev-pending.sh")
    done = run([*prefix, "sh", script, git_dir], GH_TIMEOUT_S)
    if done.returncode != 0:
        raise DoorbellError(f"onedev-pending.sh failed for {git_dir}")
    pulls: list[tuple[int, str]] = []
    for line in done.stdout.splitlines():
        match = _PENDING_LINE.fullmatch(line)
        if match is None:
            raise DoorbellError(f"unreadable onedev-pending.sh answer for {git_dir}")
        pulls.append((int(match.group(1)), match.group(2)))
    return pulls


def _review_outcome(
    settings: Settings, state: dict[str, str], key: str, label: str, code: int
) -> str:
    if code == HEAD_MOVED:
        return f"review {label}: head moved, will retry"
    meaning = REVIEW_MEANING.get(code, "unknown exit code")
    _remember(settings.state_file, state, key, f"{code}: {meaning}")
    return f"review {label}: exit {code}, {meaning}"


def pending_reviews(repo: Repo, reviewer: str, run: Run) -> list[tuple[int, str]]:
    """Open non-draft pull requests with a review requested from `reviewer`."""
    done = run(
        [
            "gh", "pr", "list", "-R", repo.slug, "--state", "open",
            "--search", f"review-requested:{reviewer}",
            "--json", "number,headRefOid,isDraft",
        ],
        GH_TIMEOUT_S,
    )  # fmt: skip
    if done.returncode != 0:
        raise DoorbellError(f"gh pr list failed for {repo.slug}")
    try:
        pulls = json.loads(done.stdout)
        return [(p["number"], p["headRefOid"]) for p in pulls if not p["isDraft"]]
    except (ValueError, KeyError, TypeError) as err:
        raise DoorbellError(f"unreadable gh answer for {repo.slug}") from err


def review(git_dir: str, number: int, run: Run, prefix: list[str] | None = None) -> int:
    """The standard two-step review: one paid call, then publication."""
    base = [*(prefix or []), "sh", str(HERE / "review-pr.sh"), git_dir, str(number)]
    with tempfile.TemporaryDirectory(prefix="doorbell-") as tmp:
        verdict = str(Path(tmp) / "verdict")
        first = run([*base, "--dry-run", "--write-verdict", verdict], RUN_TIMEOUT_S)
        if first.returncode not in (0, 1):
            return first.returncode
        return run([*base, "--use-verdict", verdict], RUN_TIMEOUT_S).returncode


def ring_authors(
    settings: Settings, run: Run, cards: Cards, state: dict[str, str]
) -> list[str]:
    """Run the worker for every ready card that names a plan item."""
    known = {repo.git_dir for repo in settings.repos}
    report: list[str] = []
    for card in cards():
        ident = str(card.get("identifier", "?"))
        match = _TODO_URI.search(str(card.get("title", "")))
        key = f"author:{ident}"
        if match is None or key in state:
            continue
        uri = match.group(1)
        if uri.split("/")[2] not in known:
            report.append(f"skip {ident}: {uri} is not a manifest repository")
            continue
        if settings.dry_run:
            report.append(f"would run worker for {ident} {uri}")
            continue
        code = run(worker_command(settings.root, uri), RUN_TIMEOUT_S).returncode
        meaning = WORKER_MEANING.get(code, "unknown exit code")
        _remember(settings.state_file, state, key, f"{code}: {meaning}")
        report.append(f"author {ident} {uri}: exit {code}, {meaning}")
    return report


def worker_command(root: Path, uri: str) -> list[str]:
    """The `todo_worker.py` call for one plan item, in execute mode."""
    return [
        "uv", "run", "--frozen", "python",
        str(HERE / "todo_worker.py"), "--root", str(root),
        "--manifest", str(HERE / "release-manifest.toml"),
        "--uri", uri, "--mode", "execute",
    ]  # fmt: skip


def tracker_cards(command: Path, project: str, assignee: str) -> Cards:
    """A reader of ready cards assigned to `assignee`, over MCP stdio."""

    def read() -> list[dict[str, Any]]:
        arguments = {
            "project": project,
            "status": READY_STATUS,
            "assignee": assignee,
            "limit": 50,
        }
        result = mcp_call([str(command)], "list_issues", arguments)
        rows = (result.get("structuredContent") or {}).get("result")
        if result.get("isError") or not isinstance(rows, list):
            raise DoorbellError("tracker did not return a card list")
        return [row for row in rows if isinstance(row, dict)]

    return read


def mcp_call(command: list[str], tool: str, arguments: dict[str, Any]) -> Any:
    """Call one tool of an MCP server started as `command`; return its result."""
    init = {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "doorbell", "version": "1"},
    }
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": init},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
    ]
    try:
        server = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except OSError as err:
        raise DoorbellError(f"tracker launcher did not start: {err}") from err
    # stdin stays open until the answer is read: the server exits on EOF.
    watchdog = threading.Timer(TRACKER_TIMEOUT_S, server.kill)
    watchdog.start()
    try:
        assert server.stdin is not None and server.stdout is not None
        server.stdin.write("".join(json.dumps(m) + "\n" for m in messages))
        server.stdin.flush()
        for line in server.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("id") == 2:
                if "result" not in message:
                    raise DoorbellError("tracker refused the call")
                return message["result"]
    except OSError as err:
        raise DoorbellError("tracker connection broke") from err
    finally:
        watchdog.cancel()
        server.kill()
        server.wait()
    raise DoorbellError("tracker closed without an answer")


def manifest_repos(manifest: Path) -> list[Repo]:
    """Repositories of the release manifest that live on GitHub."""
    data = tomllib.loads(manifest.read_text(encoding="utf-8"))
    repos: list[Repo] = []
    for section in ("cores", "apps", "tools"):
        for entry in data.get(section, {}).values():
            match = _GH_REPO.search(str(entry.get("repo_url", "")))
            if match is not None and entry.get("git_dir"):
                repos.append(Repo(git_dir=entry["git_dir"], slug=match.group(1)))
    return repos


def run_command(argv: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    """Run one command; only stdout is captured, the rest goes to the journal."""
    try:
        return subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            text=True,
            timeout=timeout,
            cwd=HERE,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as err:
        raise DoorbellError(f"{argv[0]} did not finish: {type(err).__name__}") from err


@contextmanager
def single_instance(state_dir: Path) -> Iterator[bool]:
    """Hold the tick lock; yields False when another tick has it."""
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / "lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _remember(path: Path, state: dict[str, str], key: str, value: str) -> None:
    state[key] = value
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _load_state(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="doorbell",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)
    tick_cmd = sub.add_parser("tick", help="one pass over reviews and cards")
    tick_cmd.add_argument("--root", required=True, type=Path, help="workspace")
    tick_cmd.add_argument("--reviewer", required=True, help="agent forge login")
    tick_cmd.add_argument(
        "--manifest", type=Path, default=HERE / "release-manifest.toml"
    )
    tick_cmd.add_argument("--tracker-cmd", type=Path, default=None)
    tick_cmd.add_argument("--project", default="DFY")
    tick_cmd.add_argument("--author-assignee", default=None)
    tick_cmd.add_argument(
        "--onedev-root", type=Path, default=None, help="directory of OneDev clones"
    )
    tick_cmd.add_argument(
        "--onedev-env", type=Path, default=None, help="the agent's OneDev env file"
    )
    tick_cmd.add_argument("--state", type=Path, default=DEFAULT_STATE)
    tick_cmd.add_argument("--stop-file", type=Path, default=DEFAULT_STOP)
    tick_cmd.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


if __name__ == "__main__":
    sys.exit(main())
