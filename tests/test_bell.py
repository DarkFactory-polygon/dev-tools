"""bell: one card walks author → review → merge, every outcome on the card."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

import bell as bl
from agent_vm_broker import VmEntry
from bell_metrics import build_cards

HEAD = "b" * 40
OWNER = "owner@example.com"


def _cfg() -> bl.Config:
    return bl.Config("DFY", "bell", frozenset({OWNER}), frozenset({"kit"}),
                     "claude-agent", "codex-agent",
                     auto_merge_repos=frozenset({"kit"}))  # fmt: skip


def _map(merge: bool) -> dict[str, VmEntry]:
    may = {"push", "open_pr", *({"merge"} if merge else set())}
    return {
        "claude-agent": VmEntry("claude-agent", Path("/x/claude.env"), frozenset(may)),
        "codex-agent": VmEntry(
            "codex-agent", Path("/x/codex.env"), frozenset({"publish_review"})
        ),
    }


def _row(ident: str = "DFY-7", title: str = "[onedev://kit] docs: tweak",
         creator: str = OWNER) -> dict[str, Any]:  # fmt: skip
    return {"identifier": ident, "title": title, "creator": {"email": creator}}


class FakeTracker:
    def __init__(self, rows: list[dict[str, Any]], text: str = "Do it.") -> None:
        self.rows, self.text = rows, text
        self.events: list[tuple[str, str | None, str]] = []

    def queued(self, cfg: bl.Config) -> list[dict[str, Any]]:
        return self.rows

    def description(self, cfg: bl.Config, ident: str) -> str:
        return self.text

    def update(self, cfg: bl.Config, ident: str, status: str | None, text: str) -> None:
        self.events.append((ident, status, text))

    def label(self, cfg: bl.Config, ident: str, label: str) -> None:
        self.events.append((ident, f"label:{label}", ""))


class FakeVms:
    def __init__(self) -> None:
        self.started: list[str] = []
        self.stopped: list[str] = []

    def ensure(self, vm: str) -> bool:
        self.started.append(vm)
        return True

    def stop(self, vm: str) -> None:
        self.stopped.append(vm)


class FakeRun:
    """Answers broker run-task, broker review and the guard with set codes."""

    def __init__(self, log: Path, author: int = 0, review: int = 0,
                 merge: int = 0) -> None:  # fmt: skip
        self.log, self.codes = log, {"run-task": author, "review": review,
                                     "merge": merge}  # fmt: skip
        self.calls: list[tuple[list[str], dict[str, str] | None]] = []
        self.reviews: list[int] = []
        self.tasks: list[str] = []
        self.codes["rework"] = 0
        self.guard_says = ""

    def __call__(
        self, argv: list[str], env: dict[str, str] | None, timeout: int
    ) -> tuple[int, str]:
        self.calls.append((argv, env))
        if "run-task" in argv:
            self.tasks.append(Path(argv[argv.index("--task-file") + 1]).read_text())
            if "--rework-pr" in argv:
                return self.codes["rework"], ""
            code = self.codes["run-task"]
            return (
                code,
                "task t1: pull request #12 opened on kit\n" if code == 0 else "",
            )
        if "review" in argv:
            rec = {"step": "review-admitted", "repo": "kit", "pr": 12, "head": HEAD}
            self.log.write_text(json.dumps(rec) + "\n")
            code = self.reviews.pop(0) if self.reviews else self.codes["review"]
            if code == 1:
                out = Path(argv[argv.index("--verdict-out") + 1])
                out.write_text("blocker: the line is wrong")
            return code, ""
        return self.codes["merge"], self.guard_says


def _bell(tmp_path: Path, tracker: FakeTracker, run: FakeRun, merge: bool = False,
          dry_run: bool = False) -> bl.Bell:  # fmt: skip
    return bl.Bell(_cfg(), _map(merge), tracker, FakeVms(), run,
                   tmp_path / "state.json", tmp_path / "fleet", run.log,
                   dry_run=dry_run, now=lambda: 1000.0)  # fmt: skip


def _state(tmp_path: Path) -> dict[str, Any]:
    return json.loads((tmp_path / "state.json").read_text())


def test_full_chain_merges_when_map_grants_merge(tmp_path: Path) -> None:
    tracker, run = FakeTracker([_row()]), FakeRun(tmp_path / "log.jsonl")
    bell = _bell(tmp_path, tracker, run, merge=True)
    bell.tick()
    card = _state(tmp_path)["DFY-7"]
    assert card["state"] == "merged" and card["pr"] == 12 and card["head"] == HEAD
    statuses = [s for _, s, _ in tracker.events if s]
    assert statuses == ["In Progress", "Done"]
    merge_argv, env = run.calls[-1]
    assert "--dry-run" not in merge_argv and merge_argv[-2:] == ["--expect-head", HEAD]
    assert env is not None and env["MERGE_ONEDEV_ENV"] == "/x/claude.env"
    assert sorted(bell.vms.stopped) == ["claude-agent", "codex-agent"]  # type: ignore[attr-defined]


def test_without_merge_grant_guard_runs_dry_and_owner_takes_over(
    tmp_path: Path,
) -> None:
    tracker, run = FakeTracker([_row()]), FakeRun(tmp_path / "log.jsonl")
    _bell(tmp_path, tracker, run).tick()
    assert _state(tmp_path)["DFY-7"]["state"] == "owner"
    assert "--dry-run" in run.calls[-1][0]
    assert ("DFY-7", "label:owner", "") in tracker.events


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (_row(creator="grok@example.com"), "creator"),
        ({**_row(), "creator": {"name": OWNER, "id": "p9"}}, "creator"),
        (_row(title="docs: no marker"), "marker"),
        (_row(title="[onedev://other] x"), "not in bell.toml"),
        (_row(title="[onedev://kit] $(rm -rf ~)\nmore"), "marker"),
    ],
)
def test_queue_contract_skips(tmp_path: Path, row: dict[str, Any], reason: str) -> None:
    tracker, run = FakeTracker([row]), FakeRun(tmp_path / "log.jsonl")
    report = _bell(tmp_path, tracker, run).tick()
    assert any(reason in line for line in report)
    assert run.calls == [] and tracker.events == []


def test_dry_run_only_reports(tmp_path: Path) -> None:
    tracker, run = FakeTracker([_row()]), FakeRun(tmp_path / "log.jsonl")
    report = _bell(tmp_path, tracker, run, dry_run=True).tick()
    assert report == ["would take DFY-7 → kit (attempt 1)"]
    assert run.calls == [] and tracker.events == []


def test_author_nothing_pushable_fails_to_backlog(tmp_path: Path) -> None:
    tracker, run = FakeTracker([_row()]), FakeRun(tmp_path / "log.jsonl", author=3)
    _bell(tmp_path, tracker, run).tick()
    assert _state(tmp_path)["DFY-7"]["state"] == "failed"
    assert tracker.events[-1][1] == "Backlog"


def test_changes_requested_goes_to_owner(tmp_path: Path) -> None:
    tracker, run = FakeTracker([_row()]), FakeRun(tmp_path / "log.jsonl", review=1)
    _bell(tmp_path, tracker, run).tick()
    assert _state(tmp_path)["DFY-7"]["state"] == "owner"
    assert not any("onedev-merge.sh" in " ".join(a) for a, _ in run.calls)


def test_guard_pending_build_waits_then_resumes(tmp_path: Path) -> None:
    tracker = FakeTracker([_row()])
    run = FakeRun(tmp_path / "log.jsonl", merge=2)
    _bell(tmp_path, tracker, run, merge=True).tick()
    assert _state(tmp_path)["DFY-7"]["state"] == "reviewed"
    run.codes["merge"] = 0
    tracker.rows = []  # card is In Progress now, no longer queued
    _bell(tmp_path, tracker, run, merge=True).tick()
    assert _state(tmp_path)["DFY-7"]["state"] == "merged"


@pytest.mark.parametrize(
    ("reviews", "grant", "merged", "why", "status", "autonomous"),
    [
        ([1, 0], True, HEAD, "after-fix", "Done", True),  # DFY-44
        ([0], False, HEAD, "no-merge-grant", "Done", True),
        ([0], True, HEAD, "merged-by-hand", "Done", False),
        ([1, 0], True, "c" * 40, "merged-other-head", None, False),
    ],
)
def test_pull_request_merged_by_hand_ends_the_card(
    tmp_path: Path, reviews: list[int], grant: bool, merged: str, why: str,
    status: str | None, autonomous: bool,
) -> None:  # fmt: skip
    """DFY-44: merged while the guard waited, it was retried to the deadline."""
    tracker = FakeTracker([_row()])
    run = FakeRun(tmp_path / "log.jsonl", merge=2)
    run.reviews = reviews
    _bell(tmp_path, tracker, run, merge=grant).tick()
    assert _state(tmp_path)["DFY-7"]["state"] == "reviewed"
    run.guard_says = f"already merged: org/kit#12 head {merged}\n"
    tracker.rows, tracker.events = [], []
    _bell(tmp_path, tracker, run, merge=grant).tick()
    assert _state(tmp_path)["DFY-7"]["state"] == "owner"
    assert _events(tmp_path)[-1]["why"] == why
    assert tracker.events[-1][1] == status
    labelled = ("DFY-7", "label:owner", "") in tracker.events
    assert labelled == (merged != HEAD)
    card = build_cards(_events(tmp_path), [])[0]
    assert (card.autonomous, card.infra) == (autonomous, 0)
    calls = len(run.calls)
    _bell(tmp_path, tracker, run, merge=grant).tick()
    assert len(run.calls) == calls, "the ended card is not tried again"


def test_requeued_card_gets_a_new_attempt(tmp_path: Path) -> None:
    tracker, run = FakeTracker([_row()]), FakeRun(tmp_path / "log.jsonl", author=3)
    _bell(tmp_path, tracker, run).tick()
    run.codes["run-task"] = 0
    _bell(tmp_path, tracker, run, merge=True).tick()
    card = _state(tmp_path)["DFY-7"]
    assert card["attempt"] == 2 and card["state"] == "merged"


def test_task_text_is_fixed_at_claim(tmp_path: Path) -> None:
    tracker = FakeTracker([_row()], text="original")
    run = FakeRun(tmp_path / "log.jsonl", author=3)
    bell = _bell(tmp_path, tracker, run)
    card = bell._claim({}, [])
    tracker.text = "edited after claim"
    assert card is not None and card.task == "original"


def test_empty_description_fails_without_vm(tmp_path: Path) -> None:
    tracker = FakeTracker([_row()], text="  ")
    run = FakeRun(tmp_path / "log.jsonl")
    bell = _bell(tmp_path, tracker, run)
    bell.tick()
    assert _state(tmp_path)["DFY-7"]["state"] == "failed"
    assert run.calls == [] and bell.vms.started == []  # type: ignore[attr-defined]


def test_config_needs_exact_keys(tmp_path: Path) -> None:
    path = tmp_path / "bell.toml"
    path.write_text('project = "DFY"\n')
    with pytest.raises(bl.BellError):
        bl.load_config(path)


def _git(repo: Path, *args: str) -> None:
    import subprocess

    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def test_checkout_outside_git_is_a_problem(tmp_path: Path) -> None:
    assert "not master" in bl.checkout_problem(tmp_path)


def test_checkout_must_be_clean_master(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "master")
    (tmp_path / "f").write_text("a")
    _git(tmp_path, "add", "f")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
    _git(tmp_path, "update-ref", "refs/remotes/origin/master", "HEAD")
    assert bl.checkout_problem(tmp_path) == ""
    (tmp_path / "notes.txt").write_text("untracked prose is fine")
    assert bl.checkout_problem(tmp_path) == ""
    (tmp_path / "doorbell.py").write_text("stray code")
    assert "doorbell.py" in bl.checkout_problem(tmp_path)
    (tmp_path / "doorbell.py").unlink()
    (tmp_path / "f").write_text("b")
    assert "(f)" in bl.checkout_problem(tmp_path)
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "y")
    assert "not on origin/master" in bl.checkout_problem(tmp_path)
    _git(tmp_path, "checkout", "-q", "-b", "feat/x")
    assert "not master" in bl.checkout_problem(tmp_path)


def test_changes_requested_get_one_fix_round_then_merge(tmp_path: Path) -> None:
    tracker, run = FakeTracker([_row()]), FakeRun(tmp_path / "log.jsonl")
    run.reviews = [1, 0]
    bell = _bell(tmp_path, tracker, run, merge=True)
    bell.cfg = bl.Config(**{**vars(bell.cfg), "merge_after_fix": True})
    bell.tick()
    card = _state(tmp_path)["DFY-7"]
    assert card["state"] == "merged" and card["rework"] == 1
    rework = [a for a, _ in run.calls if "--rework-pr" in a]
    assert len(rework) == 1 and rework[0][-1] == "12"
    assert "blocker: the line is wrong" in run.tasks[1] and "Do it." in run.tasks[1]
    reviews = [a for a, _ in run.calls if "review" in a]
    assert "--targeted" not in reviews[0] and "--targeted" in reviews[1]


def test_second_request_for_changes_goes_to_owner(tmp_path: Path) -> None:
    tracker, run = FakeTracker([_row()]), FakeRun(tmp_path / "log.jsonl")
    run.reviews = [1, 1]
    _bell(tmp_path, tracker, run, merge=True).tick()
    card = _state(tmp_path)["DFY-7"]
    assert card["state"] == "owner" and card["rework"] == 1


def test_fix_round_without_commits_goes_to_owner(tmp_path: Path) -> None:
    tracker, run = FakeTracker([_row()]), FakeRun(tmp_path / "log.jsonl")
    run.reviews, run.codes["rework"] = [1], 3
    _bell(tmp_path, tracker, run, merge=True).tick()
    assert _state(tmp_path)["DFY-7"]["state"] == "owner"


def test_after_a_fix_round_the_owner_merges_by_default(tmp_path: Path) -> None:
    tracker, run = FakeTracker([_row()]), FakeRun(tmp_path / "log.jsonl")
    run.reviews = [1, 0]
    _bell(tmp_path, tracker, run, merge=True).tick()
    assert _state(tmp_path)["DFY-7"]["state"] == "owner"
    assert "--dry-run" in run.calls[-1][0]


def test_hung_vm_start_is_retried_after_a_forced_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `limactl start` that hangs is a failed attempt, not a crash."""
    calls: list[list[str]] = []
    states = iter([False, True])

    def fake_run(argv: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(argv)
        if "start" in argv and len([c for c in calls if "start" in c]) == 1:
            raise subprocess.TimeoutExpired(argv, 1)
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(bl.subprocess, "run", fake_run)
    monkeypatch.setattr(bl, "vm_running", lambda vm: next(states, True))
    assert bl.LimaVms().ensure("claude-agent") is True
    verbs = [c[c.index("claude-agent") - 1] for c in calls]
    assert verbs == ["--tty=false", "-f", "--tty=false"]


def test_vm_start_hanging_twice_is_a_bell_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two hung starts end in BellError; the tick retries on the next run."""
    stops = 0

    def fake_run(argv: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
        nonlocal stops
        stops += "stop" in argv
        if "start" in argv:
            raise subprocess.TimeoutExpired(argv, 1)
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(bl.subprocess, "run", fake_run)
    monkeypatch.setattr(bl, "vm_running", lambda vm: False)
    with pytest.raises(bl.BellError, match="did not start"):
        bl.LimaVms().ensure("claude-agent")
    assert stops == 2, "a VM left half-started is force-stopped"


# --- the journal --------------------------------------------------------------


def _events(tmp_path: Path) -> list[dict[str, Any]]:
    text = (tmp_path / bl.EVENTS).read_text()
    return [json.loads(line) for line in text.splitlines()]


def test_journal_has_every_step_of_a_card(tmp_path: Path) -> None:
    tracker, run = FakeTracker([_row()]), FakeRun(tmp_path / "log.jsonl")
    _bell(tmp_path, tracker, run, merge=True).tick()
    events = _events(tmp_path)
    assert [(e["step"], e.get("state"), e.get("exit")) for e in events] == [
        ("claim", None, None),
        ("author", "authored", 0),
        ("review", "reviewed", 0),
        ("merge", "merged", 0),
    ]
    assert {(e["card"], e["repo"], e["attempt"]) for e in events} == {
        ("DFY-7", "kit", 1)
    }


@pytest.mark.parametrize(
    ("codes", "merge", "why"),
    [
        ({}, False, "no-merge-grant"),
        ({"merge": 3}, True, "human-merge"),
        ({"merge": 6}, True, "build-failed"),
        ({"merge": 6}, False, "build-failed"),
        ({"review": 6}, True, "review-budget"),
        ({"review": 1}, True, "changes-requested"),
    ],
)
def test_journal_says_why_the_owner_is_needed(
    tmp_path: Path, codes: dict[str, int], merge: bool, why: str
) -> None:
    run = FakeRun(tmp_path / "log.jsonl", **codes)
    _bell(tmp_path, FakeTracker([_row()]), run, merge=merge).tick()
    assert (_events(tmp_path)[-1]["state"], _events(tmp_path)[-1]["why"]) == (
        "owner", why,
    )  # fmt: skip


def test_a_red_build_is_not_offered_for_a_merge_by_hand(tmp_path: Path) -> None:
    """DFY-83: the card said "a human merges this one" ten seconds after the
    required build had failed."""
    tracker = FakeTracker([_row()])
    _bell(tmp_path, tracker, FakeRun(tmp_path / "log.jsonl", merge=6)).tick()
    last = tracker.events[-1][2]
    assert "build is not green" in last
    assert "a human merges this one" not in last


def test_journal_keeps_the_first_attempt_of_a_retried_card(tmp_path: Path) -> None:
    tracker = FakeTracker([_row()])
    _bell(tmp_path, tracker, FakeRun(tmp_path / "log.jsonl", author=4)).tick()
    _bell(tmp_path, tracker, FakeRun(tmp_path / "log.jsonl")).tick()
    claims = [e["attempt"] for e in _events(tmp_path) if e["step"] == "claim"]
    assert claims == [1, 2]
    failed = [e for e in _events(tmp_path) if e.get("state") == "failed"]
    assert [(e["attempt"], e["exit"]) for e in failed] == [(1, 4)]


def test_journal_records_a_vm_that_did_not_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(self: FakeVms, vm: str) -> bool:
        raise bl.BellError(f"VM {vm} did not start")

    monkeypatch.setattr(FakeVms, "ensure", down)
    with pytest.raises(bl.BellError):
        _bell(tmp_path, FakeTracker([_row()]), FakeRun(tmp_path / "log.jsonl")).tick()
    last = _events(tmp_path)[-1]
    assert (last["step"], last["exit"], last["why"]) == ("author", None, "bell-error")


def test_a_journal_that_cannot_be_written_stops_no_card(tmp_path: Path) -> None:
    (tmp_path / bl.EVENTS).mkdir()
    run = FakeRun(tmp_path / "log.jsonl")
    report = _bell(tmp_path, FakeTracker([_row()]), run, merge=True).tick()
    assert _state(tmp_path)["DFY-7"]["state"] == "merged"
    assert any("journal not written" in line for line in report)


@pytest.mark.parametrize(
    ("reviews", "why"), [([0], "manual-repo"), ([1, 0], "after-fix")]
)
def test_a_repository_not_named_for_merging_goes_to_its_owner(
    tmp_path: Path, reviews: list[int], why: str
) -> None:
    """The map's `merge` is the VM's right, so it must not reach a new repository."""
    tracker = FakeTracker([_row()])
    run = FakeRun(tmp_path / "log.jsonl", merge=2)
    run.reviews = reviews
    bell = _bell(tmp_path, tracker, run, merge=True)
    bell.cfg = bl.Config(
        **{
            **vars(bell.cfg),
            "auto_merge_repos": bl.AUTO_MERGE_REPOS,
            "merge_after_fix": False,
        }
    )
    bell.tick()
    assert "--dry-run" in run.calls[-1][0], "a waiting build changes nothing"
    if reviews == [0]:
        run.codes["merge"] = 0
        bell.tick()
        assert "--dry-run" in run.calls[-1][0]
        assert ("DFY-7", "label:owner", "") in tracker.events
    else:
        run.guard_says = f"already merged: org/kit#12 head {HEAD}\n"
        bell.tick()
    assert _state(tmp_path)["DFY-7"]["state"] == "owner"
    assert _events(tmp_path)[-1]["why"] == why
    assert build_cards(_events(tmp_path), [])[0].autonomous


CONFIG = """
project = "DFY"
label = "bell"
creators = ["owner@example.com"]
repos = ["discovery", "steward"]
author_vm = "claude-agent"
review_vm = "codex-agent"
"""


def test_a_new_repository_is_not_merged_unless_the_config_says_so(
    tmp_path: Path,
) -> None:
    path = tmp_path / "bell.toml"
    path.write_text(CONFIG)
    assert bl.load_config(path).auto_merge_repos == {"discovery", "discovery-toolkit"}
    path.write_text(CONFIG + "auto_merge_repos = []\n")
    assert bl.load_config(path).auto_merge_repos == frozenset()
    for wrong in ('"steward"', "[1]", "true"):
        path.write_text(CONFIG + f"auto_merge_repos = {wrong}\n")
        with pytest.raises(bl.BellError, match="auto_merge_repos"):
            bl.load_config(path)
