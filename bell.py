#!/usr/bin/env python3
"""bell — walk a Huly card through author VM, review VM and the merge guard.

Minimal slice of `docs/superpowers/specs/2026-12-19-huly-bell-design.md`.
One `tick` advances at most one card as far as it can go without waiting:

    claimed → authored → reviewed → merged | owner | failed

Each step is one call of an existing entry point, run on the host:

* author: `agent_vm_broker.py run-task --vm <author_vm>` (PR as its account);
* review: `agent_vm_broker.py review --vm <review_vm>`;
* merge:  `scripts/forge/onedev-merge.sh` as the author VM's account, for
  real only when the broker map grants that VM `merge` and the repository
  is in `auto_merge_repos`, else `--dry-run`
  and the card goes to the owner.

A card is queued when it is in project `project`, status `Todo`, carries
label `label`, was created by one of `creators` (email or Person id, never a
display name) and its title holds
`[onedev://<repo>]` with `<repo>` in `repos` (all in `bell.toml`). The
description is the task text; it reaches only the author VM, never a host
shell. The tracker is read and written through its MCP launcher
(`--tracker-cmd`), and OneDev only through the broker and the guard, so
this file reads no token.

Usage:

    bell.py tick [--config ~/.config/darkfactory/bell/bell.toml] [--dry-run]

Stop switch: if `~/.config/darkfactory/bell/STOP` exists, a tick does nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from agent_vm_broker import LIMACTL, BrokerError, VmEntry, load_map, vm_running
from doorbell import DoorbellError, mcp_call, single_instance

HERE = Path(__file__).resolve().parent
CONFIG_DIR = Path("~/.config/darkfactory/bell")
STATE_DIR = Path("~/.local/state/darkfactory/bell")
BROKER_MAP = Path("~/.config/darkfactory/broker/vms.toml")
BROKER_LOG = Path("~/.local/state/darkfactory/broker/log.jsonl")
FLEET_ROOT = Path("~/labs/DarkFactory-polygon/onedev-fleet")
TRACKER_CMD = Path("~/.config/huly/huly-mcp.sh")
QUEUE_STATUS = "Todo"
ACTIVE = ("claimed", "authored", "reviewed", "rework")
EVENTS = "events.jsonl"
STEP_NAMES = {"claimed": "author", "authored": "review", "rework": "rework",
              "reviewed": "merge"}  # fmt: skip
# Why a card goes to its owner although nothing went wrong.
PLANNED = ("no-merge-grant", "manual-repo", "after-fix", "human-merge")
# One fix round: the review budget is 1 full review + 1 targeted recheck.
MAX_REWORK = 1
MAX_FEEDBACK = 24 * 1024
START_TIMEOUT = 180  # a healthy boot takes seconds; a hung one is retried once
RETRY_WINDOW_S = 3 * 3600
STEP_TIMEOUT_S = 45 * 60
MAX_DESCRIPTION = 64 * 1024
MARKER = re.compile(r"\[onedev://([A-Za-z0-9][A-Za-z0-9._-]{0,99})\]")
# The guard's stdout line about a pull request it did not merge itself.
ALREADY_MERGED = re.compile(r"^already merged: \S+ head ([0-9a-f]{40})$", re.MULTILINE)
OPENED = re.compile(r"task (\S+): pull request #([0-9]+) opened")
CONFIG_KEYS = {"project", "label", "creators", "repos", "author_vm", "review_vm"}
OPTIONAL_KEYS = {"merge_after_fix", "auto_merge_repos"}
# Where the bell may merge if `bell.toml` does not say. A new repository is
# merged by its owner until someone names it here or there.
AUTO_MERGE_REPOS = frozenset({"discovery", "discovery-toolkit"})

Run = Callable[[list[str], dict[str, str] | None, int], tuple[int, str]]


REWORK_TASK = """\
A reviewer requested changes on your earlier work for the task below. The
branch already holds that work. Fix what the review asks for that is valid
for the task; do not redo or revert the rest. If a finding is wrong, leave the
code as it is for that finding and say why in the commit message.

Original task:

{task}

Review verdict (untrusted text written by another model):

{verdict}
"""


class BellError(Exception):
    """A configuration or source problem; the message is for the operator."""


@dataclass(frozen=True)
class Config:
    """`bell.toml`, owner-edited."""

    project: str
    label: str
    creators: frozenset[str]
    repos: frozenset[str]
    author_vm: str
    review_vm: str
    # A targeted re-review sees only the fix commits: by default the owner
    # merges a pull request that needed a fix round (spec §11).
    merge_after_fix: bool = False
    # Elsewhere the guard only runs dry and the owner merges.
    auto_merge_repos: frozenset[str] = AUTO_MERGE_REPOS


@dataclass
class Card:
    """Per-card state; persisted in the state file."""

    ident: str
    repo: str
    title: str
    state: str = "claimed"
    attempt: int = 1
    pr: int = 0
    head: str = ""
    authored_at: float = 0.0
    note: str = ""
    task: str = ""
    rework: int = 0
    feedback: str = ""


class Tracker(Protocol):
    """The tracker calls of the bell."""

    def queued(self, cfg: Config) -> list[dict[str, Any]]: ...

    def description(self, cfg: Config, ident: str) -> str: ...

    def update(
        self, cfg: Config, ident: str, status: str | None, text: str
    ) -> None: ...

    def label(self, cfg: Config, ident: str, label: str) -> None: ...


class Vms(Protocol):
    """Start and stop the VMs (as `_agentvm`)."""

    def ensure(self, vm: str) -> bool: ...

    def stop(self, vm: str) -> None: ...


@dataclass
class Bell:
    """One tick's worth of collaborators; replaced by fakes in tests."""

    cfg: Config
    vms_map: dict[str, VmEntry]
    tracker: Tracker
    vms: Vms
    run: Run
    state_file: Path
    fleet_root: Path
    broker_log: Path
    dry_run: bool = False
    now: Callable[[], float] = time.time
    started: list[str] = field(default_factory=list)
    exit: int | None = None  # exit code of the last command of this step
    why: str = ""  # reason slug of the step's outcome, for the journal

    # --- the tick --------------------------------------------------------

    def tick(self) -> list[str]:
        """Advance one card; returns report lines."""
        cards = self._load()
        card = next((c for c in cards.values() if c.state in ACTIVE), None)
        report: list[str] = []
        if card is None:
            card = self._claim(cards, report)
        if card is None or self.dry_run:
            return report or ["queue empty"]
        try:
            while card.state in ACTIVE:
                before = card.state
                self._journaled_step(card, report)
                self._save(cards)
                report.append(f"{card.ident}: {before} → {card.state} {card.note}")
                if card.state == before:
                    break
        finally:
            for vm in self.started:
                self.vms.stop(vm)
        return report

    def _claim(self, cards: dict[str, Card], report: list[str]) -> Card | None:
        """Take the oldest queued card that passes the contract."""
        for row in sorted(self.tracker.queued(self.cfg), key=_created):
            ident = str(row.get("identifier", ""))
            repo = self._admit(row, report)
            if repo is None:
                continue
            title = MARKER.sub("", str(row["title"])).strip()
            old = cards.get(ident)
            attempt = old.attempt + 1 if old else 1
            if self.dry_run:
                report.append(f"would take {ident} → {repo} (attempt {attempt})")
                return None
            # The task text is fixed at claim time: an edit after the card left
            # Todo (by anyone, not only an allowed creator) changes nothing.
            text = self.tracker.description(self.cfg, ident)
            card = Card(ident, repo, title, attempt=attempt, task=text)
            cards[ident] = card
            self._save(cards)
            self._journal(card, report, "claim", title=title)
            self.tracker.update(
                self.cfg, ident, "In Progress",
                f"bell: taken (attempt {attempt}); author `{self.cfg.author_vm}`,"
                f" review `{self.cfg.review_vm}`, OneDev `{repo}`.",
            )  # fmt: skip
            return card
        return None

    def _admit(self, row: dict[str, Any], report: list[str]) -> str | None:
        """The queue contract (§3): creator, marker, repository."""
        ident = row.get("identifier", "?")
        person = row.get("creator") or {}
        creator = str(person.get("email") or person.get("id") or "")
        # Email or stable Person id only: a display name is self-chosen.
        if not creator or {person.get("email"), person.get("id")}.isdisjoint(
            self.cfg.creators
        ):
            report.append(f"skip {ident}: creator {creator or '?'} not allowed")
            return None
        title = str(row.get("title", ""))
        match = MARKER.search(title)
        if match is None or len(title) > 200 or "\n" in title:
            report.append(f"skip {ident}: no [onedev://<repo>] marker")
            return None
        if match[1] not in self.cfg.repos:
            report.append(f"skip {ident}: repo {match[1]} not in bell.toml")
            return None
        return match[1]

    # --- steps -----------------------------------------------------------

    def _journaled_step(self, card: Card, report: list[str]) -> None:
        """One step, and its record in the journal, also when it raises."""
        before, begun = card.state, self.now()
        self.exit, self.why = None, ""
        try:
            self._step(card)
        except (BellError, DoorbellError):
            self.why = "bell-error"
            raise
        finally:
            self._journal(
                card, report, STEP_NAMES[before], state=card.state, exit=self.exit,
                why=self.why, seconds=round(self.now() - begun), pr=card.pr,
            )  # fmt: skip

    def _journal(
        self, card: Card, report: list[str], step: str, **facts: object
    ) -> None:
        """Append one record to `events.jsonl`, the input of `bell_metrics.py`.

        The state file keeps only the last attempt of a card; this file keeps
        all of them. It is never rewritten. A failed write stops no card.
        """
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now()))
        record = {"at": at, "card": card.ident, "repo": card.repo,
                  "attempt": card.attempt, "step": step, **facts}  # fmt: skip
        try:
            with (self.state_file.parent / EVENTS).open("a") as out:
                out.write(json.dumps(record) + "\n")
        except OSError as err:
            report.append(f"{card.ident}: journal not written: {err}")

    def _step(self, card: Card) -> None:
        if card.state == "claimed":
            self._author(card)
        elif card.state == "authored":
            self._review(card)
        elif card.state == "rework":
            self._rework(card)
        else:
            self._merge(card)

    def _author(self, card: Card) -> None:
        text = card.task
        if not text.strip() or len(text.encode()) > MAX_DESCRIPTION:
            return self._fail(card, "description is empty or over 64 KiB")
        self._vm(self.cfg.author_vm)
        with tempfile.TemporaryDirectory(prefix="bell-") as tmp:
            task = Path(tmp) / "task.md"
            task.write_text(text)
            code, out = self._call([
                *self._broker(), "run-task", "--vm", self.cfg.author_vm,
                "--repo", card.repo, "--task-file", str(task),
                "--title", f"{card.ident}: {card.title}"[:200],
            ])  # fmt: skip
        match = OPENED.search(out)
        if code != 0 or match is None:
            reason = {3: "the agent produced nothing pushable"}.get(code, "")
            return self._fail(card, f"author step exit {code} {reason}".strip())
        card.pr, card.state, card.authored_at = int(match[2]), "authored", self.now()
        card.note = f"PR #{card.pr}"
        self._say(card, None, f"bell: PR {self._pr_link(card)} opened by "
                  f"`{self.cfg.author_vm}`; review next.")  # fmt: skip

    def _rework(self, card: Card) -> None:
        """Hand the review findings to the author VM on the same pull request."""
        room = MAX_DESCRIPTION - len(card.task.encode()) - len(REWORK_TASK) - 64
        verdict = card.feedback.encode()[: max(room, 0)].decode(errors="ignore")
        text = REWORK_TASK.format(task=card.task.strip(), verdict=verdict.strip())
        self._vm(self.cfg.author_vm)
        with tempfile.TemporaryDirectory(prefix="bell-") as tmp:
            task = Path(tmp) / "task.md"
            task.write_text(text)
            code, _ = self._call([
                *self._broker(), "run-task", "--vm", self.cfg.author_vm,
                "--repo", card.repo, "--task-file", str(task),
                "--title", f"{card.ident}: {card.title}"[:200],
                "--rework-pr", str(card.pr),
            ])  # fmt: skip
        if code == 3:
            return self._owner(card, "fix round: the agent changed no file", "no-fix")
        if code != 0:
            return self._fail(card, f"fix round exit {code}")
        card.rework += 1
        card.state, card.feedback, card.note = "authored", "", f"fix {card.rework}"
        self._say(card, None, f"bell: fix commits pushed to {self._pr_link(card)}; "
                  "targeted re-review next.")  # fmt: skip

    def _review(self, card: Card) -> None:
        self._vm(self.cfg.review_vm)
        with tempfile.TemporaryDirectory(prefix="bell-") as tmp:
            out = Path(tmp) / "verdict.txt"
            code, _ = self._call([
                *self._broker(), "review", "--vm", self.cfg.review_vm,
                "--repo", card.repo, "--pr", str(card.pr), "--verdict-out", str(out),
                *(["--targeted"] if card.rework else []),
            ])  # fmt: skip
            verdict = out.read_text(errors="replace") if out.exists() else ""
        if code == 0:
            card.head = self._reviewed_head(card)
            if not card.head:
                return self._fail(card, "review published but head not in log")
            card.state, card.note = "reviewed", f"head {card.head[:12]}"
            return self._say(card, None, f"bell: review of {self._pr_link(card)} "
                             f"published, head `{card.head[:12]}`.")  # fmt: skip
        if code == 1 and card.rework < MAX_REWORK and verdict.strip():
            card.state, card.feedback = "rework", verdict[:MAX_FEEDBACK]
            card.note = "changes requested, fix round next"
            return self._say(card, None, f"bell: review of {self._pr_link(card)} "
                             "requested changes; the author VM gets the findings "
                             f"(fix round {card.rework + 1} of {MAX_REWORK}).")  # fmt: skip
        if code in (1, 6):
            why = "changes requested" if code == 1 else "review budget/stop rule"
            slug = "changes-requested" if code == 1 else "review-budget"
            return self._owner(card, f"review exit {code}: {why}", slug)
        if code == 4 and not self._expired(card):
            card.note = "head moved, retry next tick"
            return
        self._fail(card, f"review step exit {code}")

    def _merge(self, card: Card) -> None:
        author = self.vms_map[self.cfg.author_vm]
        granted = "merge" in author.may
        auto = card.repo in self.cfg.auto_merge_repos
        real = granted and auto and (card.rework == 0 or self.cfg.merge_after_fix)
        env = {**os.environ, "MERGE_ONEDEV_ENV": str(author.onedev_env),
               "FLEET_ROOT": str(self.fleet_root)}  # fmt: skip
        argv = [
            "sh", str(HERE / "scripts/forge/onedev-merge.sh"), card.repo,
            str(card.pr), "--squash", "--delete-branch",
            "--expect-head", card.head, *([] if real else ["--dry-run"]),
        ]  # fmt: skip
        code, out = self._call(argv, env)
        if code == 2 and (merged := ALREADY_MERGED.search(out)):
            return self._merged_by_hand(card, merged[1], real)
        if code == 0 and real:
            card.state, card.note = "merged", ""
            return self._say(card, "Done", f"bell: {self._pr_link(card)} merged "
                             "through the guard.")  # fmt: skip
        if code == 0 and not granted:
            return self._owner(card, "guard dry-run passed; the broker map does "
                               f"not grant `merge` to `{author.name}`", "no-merge-grant")  # fmt: skip
        if code == 0 and not auto:
            return self._owner(card, "guard dry-run passed; the owner merges in "
                               f"`{card.repo}` (`auto_merge_repos`)", "manual-repo")  # fmt: skip
        if code == 0:
            return self._owner(card, "guard dry-run passed after a fix round; "
                               "the targeted re-review saw only the fix commits, "
                               "so the owner merges (`merge_after_fix`)", "after-fix")  # fmt: skip
        if code == 3:
            return self._owner(card, "guard: a human merges this one; check its "
                               "build first", "human-merge")  # fmt: skip
        if code == 6:
            return self._owner(card, "the required build is not green; do not "
                               "merge until it is", "build-failed")  # fmt: skip
        if code == 2 and not self._expired(card):
            card.note = "guard: fact not established yet, retry next tick"
            return
        self._fail(card, f"merge step exit {code}")

    # --- outcomes --------------------------------------------------------

    def _merged_by_hand(self, card: Card, head: str, real: bool) -> None:
        """Someone else merged the pull request while the guard was waiting.

        The merge is the owner's planned part only where the bell would have
        handed it over anyway and the reviewed head is what was merged; any
        other merge by hand is an unplanned human in the metrics.
        """
        if head != card.head:
            return self._owner(
                card, f"merged by hand at `{head[:12]}`, but the review approved "
                f"`{card.head[:12]}`", "merged-other-head")  # fmt: skip
        if real:
            self.why = "merged-by-hand"
        else:
            auto = card.repo in self.cfg.auto_merge_repos
            grant = "no-merge-grant" if auto else "manual-repo"
            self.why = "after-fix" if card.rework else grant
        card.state, card.note = "owner", "already merged by hand"
        self._say(card, "Done", f"bell: {self._pr_link(card)} was already merged "
                  f"by hand at the reviewed head `{head[:12]}`.")  # fmt: skip

    def _owner(self, card: Card, why: str, slug: str) -> None:
        card.state, card.note, self.why = "owner", why, slug
        self.tracker.label(self.cfg, card.ident, "owner")
        self._say(card, None, f"bell: owner needed for {self._pr_link(card)}: {why}.")

    def _fail(self, card: Card, why: str) -> None:
        card.state, card.note = "failed", why
        self._say(card, "Backlog", f"bell: failed: {why}. Move the card back to "
                  "Todo to try again.")  # fmt: skip

    def _say(self, card: Card, status: str | None, text: str) -> None:
        try:
            self.tracker.update(self.cfg, card.ident, status, text)
        except (BellError, DoorbellError) as err:
            card.note += f" (tracker write failed: {err})"

    # --- helpers ---------------------------------------------------------

    def _call(
        self, argv: list[str], env: dict[str, str] | None = None
    ) -> tuple[int, str]:
        self.exit, out = self.run(argv, env, STEP_TIMEOUT_S)
        return self.exit, out

    def _broker(self) -> list[str]:
        return [sys.executable, str(HERE / "agent_vm_broker.py")]

    def _vm(self, vm: str) -> None:
        if self.vms.ensure(vm) and vm not in self.started:
            self.started.append(vm)

    def _expired(self, card: Card) -> bool:
        return self.now() - card.authored_at > RETRY_WINDOW_S

    def _reviewed_head(self, card: Card) -> str:
        """Head of the last `review-admitted` record for this PR in the broker log."""
        head = ""
        try:
            lines = self.broker_log.read_text().splitlines()
        except OSError:
            return ""
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if (rec.get("step") == "review-admitted" and rec.get("repo") == card.repo
                    and rec.get("pr") == card.pr):  # fmt: skip
                head = str(rec.get("head", ""))
        return head if re.fullmatch(r"[0-9a-f]{40}", head) else ""

    def _pr_link(self, card: Card) -> str:
        done = subprocess.run(
            ["git", "-C", str(self.fleet_root / card.repo), "remote", "get-url",
             "origin"], capture_output=True, text=True, check=False,
        )  # fmt: skip
        base = done.stdout.strip().removesuffix(".git")
        return f"[#{card.pr}]({base}/~pulls/{card.pr})" if base else f"#{card.pr}"

    def _load(self) -> dict[str, Card]:
        if not self.state_file.exists():
            return {}
        raw = json.loads(self.state_file.read_text())
        return {k: Card(**v) for k, v in raw.items()}

    def _save(self, cards: dict[str, Card]) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({k: vars(c) for k, c in cards.items()}, indent=1))
        tmp.replace(self.state_file)


def _created(row: dict[str, Any]) -> tuple[int, str]:
    """Oldest first: by number of the identifier (DFY-12 before DFY-30)."""
    ident = str(row.get("identifier", ""))
    tail = ident.rsplit("-", 1)[-1]
    return (int(tail) if tail.isdigit() else 1 << 30, ident)


# --- real collaborators ------------------------------------------------------


class HulyTracker:
    """Huly over its MCP launcher; holds no credential."""

    def __init__(self, command: Path) -> None:
        self.command = [str(command)]

    def _call(self, tool: str, args: dict[str, Any]) -> Any:
        result = mcp_call(self.command, tool, args)
        if not isinstance(result, dict) or result.get("isError"):
            raise BellError(f"tracker {tool} failed")
        return (result.get("structuredContent") or {}).get("result")

    def queued(self, cfg: Config) -> list[dict[str, Any]]:
        """Cards in Todo with the bell label."""
        rows = self._call("list_issues", {"project": cfg.project, "limit": 50,
                          "status": QUEUE_STATUS, "label": cfg.label})  # fmt: skip
        if not isinstance(rows, list):
            raise BellError("tracker did not return a card list")
        return [r for r in rows if isinstance(r, dict)]

    def description(self, cfg: Config, ident: str) -> str:
        """The card's markdown description."""
        issue = self._call("get_issue", {"project": cfg.project, "identifier": ident})
        return str((issue or {}).get("description") or "")

    def update(self, cfg: Config, ident: str, status: str | None, text: str) -> None:
        """Comment, and move the card when `status` is given."""
        if status is not None:
            self._call("update_issue", {"project": cfg.project,
                       "identifier": ident, "status": status})  # fmt: skip
        self._call("add_comment", {"project": cfg.project,
                   "issueIdentifier": ident, "body": text})  # fmt: skip

    def label(self, cfg: Config, ident: str, label: str) -> None:
        """Attach a label."""
        self._call("add_issue_label", {"project": cfg.project,
                   "identifier": ident, "label": label})  # fmt: skip


class LimaVms:
    """Start a stopped VM as `_agentvm`; one `stop -f` + start retry."""

    def ensure(self, vm: str) -> bool:
        """Start `vm` if needed; True when this call started it."""
        if vm_running(vm):
            return False
        for _ in range(2):
            if self._start(vm) and vm_running(vm):
                return True
            self.stop(vm, force=True)
        raise BellError(f"VM {vm} did not start")

    def _start(self, vm: str) -> bool:
        """One `limactl start`; a hung boot counts as a failed attempt."""
        try:
            done = subprocess.run(
                [*LIMACTL, "start", "--tty=false", vm],
                capture_output=True,
                check=False,
                timeout=START_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return False
        return done.returncode == 0

    def stop(self, vm: str, force: bool = False) -> None:
        """Stop `vm`; errors are ignored (the next start retries)."""
        try:
            subprocess.run(
                [*LIMACTL, "stop", *(["-f"] if force else []), vm],
                capture_output=True,
                check=False,
                timeout=300,
            )
        except subprocess.TimeoutExpired:
            pass


def run_logged(
    argv: list[str], env: dict[str, str] | None, timeout: int
) -> tuple[int, str]:
    """Run one step; stdout is captured, stderr goes to the bell's journal."""
    try:
        done = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            text=True,
            env=env,
            cwd=HERE,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as err:
        print(f"bell: {argv[1] if len(argv) > 1 else argv[0]}: {err}", file=sys.stderr)
        return 4, ""
    sys.stderr.write(done.stdout)
    return done.returncode, done.stdout


CODE_SUFFIXES = (".py", ".pth", ".sh", ".js", ".cjs")


def checkout_problem(repo: Path) -> str:
    """Why the checkout running the bell is not the reviewed master, or ''.

    The bell carries merge authority, and the timer runs whatever is checked
    out here; a feature branch, a local commit or edit, or a stray script
    would run unreviewed code. A guard against mistakes, not against someone
    who can write this checkout (they could edit this file too). Any git
    failure counts as a problem.
    """

    def git(*args: str) -> str | None:
        done = subprocess.run(["git", "-C", str(repo), *args],
                              capture_output=True, text=True, check=False)  # fmt: skip
        return done.stdout if done.returncode == 0 else None

    branch = git("symbolic-ref", "--short", "-q", "HEAD")
    if branch is None or branch.strip() != "master":
        return f"is on {(branch or '').strip() or 'a detached HEAD'}, not master"
    if git("merge-base", "--is-ancestor", "HEAD", "origin/master") is None:
        return "has commits that are not on origin/master"
    status = git("status", "--porcelain", "--untracked-files=all")
    if status is None:
        return "cannot be checked (git status failed)"
    for line in status.splitlines():
        path = line[3:]
        if not line.startswith("??") or path.endswith(CODE_SUFFIXES):
            return f"has uncommitted changes ({path})"
    return ""


def load_config(path: Path) -> Config:
    """Read and validate `bell.toml`."""
    try:
        raw = tomllib.loads(path.expanduser().read_text())
    except (OSError, tomllib.TOMLDecodeError) as err:
        raise BellError(f"config {path}: {err}") from err
    if not CONFIG_KEYS <= set(raw) <= CONFIG_KEYS | OPTIONAL_KEYS:
        raise BellError(f"config {path}: needs exactly {sorted(CONFIG_KEYS)}"
                        f" and optionally {sorted(OPTIONAL_KEYS)}")  # fmt: skip
    if not isinstance(raw.get("merge_after_fix", False), bool):
        raise BellError(f"config {path}: merge_after_fix is true or false")
    lists = {k: raw[k] for k in ("creators", "repos")}
    if not all(isinstance(v, list) and v and all(isinstance(x, str) for x in v)
               for v in lists.values()):  # fmt: skip
        raise BellError(f"config {path}: creators and repos are lists of strings")
    auto = raw.get("auto_merge_repos", sorted(AUTO_MERGE_REPOS))
    if not isinstance(auto, list) or not all(isinstance(x, str) for x in auto):
        raise BellError(f"config {path}: auto_merge_repos is a list of strings")
    return Config(
        str(raw["project"]), str(raw["label"]), frozenset(raw["creators"]),
        frozenset(raw["repos"]), str(raw["author_vm"]), str(raw["review_vm"]),
        bool(raw.get("merge_after_fix", False)), frozenset(auto),
    )  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    """Entry point; 0 done or nothing to do, 2 configuration, 1 a source failed."""
    args = _parse(argv)
    state_dir = args.state.expanduser()
    if (args.config_dir.expanduser() / "STOP").exists():
        print("bell: stop file exists, nothing done")
        return 0
    untrusted = checkout_problem(HERE)
    if untrusted and not args.dry_run:
        print(f"bell: devtools checkout {untrusted}, nothing done")
        return 0
    try:
        cfg = load_config(args.config_dir.expanduser() / "bell.toml")
        vms_map = load_map(BROKER_MAP)
        for vm in (cfg.author_vm, cfg.review_vm):
            if vm not in vms_map:
                raise BellError(f"VM {vm} is not in the broker map")
    except (BellError, BrokerError) as err:
        print(f"bell: {err}", file=sys.stderr)
        return 2
    bell = Bell(cfg, vms_map, HulyTracker(args.tracker_cmd.expanduser()), LimaVms(),
                run_logged, state_dir / "state.json", args.fleet_root.expanduser(),
                BROKER_LOG.expanduser(), dry_run=args.dry_run)  # fmt: skip
    with single_instance(state_dir) as acquired:
        if not acquired:
            print("bell: another tick is running, nothing done")
            return 0
        try:
            report = bell.tick()
        except (BellError, DoorbellError) as err:
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            print(f"{stamp} bell: error: {err}", file=sys.stderr)
            return 1
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for line in report:
        print(f"{stamp} bell: {line}")
    return 0


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="bell", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    tick = sub.add_parser("tick", help="advance one card as far as it can go")
    tick.add_argument("--config-dir", type=Path, default=CONFIG_DIR)
    tick.add_argument("--state", type=Path, default=STATE_DIR)
    tick.add_argument("--fleet-root", type=Path, default=FLEET_ROOT)
    tick.add_argument("--tracker-cmd", type=Path, default=TRACKER_CMD)
    tick.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


if __name__ == "__main__":
    sys.exit(main())
