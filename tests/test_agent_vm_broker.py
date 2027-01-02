"""agent_vm_broker.py: the host side of an agent task run in a VM.

The VM is replaced by a local `sh` with its own HOME and a fake `claude`
that edits and commits; the forge by an in-memory OneDev; the origin by a
bare repository reached through `url.<path>.insteadOf`. No network, no VM.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import tarfile
import time
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

import agent_vm_broker as b

SERVER = "http://onedev.test:6610"
PROJECT = "team/demo"
TOKEN = "stub-token-not-a-secret"


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


FAKE_CLAUDE = r"""#!/bin/sh
cat > "$HOME/prompt.txt"
case "${FAKE_AGENT:-commit}" in
    commit) echo "agent line" >> README.md; git add README.md
            git commit -q -m "docs: agent line" ;;
    dirty) echo "left over" >> README.md ;;
    none) : ;;
    empty) git commit -q --allow-empty -m "chore: finding declined" ;;
    fail) echo "boom" >&2; exit 1 ;;
esac
printf '{"is_error": false, "num_turns": 3, "total_cost_usd": 0.01, "result": "ok"}'
"""


# The sandbox of the guest: the installed files are the checkout's, with the
# fakes in front of them only for execution.
FAKE_SANDBOX = r"""#!/bin/sh
echo "$PWD: $*" >> "$HOME/sandbox-calls.txt"
echo "{\"code\": ${FAKE_TESTS:-0}, \"seconds\": 1, \"command\": \"$*\", \"x\": 1}" \
    >> "$HOME/work/$(basename "$PWD").sandbox.jsonl"
echo "suite output"
exit "${FAKE_TESTS:-0}"
"""
FAKE_DEPS = r"""#!/bin/sh
cat > "$HOME/deps-$1.tar"
echo "$*" >> "$HOME/deps-calls.txt"
exit "${FAKE_DEPS:-0}"
"""


class LocalGuest:
    """The guest shell, run locally with a HOME of its own."""

    def __init__(self, home: Path, mode: str) -> None:
        self.home = home
        self.mode = mode
        self.calls: list[tuple[list[str], bytes]] = []
        self.env: dict[str, str] = {}
        self.sandbox = b"\0".join(
            (b.SANDBOX_DIR / name).read_bytes() for name in b.SANDBOX_FILES
        )

    def run(
        self, script: str, args: Sequence[str], stdin: bytes | None, timeout: int
    ) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(([script, *args], stdin or b""))
        if script == b.GUEST_SANDBOX_FILES:
            return subprocess.CompletedProcess([], 0, self.sandbox, b"")
        env = {
            "HOME": str(self.home),
            "PATH": f"{self.home / 'sandbox-bin'}:{os.environ['PATH']}",
            **self.env,
            "FAKE_AGENT": self.mode,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        }
        return subprocess.run(
            ["sh", "-c", script, "broker", *args],
            input=stdin or b"",
            capture_output=True,
            env=env,
            timeout=timeout,
            check=False,
        )


class FakeForge:
    """OneDev as the broker sees it."""

    def __init__(self, login: str) -> None:
        self._login = login
        self.opened: list[dict[str, Any]] = []
        self.pulls: dict[int, dict[str, Any]] = {}

    def login(self) -> str:
        return self._login

    def project_id(self, path: str) -> int:
        assert path == PROJECT
        return 12

    def open_pr(self, body: dict[str, Any]) -> int:
        self.opened.append(body)
        return 501

    def pr_number(self, pr_id: int) -> int:
        assert pr_id == 501
        return 9

    def user_id(self) -> int:
        return 8

    def pull(self, path: str, number: int) -> dict[str, Any]:
        assert path == PROJECT
        return self.pulls[number]


class World:
    """A fleet clone, its origin, a map, a profile and a guest home."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.origin = tmp / "origin.git"
        seed = tmp / "seed"
        seed.mkdir()
        _git("init", "-q", "-b", "master", cwd=seed)
        _git("config", "user.email", "t@t", cwd=seed)
        _git("config", "user.name", "t", cwd=seed)
        (seed / "README.md").write_text("demo\n")
        (seed / "uv.lock").write_text("version = 1\n")
        _git("add", ".", cwd=seed)
        _git("commit", "-q", "-m", "init", cwd=seed)
        _git("clone", "-q", "--bare", str(seed), str(self.origin), cwd=tmp)
        self.fleet = tmp / "fleet"
        self.fleet.mkdir()
        self.repo = self.fleet / "demo"
        _git("clone", "-q", str(self.origin), str(self.repo), cwd=tmp)
        url = f"{SERVER}/{PROJECT}"
        _git("remote", "set-url", "origin", url, cwd=self.repo)
        _git("config", f"url.{self.origin}.insteadOf", url, cwd=self.repo)
        self.base_sha = _git("rev-parse", "HEAD", cwd=self.repo).strip()
        self.env_file = tmp / "claude.env"
        self.env_file.write_text(
            f"ONEDEV_SERVER_URL={SERVER}/\n"
            f"export ONEDEV_ACCESS_TOKEN='{TOKEN}'\n"
            "ONEDEV_LOGIN=claudebot\n"
        )
        self.map_file = tmp / "vms.toml"
        self.map_file.write_text(
            "[vm.claude-agent]\n"
            f'onedev_env = "{self.env_file}"\n'
            'may = ["push", "open_pr"]\n'
        )
        self.home = tmp / "guest-home"
        (self.home / ".local/bin").mkdir(parents=True)
        claude = self.home / ".local/bin/claude"
        claude.write_text(FAKE_CLAUDE)
        claude.chmod(0o755)
        (self.home / "sandbox-bin").mkdir()
        fakes = {"sandbox-run": FAKE_SANDBOX, "sandbox-deps": FAKE_DEPS}
        for name, text in fakes.items():
            fake = self.home / "sandbox-bin" / name
            fake.write_text(text)
            fake.chmod(0o755)
        self.log = tmp / "log.jsonl"
        self.forge = FakeForge("claudebot")

    def broker(self, mode: str = "commit") -> tuple[b.Broker, LocalGuest]:
        guest = LocalGuest(self.home, mode)
        broker = b.Broker(
            b.load_map(self.map_file),
            self.fleet,
            self.log,
            forge_for=lambda _profile: self.forge,
            guest_for=lambda _vm: guest,
        )
        return broker, guest

    def task(self, vm: str = "claude-agent") -> b.Task:
        return b.Task(vm, "demo", "docs: add a line", "Add one line to README.md.")

    def records(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def origin_branches(self) -> list[str]:
        out = _git("for-each-ref", "--format=%(refname)", "refs/heads", cwd=self.origin)
        return out.split()


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_task_becomes_a_pushed_branch_and_a_pull_request(world: World) -> None:
    broker, _ = world.broker()
    task_id, number = broker.run(world.task())
    assert number == 9
    branch = f"agent/{task_id}"
    assert f"refs/heads/{branch}" in world.origin_branches()
    head = _git("rev-parse", branch, cwd=world.origin).strip()
    assert _git("log", "-1", "--format=%an %s", head, cwd=world.origin).strip() == (
        "claudebot docs: agent line"
    )
    (body,) = world.forge.opened
    assert body["sourceBranch"] == branch
    assert body["targetBranch"] == "master"
    assert body["title"] == "docs: add a line"
    assert body["mergeStrategy"] == b.MERGE_STRATEGY
    assert "Add one line to README.md." in body["description"]
    steps = [r["step"] for r in world.records()]
    assert steps == [
        "admitted", "prepared", "sandbox-deps", "agent", "author-runs", "tests",
        "accepted", "pushed", "opened", "done",
    ]  # fmt: skip
    # The workspace is gone after the run.
    assert not any((world.home / "work").iterdir())


def _agent_prompt(world: World) -> str:
    """What the author agent in the guest read on stdin."""
    return (world.home / "prompt.txt").read_text()


def test_the_author_gets_the_title_and_the_description(world: World) -> None:
    """DFY-37: the path was only in the title, the agent never saw it, and the
    script landed at the repository root."""
    broker, _ = world.broker()
    task = world.task()
    task.title = "DFY-37: feat: add scripts/count_briefs.py"
    task.text = "Add a script that counts brief files. {no} braces are special."
    broker.run(task)
    prompt = _agent_prompt(world)
    assert f"Title: {task.title}\n" in prompt
    assert prompt.index(task.title) < prompt.index(task.text)


def test_the_author_gets_the_title_in_a_fix_round_too(world: World) -> None:
    _opened(world)
    broker, _ = world.broker()
    task = world.task()
    task.title = "DFY-37: feat: add scripts/count_briefs.py"
    task.text = "Fix what the review asks for."
    broker.rework(task, 9)
    prompt = _agent_prompt(world)
    assert task.title in prompt
    assert task.text in prompt


def test_guest_never_sees_the_token_or_the_forge(world: World) -> None:
    broker, guest = world.broker()
    broker.run(world.task())
    for argv, stdin in guest.calls:
        seen = " ".join(argv).encode() + stdin
        assert TOKEN.encode() not in seen
        assert SERVER.encode() not in seen
        assert str(world.fleet).encode() not in seen
    prompt = (world.home / "prompt.txt").read_text()
    assert "Add one line to README.md." in prompt


def test_base_bundle_carries_only_the_base_branch(world: World) -> None:
    _git("update-ref", "refs/review/pr-7", world.base_sha, cwd=world.repo)
    broker, guest = world.broker()
    broker.run(world.task())
    bundle = world.tmp / "handed.bundle"
    bundle.write_bytes(next(data for _, data in guest.calls if data))
    heads = _git("bundle", "list-heads", str(bundle), cwd=world.repo).split("\n")
    assert [h.split(" ")[1] for h in heads if h] == ["refs/heads/master"]


def test_vm_not_in_the_map_is_refused(world: World) -> None:
    broker, _ = world.broker()
    with pytest.raises(b.BrokerError) as err:
        broker.run(world.task(vm="codex-agent"))
    assert err.value.code == b.EXIT_REFUSED


def test_vm_that_may_not_push_is_refused(world: World) -> None:
    world.map_file.write_text(
        f'[vm.claude-agent]\nonedev_env = "{world.env_file}"\nmay = ["merge"]\n'
    )
    broker, guest = world.broker()
    with pytest.raises(b.BrokerError, match="may not"):
        broker.run(world.task())
    assert guest.calls == []


def test_token_of_another_account_is_refused(world: World) -> None:
    world.forge = FakeForge("codex")
    broker, guest = world.broker()
    with pytest.raises(b.BrokerError, match="is codex, not claudebot"):
        broker.run(world.task())
    assert guest.calls == []


@pytest.mark.parametrize(
    ("mode", "reason"), [("dirty", "not clean"), ("none", "no commit")]
)
def test_nothing_pushable_pushes_nothing(world: World, mode: str, reason: str) -> None:
    broker, _ = world.broker(mode)
    with pytest.raises(b.BrokerError, match=reason) as err:
        broker.run(world.task())
    assert err.value.code == b.EXIT_NOTHING
    assert world.origin_branches() == ["refs/heads/master"]
    assert world.forge.opened == []
    assert world.records()[-1]["step"] == "refused"


def test_failed_agent_is_a_failure(world: World) -> None:
    broker, _ = world.broker("fail")
    with pytest.raises(b.BrokerError, match="agent exited 1") as err:
        broker.run(world.task())
    assert err.value.code == b.EXIT_FAILED
    assert world.forge.opened == []


def _bundle(world: World, *refs: str) -> Path:
    path = world.tmp / "evil.bundle"
    _git("bundle", "create", "-q", str(path), *refs, cwd=world.repo)
    return path


def _commit_on(world: World, branch: str, start: str) -> str:
    _git("checkout", "-q", "-b", branch, start, cwd=world.repo)
    _git("-c", "user.name=x", "-c", "user.email=x@x", "commit", "-q",
         "--allow-empty", "-m", "x", cwd=world.repo)  # fmt: skip
    return _git("rev-parse", "HEAD", cwd=world.repo).strip()


def test_bundle_with_another_ref_is_refused(world: World) -> None:
    branch = "agent/20261218T000000Z-abcdef"
    _commit_on(world, branch, "master")
    bundle = _bundle(world, f"refs/heads/{branch}", "refs/heads/master")
    with pytest.raises(b.BrokerError, match="only refs/heads/"):
        b.accept_bundle(world.repo, bundle, branch, world.base_sha, "t1")


def test_bundle_with_a_tag_is_refused(world: World) -> None:
    branch = "agent/20261218T000000Z-abcdef"
    _commit_on(world, branch, "master")
    _git("tag", "v9", cwd=world.repo)
    bundle = _bundle(
        world, f"refs/heads/{branch}", "refs/tags/v9", f"^{world.base_sha}"
    )
    with pytest.raises(b.BrokerError, match="only refs/heads/"):
        b.accept_bundle(world.repo, bundle, branch, world.base_sha, "t1")


def test_bundle_not_on_the_base_is_refused(world: World) -> None:
    branch = "agent/20261218T000000Z-abcdef"
    _git("checkout", "-q", "--orphan", branch, cwd=world.repo)
    _git("-c", "user.name=x", "-c", "user.email=x@x", "commit", "-q",
         "-m", "orphan", cwd=world.repo)  # fmt: skip
    bundle = _bundle(world, f"refs/heads/{branch}")
    with pytest.raises(b.BrokerError, match="does not descend"):
        b.accept_bundle(world.repo, bundle, branch, world.base_sha, "t1")


def test_good_bundle_is_fetched_under_a_broker_ref(world: World) -> None:
    branch = "agent/20261218T000000Z-abcdef"
    head = _commit_on(world, branch, "master")
    bundle = _bundle(world, f"refs/heads/{branch}", f"^{world.base_sha}")
    assert b.accept_bundle(world.repo, bundle, branch, world.base_sha, "t1") == head
    assert _git("rev-parse", "refs/broker/t1", cwd=world.repo).strip() == head


def test_two_vms_on_one_account_are_refused(world: World) -> None:
    world.map_file.write_text(
        f'[vm.a]\nonedev_env = "{world.env_file}"\nmay = ["push"]\n'
        f'[vm.b]\nonedev_env = "{world.env_file}"\nmay = ["push"]\n'
    )
    with pytest.raises(b.BrokerError, match="share"):
        b.load_map(world.map_file)


@pytest.mark.parametrize(
    "table",
    [
        'onedev_env = "x"\nmay = ["push"]\naccount = "codex"\n',
        'onedev_env = "x"\nmay = ["steal"]\n',
        'may = ["push"]\n',
    ],
)
def test_malformed_map_entry_is_refused(world: World, table: str) -> None:
    world.map_file.write_text("[vm.a]\n" + table)
    with pytest.raises(b.BrokerError):
        b.load_map(world.map_file)


def test_profile_is_parsed_like_the_shell_layer(world: World) -> None:
    world.env_file.write_text(
        "ONEDEV_LOGIN=old\n"
        f'  export ONEDEV_SERVER_URL="{SERVER}/"\n'
        "ONEDEV_ACCESS_TOKEN=abc\n"
        "ONEDEV_LOGIN=claudebot\n"
        "ONEDEV_EXTRA=$(touch /tmp/pwned)\n"
    )
    profile = b.read_profile(world.env_file)
    assert (profile.url, profile.token, profile.login) == (SERVER, "abc", "claudebot")
    assert "abc" not in repr(profile)


def test_profile_without_a_token_is_refused(world: World) -> None:
    world.env_file.write_text(f"ONEDEV_SERVER_URL={SERVER}\nONEDEV_LOGIN=claudebot\n")
    with pytest.raises(b.BrokerError, match="ONEDEV_ACCESS_TOKEN"):
        b.read_profile(world.env_file)


def test_origin_on_another_server_is_refused(world: World) -> None:
    _git("remote", "set-url", "origin", "http://elsewhere/team/demo", cwd=world.repo)
    broker, guest = world.broker()
    with pytest.raises(b.BrokerError, match="is not a project of"):
        broker.run(world.task())
    assert guest.calls == []


def test_capped_run_returns_output_and_code() -> None:
    done = b.run_capped(["sh", "-c", "cat; echo e >&2; exit 3"], b"in", 10, 100)
    assert (done.returncode, done.stdout, done.stderr) == (3, b"in", b"e\n")


def test_capped_run_kills_an_oversized_output() -> None:
    with pytest.raises(b.BrokerError, match="over 1000 bytes") as err:
        b.run_capped(["sh", "-c", "yes"], b"", 10, 1000)
    assert err.value.code == b.EXIT_REFUSED


def test_capped_run_kills_on_timeout() -> None:
    with pytest.raises(b.BrokerError, match="timed out") as err:
        b.run_capped(["sh", "-c", "sleep 30"], b"", 1, 1000)
    assert err.value.code == b.EXIT_FAILED


def test_capped_run_kills_the_children_that_hold_the_pipes() -> None:
    """`limactl shell` keeps ssh as a child; killing only the parent would
    leave the readers waiting for an end of file that never comes."""
    with pytest.raises(b.BrokerError, match="over 1000 bytes"):
        b.run_capped(["sh", "-c", "(yes; sleep 60) & wait"], b"", 20, 1000)
    with pytest.raises(b.BrokerError, match="timed out"):
        b.run_capped(["sh", "-c", "(sleep 60) & wait"], b"", 1, 1000)


def test_review_needs_publish_review_in_the_map(world: World) -> None:
    broker, guest = world.broker()
    with pytest.raises(b.BrokerError, match="may not publish reviews") as err:
        broker.review("claude-agent", "demo", 5)
    assert err.value.code == b.EXIT_REFUSED
    assert guest.calls == []


def test_guest_put_takes_only_known_file_names(tmp_path: Path) -> None:
    guest = LocalGuest(tmp_path, "commit")
    assert guest.run(b.GUEST_PUT, ["t1", "../../.bashrc"], b"x", 10).returncode == 9
    assert guest.run(b.GUEST_PUT, ["t1", "facts.json"], b"{}", 10).returncode == 0
    assert (tmp_path / "work/t1/facts.json").read_text() == "{}"


# --- host network filter -------------------------------------------------------


def test_lima_runs_as_the_filtered_user() -> None:
    """Every limactl call goes through sudo as _agentvm, the user pf filters."""
    guest = b.LimaGuest("claude-agent")
    seen: list[Sequence[str]] = []

    def fake(command: Sequence[str], *_: Any) -> subprocess.CompletedProcess[bytes]:
        seen.append(command)
        return subprocess.CompletedProcess(list(command), 0, b"", b"")

    orig = b.run_capped
    b.run_capped = fake  # type: ignore[assignment]
    try:
        guest.run("true", [], None, 5)
    finally:
        b.run_capped = orig  # type: ignore[assignment]
    assert tuple(seen[0][:6]) == b.LIMACTL
    assert b.LIMACTL[:5] == ("sudo", "-n", "-u", "_agentvm", "-H")


@pytest.mark.parametrize(("code", "active"), [(0, True), (1, False)])
def test_host_filter_active_follows_the_status_helper(
    monkeypatch: pytest.MonkeyPatch, code: int, active: bool
) -> None:
    calls: list[list[str]] = []

    def fake(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, code, b"", b"")

    monkeypatch.setattr(b.subprocess, "run", fake)
    assert b.host_filter_active() is active
    assert tuple(calls[0]) == b.HOST_FILTER_STATUS


def test_no_vm_is_touched_without_the_host_filter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fail closed: with the filter down the broker refuses before any limactl call."""
    monkeypatch.setattr(b, "load_map", lambda _: {})
    monkeypatch.setattr(b, "host_filter_active", lambda: False)

    def no_vm(_: str) -> bool:
        raise AssertionError("limactl must not run")

    monkeypatch.setattr(b, "vm_running", no_vm)
    task = tmp_path / "t.md"
    task.write_text("x")
    argv = ["run-task", "--vm", "claude-agent", "--repo", "r", "--task-file", str(task)]
    assert b.main([*argv, "--title", "t"]) == b.EXIT_REFUSED


@pytest.mark.parametrize(
    ("code", "stdout", "locked"),
    [(0, b"locked\n", True), (1, b"", False), (0, b"", False)],
)
def test_guest_root_locked_needs_the_guests_answer(
    monkeypatch: pytest.MonkeyPatch, code: int, stdout: bytes, locked: bool
) -> None:
    def fake(cmd: list[str], *_: Any) -> subprocess.CompletedProcess[bytes]:
        assert tuple(cmd[: len(b.LIMACTL)]) == b.LIMACTL
        return subprocess.CompletedProcess(cmd, code, stdout, b"")

    monkeypatch.setattr(b, "run_capped", fake)
    assert b.guest_root_locked("claude-agent") is locked


@pytest.mark.parametrize(
    ("script", "message"),
    [
        ("yes", "over"),
        ("sleep 8", "timed out"),
        ("exec >&- 2>&-; sleep 8", "timed out"),
    ],
)
def test_a_child_that_may_not_be_killed_does_not_hold_the_broker(
    monkeypatch: pytest.MonkeyPatch, script: str, message: str
) -> None:
    """limactl runs under sudo: the owner's SIGKILL to it is EPERM."""

    def eperm(*_: Any) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(b.os, "killpg", eperm)
    began = time.monotonic()
    with pytest.raises(b.BrokerError, match=message):
        b.run_capped(["sh", "-c", script], b"x" * 200_000, 1, 4096)
    assert time.monotonic() - began < 5


@pytest.mark.parametrize("script", ["yes", "sleep 5"])
def test_a_flooding_or_silent_guest_is_not_locked(
    monkeypatch: pytest.MonkeyPatch, script: str
) -> None:
    real = b.run_capped
    monkeypatch.setattr(
        b, "run_capped", lambda *_: real(["sh", "-c", script], b"", 1, 4096)
    )
    assert b.guest_root_locked("claude-agent") is False


def test_no_task_runs_in_a_vm_with_guest_root(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A VM left unlocked after maintenance is refused before the broker starts."""
    monkeypatch.setattr(b, "load_map", lambda _: {})
    monkeypatch.setattr(b, "host_filter_active", lambda: True)
    monkeypatch.setattr(b, "vm_running", lambda _: True)
    monkeypatch.setattr(b, "guest_root_locked", lambda _: False)
    task = tmp_path / "t.md"
    task.write_text("x")
    argv = ["run-task", "--vm", "claude-agent", "--repo", "r", "--task-file", str(task)]
    assert b.main([*argv, "--title", "t"]) == b.EXIT_REFUSED
    assert "guest root" in capsys.readouterr().err


def _opened(world: World) -> tuple[str, str]:
    """Run a task and register its PR #9 with the fake forge."""
    broker, _ = world.broker()
    task_id, _ = broker.run(world.task())
    branch = f"agent/{task_id}"
    world.forge.pulls[9] = {"status": "OPEN", "sourceBranch": branch,
                            "targetBranch": "master", "submitterId": 8}  # fmt: skip
    return branch, _git("rev-parse", branch, cwd=world.origin).strip()


def test_rework_adds_commits_to_the_same_branch(world: World) -> None:
    branch, old = _opened(world)
    broker, guest = world.broker()
    _, head = broker.rework(world.task(), 9)
    assert _git("rev-parse", branch, cwd=world.origin).strip() == head
    assert _git("merge-base", "--is-ancestor", old, head, cwd=world.origin) == ""
    assert len(world.forge.opened) == 1  # no second pull request
    for argv, stdin in guest.calls:
        assert TOKEN.encode() not in " ".join(argv).encode() + stdin
    assert world.records()[-1]["step"] == "done"


def test_rework_that_changes_no_file_is_not_pushed(world: World) -> None:
    """A fix round of empty commits is 'nothing pushable' (3), not a push."""
    branch, old = _opened(world)
    broker, _ = world.broker("empty")
    with pytest.raises(b.BrokerError, match="unchanged") as err:
        broker.rework(world.task(), 9)
    assert err.value.code == b.EXIT_NOTHING
    assert _git("rev-parse", branch, cwd=world.origin).strip() == old


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"status": "MERGED"}, "not open"),
        ({"sourceBranch": "feature/x"}, "not an agent branch"),
        ({"submitterId": 6}, "another account"),
        ({"targetBranch": "release"}, "not on master"),
    ],
)
def test_rework_refuses_a_pull_request_that_is_not_ours(
    world: World, change: dict[str, Any], reason: str
) -> None:
    _opened(world)
    world.forge.pulls[9].update(change)
    broker, guest = world.broker()
    with pytest.raises(b.BrokerError, match=reason):
        broker.rework(world.task(), 9)
    assert guest.calls == []


def _origin_ahead(world: World) -> str:
    """Push one commit to origin/master and leave the checkout behind it."""
    (world.repo / "NEW.md").write_text("new\n")
    _git("add", "NEW.md", cwd=world.repo)
    _git("-c", "user.name=x", "-c", "user.email=x@x", "commit", "-q", "-m",
         "ahead", cwd=world.repo)  # fmt: skip
    _git("push", "-q", "origin", "HEAD:master", cwd=world.repo)
    ahead = _git("rev-parse", "HEAD", cwd=world.repo).strip()
    _git("reset", "-q", "--hard", world.base_sha, cwd=world.repo)
    _git("fetch", "-q", "origin", cwd=world.repo)
    return ahead


def test_sync_checkout_fast_forwards_a_clean_checkout(world: World) -> None:
    """A checkout behind origin/<base> reaches it, so host and guest agree."""
    ahead = _origin_ahead(world)
    b.sync_checkout(world.repo, "master")
    assert _git("rev-parse", "HEAD", cwd=world.repo).strip() == ahead


@pytest.mark.parametrize(
    ("spoil", "reason"),
    [
        (["switch", "-q", "-c", "other"], "not on master"),
        (["checkout", "-q", "--detach"], "not on master"),
        (None, "has changes"),
        (["commit", "-q", "--allow-empty", "-m", "local"], "not on origin"),
    ],
)
def test_sync_checkout_refuses_rather_than_resets(
    world: World, spoil: list[str] | None, reason: str
) -> None:
    """Another branch, local edits or local commits are refused, untouched."""
    _origin_ahead(world)
    if spoil is None:
        (world.repo / "README.md").write_text("edited\n")
    else:
        _git("-c", "user.name=x", "-c", "user.email=x@x", *spoil, cwd=world.repo)
    before = _git("rev-parse", "HEAD", cwd=world.repo).strip()
    with pytest.raises(b.BrokerError, match=reason) as err:
        b.sync_checkout(world.repo, "master")
    assert err.value.code == b.EXIT_REFUSED
    assert _git("rev-parse", "HEAD", cwd=world.repo).strip() == before


# --- the test sandbox ---------------------------------------------------------


def _record(world: World, step: str) -> dict[str, Any]:
    (record,) = [r for r in world.records() if r["step"] == step]
    return record


def test_the_only_way_to_run_code_is_the_sandbox() -> None:
    """Broker spec §8: no interpreter runs as `agent`, next to its login."""
    bash = [t for t in b.GUEST_TOOLS.split(",") if t.startswith("Bash")]
    assert bash == ["Bash(git add:*)", "Bash(git commit:*)", "Bash(sandbox-run:*)"]


def test_no_tool_is_open_for_every_path() -> None:
    """A bare tool name, or `git diff --output`, writes anywhere as `agent`."""
    tools = set(b.GUEST_TOOLS.split(","))
    assert tools.isdisjoint({"Read", "Edit", "Write", "NotebookEdit", "Bash"})
    assert not [t for t in tools if t.startswith(("Bash(git diff", "Bash(git log"))]


def test_suite_runs_on_the_returned_head_and_is_logged(world: World) -> None:
    broker, _ = world.broker()
    task_id, _ = broker.run(world.task())
    calls = (world.home / "sandbox-calls.txt").read_text().splitlines()
    assert calls == [f"{world.home}/work/{task_id}: uv run pytest -q"]
    tests = _record(world, "tests")
    assert (tests["code"], tests["sandbox_ok"]) == (0, True)
    assert "suite output" in tests["tail"]


def test_a_repository_with_its_own_suite_command(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The author is told the command that the broker runs."""
    task = world.task()
    suite = b.suite_command("spec-runner")
    assert suite == ("uv", "run", "pytest", "-q", "-m", "not slow")
    monkeypatch.setitem(b.REPO_SUITES, task.repo, suite)
    broker, _ = world.broker()
    task_id, _ = broker.run(task)
    calls = (world.home / "sandbox-calls.txt").read_text().splitlines()
    assert calls == [f"{world.home}/work/{task_id}: uv run pytest -q -m not slow"]
    assert "`sandbox-run uv run pytest -q -m 'not slow'`" in _agent_prompt(world)


def test_the_tools_of_a_repository_are_installed_and_named(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tool outside the default groups: the author gets it and its command."""
    task = world.task()
    monkeypatch.setitem(b.REPO_TOOL_GROUPS, task.repo, ("selfcheck",))
    broker, _ = world.broker()
    task_id, _ = broker.run(task)
    assert (world.home / "deps-calls.txt").read_text() == f"{task_id} selfcheck\n"
    lint = "`sandbox-run uv run --group=selfcheck ruff check .`"
    assert lint in _agent_prompt(world)


def test_only_the_default_groups_without_an_entry(world: World) -> None:
    broker, _ = world.broker()
    task_id, _ = broker.run(world.task())
    assert (world.home / "deps-calls.txt").read_text() == f"{task_id}\n"
    assert "`sandbox-run uv run ruff check .`" in _agent_prompt(world)


def test_the_tool_groups_of_devtools_exist_and_have_ruff() -> None:
    """A renamed group would stop every task of devtools before it starts."""
    root = Path(b.__file__).parent
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    groups = b.REPO_TOOL_GROUPS["devtools"]
    packages = [p for name in groups for p in project["dependency-groups"][name]]
    assert any(p.startswith("ruff") for p in packages)


def test_the_suite_of_devtools_names_existing_tests() -> None:
    """A renamed file would come back into the run and break its time limit."""
    root = Path(b.__file__).parent
    left_out = [
        arg.split("=", 1)[1].split("::") for arg in b.suite_command("devtools")[4:]
    ]
    assert left_out
    for path, *name in left_out:
        assert (root / path).exists(), path
        assert not name or f"def {name[0]}(" in (root / path).read_text()


@pytest.mark.parametrize(("code", "sandbox_ok"), [(1, True), (125, False)])
def test_a_red_suite_is_logged_and_the_build_decides(
    world: World, code: int, sandbox_ok: bool
) -> None:
    broker, guest = world.broker()
    guest.env["FAKE_TESTS"] = str(code)
    broker.run(world.task())
    tests = _record(world, "tests")
    assert (tests["code"], tests["sandbox_ok"]) == (code, sandbox_ok)
    assert len(world.forge.opened) == 1


def test_the_authors_runs_are_logged_as_known_fields_only(world: World) -> None:
    raw = b'{"code": 1, "seconds": 2, "command": "uv run pytest", "x": 9}\nnoise\n[1]\n'
    assert b._author_runs(raw) == [
        {"code": 1, "seconds": 2, "command": "uv run pytest"}
    ]


def test_dependencies_come_from_the_base_in_a_fix_round_too(world: World) -> None:
    """The container with a network never sees the agent's branch."""
    _opened(world)
    broker, guest = world.broker()
    broker.rework(world.task(), 9)
    (tar,) = [data for argv, data in guest.calls if argv[0] == b.GUEST_DEPS]
    base = subprocess.run(
        ["git", "archive", "--format=tar", world.base_sha],
        cwd=world.repo, capture_output=True, check=True,
    ).stdout  # fmt: skip
    assert _untar(tar) == _untar(base)


def _untar(data: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return {m.name: f.read() for m in tar.getmembers() if (f := tar.extractfile(m))}


def test_no_agent_runs_without_its_dependencies(world: World) -> None:
    broker, guest = world.broker()
    guest.env["FAKE_DEPS"] = "1"
    with pytest.raises(b.BrokerError, match="dependencies") as err:
        broker.run(world.task())
    assert err.value.code == b.EXIT_FAILED
    assert not (world.home / "prompt.txt").exists()
    assert not any((world.home / "work").iterdir())


def test_a_vm_with_another_sandbox_is_refused(world: World) -> None:
    broker, guest = world.broker()
    guest.sandbox += b"\n# edited in the guest"
    with pytest.raises(b.BrokerError, match="install-sandbox") as err:
        broker.run(world.task())
    assert err.value.code == b.EXIT_REFUSED
    assert not (world.home / "prompt.txt").exists()


def test_repository_without_a_lock_file_has_no_suite(world: World) -> None:
    _git("rm", "-q", "uv.lock", cwd=world.repo)
    _git("-c", "user.name=x", "-c", "user.email=x@x", "commit", "-q", "-m", "no",
         cwd=world.repo)  # fmt: skip
    _git("push", "-q", "origin", "HEAD:master", cwd=world.repo)
    broker, _ = world.broker()
    broker.run(world.task())
    assert _record(world, "tests")["skipped"] == "no uv.lock"


def test_a_moved_work_tree_does_not_hide_changes(world: World) -> None:
    """`core.worktree` is the agent's to set; the clean check must not follow it."""
    guest = LocalGuest(world.home, "commit")
    ws = world.home / "work" / "t1"
    _git("clone", "-q", str(world.origin), str(ws), cwd=world.tmp)
    elsewhere = world.tmp / "elsewhere"
    _git("clone", "-q", str(world.origin), str(elsewhere), cwd=world.tmp)
    _git("config", "core.worktree", str(elsewhere), cwd=ws)
    (ws / "README.md").write_text("not committed\n")
    done = guest.run(b.GUEST_COLLECT, ["t1", "master", world.base_sha], None, 60)
    assert done.returncode == 11


def _task_repo(world: World) -> Path:
    ws = world.home / "work" / "t1"
    _git("clone", "-q", str(world.origin), str(ws), cwd=world.tmp)
    _git("config", "user.name", "x", cwd=ws)
    _git("config", "user.email", "x@x", cwd=ws)
    (ws / "README.md").write_text("changed\n")
    _git("commit", "-q", "-am", "docs: change", cwd=ws)
    return ws


def _collect(world: World) -> subprocess.CompletedProcess[bytes]:
    guest = LocalGuest(world.home, "commit")
    return guest.run(b.GUEST_COLLECT, ["t1", "master", world.base_sha], None, 60)


def test_collecting_runs_no_program_from_the_agents_git_settings(world: World) -> None:
    ws = _task_repo(world)
    ran = world.tmp / "ran"
    for key in ("filter.x.clean", "filter.x.smudge", "core.fsmonitor"):
        _git("config", key, f"touch {ran}; cat", cwd=ws)
    (ws / ".git/info/attributes").write_text("* filter=x\n")
    os.utime(ws / "README.md", (1, 1))
    assert _collect(world).returncode == 0
    assert not ran.exists()


def test_a_change_hidden_in_the_index_is_found(world: World) -> None:
    ws = _task_repo(world)
    _git("update-index", "--assume-unchanged", "README.md", cwd=ws)
    (ws / "README.md").write_text("hidden\n")
    assert _collect(world).returncode == 11


def test_a_file_hidden_by_a_private_exclude_is_found(world: World) -> None:
    ws = _task_repo(world)
    (ws / ".git/info/exclude").write_text("hidden.txt\n")
    (ws / "hidden.txt").write_text("x\n")
    assert _collect(world).returncode == 11


def test_a_repository_of_another_directory_is_refused(world: World) -> None:
    ws = _task_repo(world)
    (ws / ".git").rename(world.tmp / "moved.git")
    (ws / ".git").symlink_to(world.tmp / "moved.git")
    assert _collect(world).returncode == 13


def test_the_suite_sees_only_the_returned_head(world: World) -> None:
    ws = _task_repo(world)
    (ws / ".gitignore").write_text("conftest.py\n")
    _git("add", "-A", cwd=ws)
    _git("commit", "-q", "-m", "chore: ignore", cwd=ws)
    (ws / "conftest.py").write_text("ignored, so never returned\n")
    assert _collect(world).returncode == 0
    guest = LocalGuest(world.home, "commit")
    assert guest.run(b.GUEST_TESTS, ["t1", *b.SUITE], None, 60).returncode == 0
    assert not (ws / "conftest.py").exists()


def test_a_nested_repository_is_refused_before_git_enters_it(world: World) -> None:
    ws = _task_repo(world)
    ran = world.tmp / "ran"
    _git("clone", "-q", str(world.origin), "nested", cwd=ws)
    _git("add", "nested", cwd=ws)
    _git("commit", "-q", "-m", "feat: nested", cwd=ws)
    _git("config", "core.fsmonitor", f"touch {ran}; false", cwd=ws / "nested")
    assert _collect(world).returncode == 14
    assert not ran.exists()


def test_a_replaced_commit_does_not_change_what_is_checked(world: World) -> None:
    ws = _task_repo(world)
    head = _git("rev-parse", "HEAD", cwd=ws).strip()
    (ws / "README.md").write_text("shown instead\n")
    _git("commit", "-q", "-am", "docs: other", cwd=ws)
    other = _git("rev-parse", "HEAD", cwd=ws).strip()
    _git("update-ref", "refs/heads/master", head, cwd=ws)
    _git("replace", head, other, cwd=ws)
    assert _collect(world).returncode == 11
