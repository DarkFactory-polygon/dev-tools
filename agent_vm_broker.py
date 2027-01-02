#!/usr/bin/env python3
"""agent_vm_broker — run an agent task in its VM, publish the result on OneDev.

First slice of `docs/superpowers/specs/2026-12-18-agent-vm-forge-broker-design.md`
(§10 step 2: the map, `push` and `open_pr`, the log). The agent runs in a VM
and holds no forge token; this host-side broker does every forge action, and
it picks the OneDev account from the VM it opened a session into, never from
anything the guest says.

One `run-task` call, synchronous, in this order:

1. Read the map (`~/.config/darkfactory/broker/vms.toml`, owner-edited, §5)
   and the VM's OneDev env file; check the login against `/users/me`.
2. Refresh the base branch of the fleet clone from OneDev (token in the
   environment of that one git call) and hand the guest a `git bundle` of it
   together with the task text. The guest gets no token, no URL of the forge
   and no host path.
3. Run Claude Code in the guest as the unprivileged user `agent`, in a fresh
   workspace, on a new branch `agent/<task id>`.
4. Take back a bundle of that branch only (§7). Refuse unless it carries
   exactly `refs/heads/<branch>`, descends from the base handed out, adds at
   least one commit and the guest work tree is clean.
5. Push the branch as the VM's account (never forced, never the base) and
   open the pull request with that account as the submitter.

Every step and its outcome is appended to the log
(`~/.local/state/darkfactory/broker/log.jsonl`).

Not in this slice: the outbox/inbox pull loop (§4), `request_review`,
`publish_review` and `merge` (§6), Huly as the task source. The task comes
from a file. Untrusted code: only a trusted, test-only task until a host-side
network filter exists (§9 Q3).

Usage:

    agent_vm_broker.py check-map [--map FILE]
    agent_vm_broker.py run-task --vm claude-agent --repo discovery-toolkit \\
        --task-file task.md --title "docs: ..." [--fleet-root DIR]
    agent_vm_broker.py run-task ... --rework-pr N   # more commits on own PR N
    agent_vm_broker.py review --vm codex-agent --repo discovery-toolkit --pr N \\
        [--targeted] [--verdict-out FILE]

Exit codes: 0 pull request opened; 2 configuration or a refused request;
3 the agent produced nothing that can be pushed; 4 the forge or the VM
failed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Protocol

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_NOTHING = 3
EXIT_FAILED = 4

KNOWN_KINDS = frozenset(
    {"push", "open_pr", "request_review", "publish_review", "merge"}
)
MAP_KEYS = frozenset({"onedev_env", "may"})
DEFAULT_MAP = Path("~/.config/darkfactory/broker/vms.toml")
DEFAULT_LOG = Path("~/.local/state/darkfactory/broker/log.jsonl")
DEVTOOLS = Path(__file__).resolve().parent
DEFAULT_FLEET_ROOT = Path("~/labs/DarkFactory-polygon/onedev-fleet")
MAX_TASK_BYTES = 64 * 1024
MAX_BUNDLE_BYTES = 20 * 1024 * 1024
MAX_COMMITS = 20
AGENT_TIMEOUT_S = 30 * 60
VM_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
BRANCH_RE = re.compile(r"agent/[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}")
SHA_RE = re.compile(r"[0-9a-f]{40}")
MERGE_STRATEGY = "SQUASH_SOURCE_BRANCH_COMMITS"
# The VMs run as the macOS user _agentvm, whose sockets the host pf anchor keeps off the
# LAN (scripts/agentvm/, runbook docs/runbooks/agent-vm-host-filter.md). The wrapper runs
# limactl under a Seatbelt profile that denies ICMP, which pf cannot match by user.
LIMACTL = (
    "sudo", "-n", "-u", "_agentvm", "-H",
    "/usr/local/libexec/darkfactory/agentvm-limactl",
)  # fmt: skip
HOST_FILTER_STATUS = ("sudo", "-n", "/usr/local/libexec/darkfactory/agentvm-pf-status")
# Allowed on top of what `acceptEdits` gives inside the task directory: edits
# (not in `.git` or `.claude`), reads, and the read-only forms of git. A bare
# "Edit", "Write" or "Read" would open every path of `agent`, and a rule such as
# "Bash(git diff:*)" also covers `git diff --output=<any file>`.
GUEST_TOOLS = ",".join(
    [
        "Glob",
        "Grep",
        "Bash(git add:*)",
        "Bash(git commit:*)",
        # Code runs only there: a throwaway container without the home of
        # `agent`, network or capabilities. Never add an interpreter here.
        "Bash(sandbox-run:*)",
    ]
)
# The suite of a repository, for the author and for the broker's own run. The
# slow tests of spec-runner need a package index, and its CI leaves them out.
# The whole suite of devtools does not fit in the time limit: left out are the
# installer (refuses Linux on ARM), selfcheck (needs a network), five slow
# files, and a test that calls `make`. The required build runs them.
SUITE = ("uv", "run", "pytest", "-q")
REPO_SUITES = {
    "devtools": (
        *SUITE,
        "--ignore=tests/df",
        "--ignore=tests/selfcheck",
        "--ignore=tests/test_governance_approve_node.py",
        "--ignore=tests/test_governance_criteria_close.py",
        "--ignore=tests/test_governance_sandbox_live.py",
        "--ignore=tests/test_governance_waves_e2e.py",
        "--ignore=tests/test_harness_trust.py",
        (
            "--deselect=tests/test_edge_check_cli.py"
            "::test_make_edge_check_target_runs_under_uv"
        ),
    ),
    "spec-runner": (*SUITE, "-m", "not slow"),
}
# The linter of a repository that does not have it in the default dependency
# groups, at the version of its lock file. Not the whole group of devtools: some
# of its packages download a program from GitHub when they are installed.
REPO_LINTERS = {"devtools": "ruff==0.16.9"}
PROMPT_RULES = """\
You work in a git repository checked out on branch {branch}. Do the task
below inside this repository only. When you are done, commit every change on
this branch with `git add` and `git commit` and a conventional commit
message; leave the work tree clean. Do not push, do not create branches, do
not try to reach any forge: the result is taken from your commits.

Run code only with `sandbox-run <command>`, for example
`sandbox-run {suite}` or `sandbox-run {lint}`. It runs
the command on a copy of the work tree as it is now, committed or not, in a
container without a network; files changed there are not kept. Before the last
commit run the whole suite, exactly as in the first example, and fix what your
change broke. If you could not run it, say so in the commit message.

The task is the title and the description together: a path or a name given
only in the title is a requirement too.

Title: {title}

Task:

"""


def suite_command(repo: str) -> tuple[str, ...]:
    """The command that runs the suite of a repository in the sandbox."""
    return REPO_SUITES.get(repo, SUITE)


def lint_command(repo: str) -> tuple[str, ...]:
    """The lint command that the author is given as an example."""
    linter = REPO_LINTERS.get(repo)
    extra = ("--with", linter) if linter else ()
    return ("uv", "run", *extra, "ruff", "check", ".")


class BrokerError(Exception):
    """A refusal or a failure with its exit code."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class VmEntry:
    """One VM of the map: its OneDev env file and the kinds it may ask for."""

    name: str
    onedev_env: Path
    may: frozenset[str]


@dataclass(frozen=True)
class Profile:
    """A OneDev account as its env file names it."""

    url: str
    token: str = field(repr=False)
    login: str


class Forge(Protocol):
    """The OneDev calls the broker makes."""

    def login(self) -> str: ...

    def project_id(self, path: str) -> int: ...

    def open_pr(self, body: dict[str, Any]) -> int: ...

    def pr_number(self, pr_id: int) -> int: ...

    def user_id(self) -> int: ...

    def pull(self, path: str, number: int) -> dict[str, Any]: ...


class Guest(Protocol):
    """A shell in the VM as the user `agent`."""

    def run(
        self, script: str, args: Sequence[str], stdin: bytes | None, timeout: int
    ) -> subprocess.CompletedProcess[bytes]: ...


# --- configuration -----------------------------------------------------------


def load_map(path: Path) -> dict[str, VmEntry]:
    """Read and validate the VM map; one VM per account, one account per VM."""
    try:
        raw = tomllib.loads(path.expanduser().read_text())
    except (OSError, tomllib.TOMLDecodeError) as err:
        raise BrokerError(EXIT_REFUSED, f"map {path}: {err}") from err
    vms = raw.get("vm")
    if set(raw) != {"vm"} or not isinstance(vms, dict) or not vms:
        raise BrokerError(EXIT_REFUSED, f"map {path}: expected only [vm.<name>]")
    entries = {name: _map_entry(path, name, body) for name, body in vms.items()}
    seen: dict[Path, str] = {}
    for entry in entries.values():
        key = entry.onedev_env.resolve()
        if key in seen:
            raise BrokerError(
                EXIT_REFUSED,
                f"map {path}: VMs {seen[key]} and {entry.name} share {key}",
            )
        seen[key] = entry.name
    return entries


def _map_entry(path: Path, name: str, body: object) -> VmEntry:
    """Validate one [vm.<name>] table."""
    if not VM_NAME_RE.fullmatch(name) or not isinstance(body, dict):
        raise BrokerError(EXIT_REFUSED, f"map {path}: bad entry vm.{name}")
    unknown = set(body) - MAP_KEYS
    if unknown or set(body) != MAP_KEYS:
        raise BrokerError(
            EXIT_REFUSED,
            f"map {path}: vm.{name} needs exactly {sorted(MAP_KEYS)}",
        )
    may = body["may"]
    if not isinstance(may, list) or not set(may) <= KNOWN_KINDS:
        raise BrokerError(EXIT_REFUSED, f"map {path}: vm.{name}.may is invalid")
    env = body["onedev_env"]
    if not isinstance(env, str) or not env:
        raise BrokerError(EXIT_REFUSED, f"map {path}: vm.{name}.onedev_env")
    return VmEntry(name, Path(env).expanduser(), frozenset(may))


def read_profile(path: Path) -> Profile:
    """Parse (never source) an agent env file, as `od_env_value` does."""
    try:
        lines = path.read_text().splitlines()
    except OSError as err:
        raise BrokerError(EXIT_REFUSED, f"profile {path}: {err}") from err
    values: dict[str, str] = {}
    for line in lines:
        match = re.match(r"\s*(?:export\s+)?([A-Z_]+)=(.*)$", line)
        if match:
            values[match[1]] = _unquote(match[2].rstrip())
    wanted = ("ONEDEV_SERVER_URL", "ONEDEV_ACCESS_TOKEN", "ONEDEV_LOGIN")
    missing = [key for key in wanted if not values.get(key)]
    if missing:
        raise BrokerError(EXIT_REFUSED, f"profile {path} has no {missing[0]}")
    return Profile(
        values["ONEDEV_SERVER_URL"].rstrip("/"),
        values["ONEDEV_ACCESS_TOKEN"],
        values["ONEDEV_LOGIN"],
    )


def _unquote(value: str) -> str:
    """Drop one pair of surrounding quotes."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


# --- OneDev ------------------------------------------------------------------


class OneDev:
    """The REST calls of the broker; the token never leaves the header."""

    def __init__(self, profile: Profile) -> None:
        self.profile = profile

    def _call(self, method: str, path: str, body: object = None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(
            f"{self.profile.url}/~api{path}",
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.profile.token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                text = response.read().decode()
        except OSError as err:
            raise BrokerError(EXIT_FAILED, f"OneDev {method} {path}: {err}") from err
        return json.loads(text) if text.strip() else None

    def login(self) -> str:
        """Login of the token's account."""
        return str(self._call("GET", "/users/me")["name"])

    def project_id(self, path: str) -> int:
        """Id of the project with exactly this path."""
        query = urllib.parse.urlencode(
            {"query": f'"Path" is "{path}"', "offset": 0, "count": 2}
        )
        found = self._call("GET", f"/projects?{query}")
        if not isinstance(found, list) or len(found) != 1:
            raise BrokerError(EXIT_FAILED, f"OneDev project {path} not found")
        return int(found[0]["id"])

    def open_pr(self, body: dict[str, Any]) -> int:
        """Open a pull request; returns its id."""
        return int(self._call("POST", "/pulls", body))

    def pr_number(self, pr_id: int) -> int:
        """Number of the pull request with this id."""
        return int(self._call("GET", f"/pulls/{pr_id}")["number"])

    def user_id(self) -> int:
        """Id of the token's account."""
        return int(self._call("GET", "/users/me")["id"])

    def pull(self, path: str, number: int) -> dict[str, Any]:
        """The pull request `number` of project `path`; exactly one must match."""
        query = urllib.parse.urlencode({
            "query": f'"Target Project" is "{path}" and "Number" is "{number}"',
            "offset": 0, "count": 2,
        })  # fmt: skip
        found = self._call("GET", f"/pulls?{query}")
        if not isinstance(found, list) or len(found) != 1:
            raise BrokerError(EXIT_FAILED, f"OneDev pull request {number} not found")
        return dict(found[0])


# --- the VM ------------------------------------------------------------------


class LimaGuest:
    """`limactl shell <vm>` as the guest user `agent`; the VM name is the caller."""

    def __init__(self, vm: str) -> None:
        self.vm = vm

    def run(
        self, script: str, args: Sequence[str], stdin: bytes | None, timeout: int
    ) -> subprocess.CompletedProcess[bytes]:
        """Run `sh -c script` in the guest with positional arguments."""
        command = [
            *LIMACTL, "shell", "--workdir", "/", self.vm,
            "sudo", "-u", "agent", "-H", "sh", "-c", script, "broker", *args,
        ]  # fmt: skip
        return run_capped(command, stdin or b"", timeout, MAX_BUNDLE_BYTES)


def run_capped(
    command: Sequence[str], stdin: bytes, timeout: int, limit: int
) -> subprocess.CompletedProcess[bytes]:
    """Run a command, reading at most `limit` bytes of stdout and of stderr.

    The guest is untrusted: an output over the limit or a timeout ends the call
    with a refusal, even when the command itself cannot be killed. `limactl` runs
    through sudo, and the owner may not signal root's sudo process (EPERM); such a
    child is left behind and ends with its VM.
    """
    # A session of its own: `limactl shell` runs ssh as a child that keeps
    # the pipes open, so the whole group is killed, not the parent alone.
    proc = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    assert proc.stdin and proc.stdout and proc.stderr
    deadline = time.monotonic() + timeout
    chunks: dict[str, bytes] = {}
    over: list[str] = []
    ended = threading.Semaphore(0)

    def feed(stream: IO[bytes]) -> None:
        try:
            stream.write(stdin)
            stream.close()
        except BrokenPipeError:
            pass

    def drain(name: str, stream: IO[bytes]) -> None:
        data = bytearray()
        while block := stream.read1(65536):  # type: ignore[attr-defined]
            if len(data) + len(block) > limit:
                over.append(name)
                break
            data += block
        chunks[name] = bytes(data)
        stream.close()  # a flooding writer gets SIGPIPE
        ended.release()

    # Daemons: a pipe held open by a child that cannot be killed blocks nobody.
    for target, args in (
        (feed, (proc.stdin,)),
        (drain, ("out", proc.stdout)),
        (drain, ("err", proc.stderr)),
    ):
        threading.Thread(target=target, args=args, daemon=True).start()
    timed_out = False
    for _ in range(2):
        if not ended.acquire(timeout=max(0.0, deadline - time.monotonic())):
            timed_out = True
        if timed_out or over:
            break
    if not over and not timed_out:
        try:
            proc.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            timed_out = True
    if over or timed_out:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    if over:
        raise BrokerError(EXIT_REFUSED, f"guest output over {limit} bytes: {over}")
    if timed_out:
        raise BrokerError(EXIT_FAILED, f"guest command timed out after {timeout} s")
    return subprocess.CompletedProcess(
        list(command), proc.returncode, chunks.get("out", b""), chunks.get("err", b"")
    )


def vm_running(vm: str) -> bool:
    """Whether Lima reports the VM as running."""
    out = subprocess.run(
        [*LIMACTL, "list", "--json", vm], capture_output=True, text=True, check=False
    )
    if out.returncode != 0 or not out.stdout.strip():
        return False
    return json.loads(out.stdout.splitlines()[0]).get("status") == "Running"


def host_filter_active() -> bool:
    """Whether the host pf anchor that keeps the VMs off the LAN is loaded."""
    out = subprocess.run(list(HOST_FILTER_STATUS), capture_output=True, check=False)
    return out.returncode == 0


def guest_root_locked(vm: str) -> bool:
    """Whether the guest user of `limactl shell` can become `agent` and not root."""
    script = "sudo -n -u agent true && ! sudo -n true 2>/dev/null && echo locked"
    command = [*LIMACTL, "shell", "--workdir", "/", vm, "sh", "-c", script]
    try:
        out = run_capped(command, b"", 60, 4096)
    except BrokerError:
        return False
    return out.returncode == 0 and out.stdout.strip() == b"locked"


GUEST_PREPARE = r"""
set -eu
id="$1"; base="$2"; base_sha="$3"; branch="$4"; login="$5"
umask 077
mkdir -p "$HOME/work"
ws="$HOME/work/$id"
[ ! -e "$ws" ]
cat > "$ws.bundle"
git init -q "$ws"
git -C "$ws" fetch -q "$ws.bundle" "refs/heads/$base:refs/remotes/base/$base"
rm -f "$ws.bundle"
git -C "$ws" checkout -q -b "$branch" "$base_sha"
git -C "$ws" config user.name "$login"
git -C "$ws" config user.email "$login@agents.invalid"
"""

GUEST_AGENT = r"""
set -eu
cd "$HOME/work/$1"
PATH="$HOME/.local/bin:$PATH" claude -p --output-format json \
    --permission-mode acceptEdits --setting-sources user --allowedTools "$2"
"""

SANDBOX_DIR = DEVTOOLS / "scripts/agentvm/sandbox"
SANDBOX_FILES = ("sandbox-run", "sandbox-deps", "Containerfile")
SANDBOX_TIMEOUT_S = 1300  # sandbox-run: up to 600 s for the lock, 600 s to run
SANDBOX_FAILED = 125  # sandbox-run: the sandbox itself did not work

GUEST_SANDBOX_FILES = r"""
set -eu
test -s /usr/local/share/df-sandbox/image-id
cat "$(command -v sandbox-run)"; printf '\0'
cat "$(command -v sandbox-deps)"; printf '\0'
cat /usr/local/share/df-sandbox/Containerfile
"""

GUEST_DEPS = r"""
set -eu
exec sandbox-deps "$@"
"""

# The author's own runs first, then the broker's run on the returned head.
GUEST_AUTHOR_RUNS = r"""
set -eu
f="$HOME/work/$1.sandbox.jsonl"
[ ! -f "$f" ] || tail -n 50 "$f"
"""

GUEST_TESTS = r"""
set -eu
cd "$HOME/work/$1"
# After GUEST_COLLECT: its settings and index, so this is exactly the head.
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_NO_REPLACE_OBJECTS=1
git reset -q --hard
git clean -ffdxq
[ -f uv.lock ] || exit 77
shift
exec sandbox-run "$@"
"""

GUEST_COLLECT = r"""
set -eu
id="$1"; branch="$2"; base_sha="$3"
ws="$HOME/work/$id"
# git runs programs named in settings (hooks, filters, fsmonitor), and index
# flags and excludes can hide a change. So before the first git call here, all
# that the agent could have prepared is replaced: only objects and refs stay.
if [ -L "$ws" ] || [ -L "$ws/.git" ] || [ ! -d "$ws/.git" ] \
        || [ -e "$ws/.git/commondir" ]; then
    echo "not a plain repository" >&2; exit 13
fi
rm -rf "$ws/.git/config" "$ws/.git/config.worktree" "$ws/.git/hooks" \
    "$ws/.git/info" "$ws/.git/index"
printf '[core]\n\trepositoryformatversion = 0\n\tbare = false\n' > "$ws/.git/config"
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_NO_REPLACE_OBJECTS=1
git() { command git --git-dir="$ws/.git" --work-tree="$ws" "$@"; }
[ "$(git -C "$ws" symbolic-ref --short HEAD)" = "$branch" ] || {
    echo "HEAD is not on $branch" >&2; exit 10; }
git -C "$ws" read-tree HEAD
# A nested repository has settings of its own, and git would run in it.
if git -C "$ws" ls-files --stage | grep -q '^160000 '; then
    echo "submodules are not allowed" >&2; exit 14
fi
status() {
    git -C "$ws" status --porcelain --untracked-files=all --ignore-submodules=all
}
[ -z "$(status)" ] || {
    status >&2; echo "work tree not clean" >&2; exit 11; }
[ "$(git -C "$ws" rev-list --count "$base_sha..$branch")" -gt 0 ] || {
    echo "no commit on $branch" >&2; exit 12; }
git -C "$ws" bundle create -q "$ws.out.bundle" "refs/heads/$branch" "^$base_sha"
cat "$ws.out.bundle"
rm -f "$ws.out.bundle"
"""

GUEST_PUT = r"""
set -eu
umask 077
mkdir -p "$HOME/work/$1"
case "$2" in devtools.bundle|repo.bundle|facts.json) ;; *) exit 9 ;; esac
cat > "$HOME/work/$1/$2"
"""

GUEST_REVIEW = r"""
set -eu
id="$1"; repo="$2"; pr="$3"; base="$4"
shift 4
ws="$HOME/work/$id"
git clone -q -b master "$ws/devtools.bundle" "$ws/devtools"
mkdir -p "$ws/fleet"
git clone -q -b "$base" "$ws/repo.bundle" "$ws/fleet/$repo"
rc=0
env FLEET_ROOT="$ws/fleet" REVIEW_OFFLINE_FACTS="$ws/facts.json" \
    REVIEW_BUDGET_DIR="$ws/budget" XDG_CONFIG_HOME="$ws/config" \
    XDG_STATE_HOME="$ws/state" PATH="/usr/local/bin:/usr/bin:/bin" \
    sh "$ws/devtools/review-pr.sh" "$repo" "$pr" --dry-run \
    --write-verdict "$ws/verdict.txt" --harness codex "$@" >&2 || rc=$?
case "$rc" in 0|1) ;; *) exit "$rc" ;; esac
cat "$ws/verdict.txt"
"""

GUEST_CLEANUP = r"""
set -eu
rm -rf "$HOME/work/$1" "$HOME/work/$1.bundle" "$HOME/work/$1.out.bundle"
rm -f "$HOME/work/$1.sandbox.jsonl"
if command -v podman > /dev/null; then
    # As in sandbox-run: no podman setting of the agent.
    empty=/usr/local/share/df-sandbox/home
    env -i PATH=/usr/local/bin:/usr/bin:/bin HOME="$empty" \
        XDG_CONFIG_HOME="$empty/.config" XDG_DATA_HOME="$HOME/.local/share" \
        XDG_RUNTIME_DIR="/run/user/$(id -u)" \
        podman volume rm -f "df-deps-$1" > /dev/null 2>&1 || true
fi
"""


# --- host git ----------------------------------------------------------------


def git(repo: Path, *args: str, token: str = "") -> str:
    """git in the fleet clone; with a token, in the environment of this call."""
    env = dict(os.environ)
    if token:
        env.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="http.extraHeader",
            GIT_CONFIG_VALUE_0=f"Authorization: Bearer {token}",
            GIT_TERMINAL_PROMPT="0",
        )
    out = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if out.returncode != 0:
        raise BrokerError(
            EXIT_FAILED, f"git {args[0]} failed: {out.stderr.strip()[-400:]}"
        )
    return out.stdout


def project_path(repo: Path, profile: Profile) -> str:
    """OneDev project path of the clone; its origin must be on the profile's server."""
    origin = git(repo, "config", "--get", "remote.origin.url").strip()
    prefix = profile.url + "/"
    if not origin.startswith(prefix):
        raise BrokerError(
            EXIT_REFUSED, f"origin {origin} is not a project of {profile.url}"
        )
    path = origin[len(prefix) :].removesuffix(".git").strip("/")
    if not re.fullmatch(r"[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*", path):
        raise BrokerError(EXIT_REFUSED, f"cannot parse a project from {origin}")
    return path


def accept_bundle(
    repo: Path, bundle: Path, branch: str, base_sha: str, task_id: str
) -> str:
    """Check the guest's bundle (§7) and fetch it; returns the branch head sha."""
    if bundle.stat().st_size > MAX_BUNDLE_BYTES:
        raise BrokerError(EXIT_REFUSED, "returned bundle is over the size limit")
    git(repo, "bundle", "verify", "-q", str(bundle))
    heads = git(repo, "bundle", "list-heads", str(bundle)).split("\n")
    heads = [line for line in heads if line]
    if len(heads) != 1 or heads[0].split(" ", 1)[-1] != f"refs/heads/{branch}":
        raise BrokerError(
            EXIT_REFUSED, f"bundle must carry only refs/heads/{branch}: {heads}"
        )
    head = heads[0].split(" ", 1)[0]
    if not SHA_RE.fullmatch(head):
        raise BrokerError(EXIT_REFUSED, f"bad head in bundle: {head}")
    ref = f"refs/broker/{task_id}"
    git(repo, "fetch", "-q", "--no-tags", str(bundle), f"+refs/heads/{branch}:{ref}")
    if git(repo, "rev-parse", ref).strip() != head:
        raise BrokerError(EXIT_REFUSED, "fetched head differs from the bundle")
    ancestor = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", base_sha, head],
        check=False,
    )
    if ancestor.returncode != 0:
        raise BrokerError(EXIT_REFUSED, "the branch does not descend from the base")
    count = int(git(repo, "rev-list", "--count", f"{base_sha}..{head}"))
    if not 0 < count <= MAX_COMMITS:
        raise BrokerError(EXIT_REFUSED, f"{count} commits; expected 1..{MAX_COMMITS}")
    return head


# --- the task ----------------------------------------------------------------


@dataclass
class Task:
    """One run-task request, as the operator gave it."""

    vm: str
    repo: str
    title: str
    text: str
    base: str = "master"


@dataclass
class Broker:
    """The run-task workflow with its collaborators injectable for tests."""

    vms: dict[str, VmEntry]
    fleet_root: Path
    log_path: Path
    forge_for: Callable[[Profile], Forge] = OneDev
    guest_for: Callable[[str], Guest] = LimaGuest
    keep_workspace: bool = False
    agent_timeout: int = AGENT_TIMEOUT_S
    now: Callable[[], float] = time.time

    def log(self, task_id: str, step: str, **fields: object) -> None:
        """Append one record to the host log."""
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now()))
        record = {"at": stamp, "task": task_id, "step": step, **fields}
        with self.log_path.open("a") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def run(self, task: Task) -> tuple[str, int]:
        """Run one task end to end; returns (task id, pull request number)."""
        entry, profile, repo = self._admit(task)
        task_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self.now()))
        task_id += "-" + secrets.token_hex(3)
        branch = f"agent/{task_id}"
        self.log(task_id, "admitted", vm=entry.name, repo=task.repo,
                 account=profile.login, title=task.title)  # fmt: skip
        try:
            number = self._run(task, task_id, branch, profile, repo)
        except BrokerError as err:
            self.log(task_id, "refused", code=err.code, reason=str(err))
            raise
        self.log(task_id, "done", pr=number, branch=branch)
        return task_id, number

    def rework(self, task: Task, number: int) -> tuple[str, str]:
        """Continue the VM's own open pull request `number`; returns (task id, head).

        The guest gets a bundle of the pull request's branch at its head instead
        of the base, works on that branch, and the broker takes back only commits
        on top of that head and pushes them as a fast-forward of the same branch.
        The pull request must be open, on an `agent/...` branch, and submitted
        by the VM's own account. No new pull request is opened.
        """
        entry, profile, repo = self._admit(task)
        task_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self.now()))
        task_id += "-" + secrets.token_hex(3)
        self.log(task_id, "rework-admitted", vm=entry.name, repo=task.repo,
                 account=profile.login, pr=number)  # fmt: skip
        try:
            head = self._rework(task, task_id, number, profile, repo)
        except BrokerError as err:
            self.log(task_id, "refused", code=err.code, reason=str(err))
            raise
        self.log(task_id, "done", pr=number, head=head)
        return task_id, head

    def _rework(
        self, task: Task, task_id: str, number: int, profile: Profile, repo: Path
    ) -> str:
        forge = self.forge_for(profile)
        pull = forge.pull(project_path(repo, profile), number)
        branch = str(pull.get("sourceBranch", ""))
        if pull.get("status") != "OPEN":
            raise BrokerError(EXIT_REFUSED, f"pull request {number} is not open")
        if not BRANCH_RE.fullmatch(branch):
            raise BrokerError(EXIT_REFUSED, f"{branch!r} is not an agent branch")
        if pull.get("targetBranch") != task.base:
            raise BrokerError(
                EXIT_REFUSED, f"pull request {number} is not on {task.base}"
            )
        if pull.get("submitterId") != forge.user_id():
            raise BrokerError(
                EXIT_REFUSED, f"pull request {number} was submitted by another account"
            )
        git(repo, "fetch", "-q", "--no-tags", "origin",
            f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
            f"+refs/heads/{task.base}:refs/remotes/origin/{task.base}",
            token=profile.token)  # fmt: skip
        old = git(repo, "rev-parse", f"refs/remotes/origin/{branch}").strip()
        on_branch = Task(task.vm, task.repo, task.title, task.text, base=branch)
        guest = self.guest_for(task.vm)
        with tempfile.TemporaryDirectory(prefix="broker-") as tmp:
            out_bundle = Path(tmp) / "out.bundle"
            self._prepare(guest, repo, on_branch, task_id, branch, old, profile, tmp)
            try:
                self._deps(guest, repo, task_id, task.base)
                self._agent(guest, task, task_id, branch)
                out_bundle.write_bytes(self._collect(guest, task_id, branch, old))
                self._tests(guest, task_id, task.repo)
            finally:
                if not self.keep_workspace:
                    guest.run(GUEST_CLEANUP, [task_id], None, 120)
            head = accept_bundle(repo, out_bundle, branch, old, task_id)
        if _tree(repo, head) == _tree(repo, old):
            # Empty commits or commit + revert: nothing for a targeted review
            # to read, so a fix round that changed nothing is not pushed.
            raise BrokerError(
                EXIT_NOTHING, f"the fix round left the tree of {branch} unchanged"
            )
        self.log(task_id, "accepted", head=head, base=old)
        # A plain push: the remote refuses anything but a fast-forward of `old`.
        git(repo, "push", "-q", "origin", f"{head}:refs/heads/{branch}",
            token=profile.token)  # fmt: skip
        self.log(task_id, "pushed", branch=branch, head=head)
        return head

    def review(
        self,
        vm: str,
        repo_name: str,
        pr: int,
        include_prose: bool = False,
        targeted: bool = False,
        verdict_out: Path | None = None,
    ) -> int:
        """Review a OneDev pull request in the VM; publish the verdict on the host.

        The model half runs in the guest (`review-pr.sh --dry-run
        --write-verdict` over the offline forge); the host publishes it as
        the VM's account with `review-pr.sh --publish-only`, which re-checks
        head and fingerprint, the paid-round barrier and that the account
        did not submit the pull request. A prose-only pull request needs no
        model: the host publishes its scope attestation directly, unless
        `include_prose` asks for a model review anyway. `targeted` reviews
        only the commits after the last verdict (`review-pr.sh --targeted`);
        `verdict_out` receives the verdict text of a model review. Returns
        review-pr.sh's exit code.
        """
        entry = self.vms.get(vm)
        if entry is None or "publish_review" not in entry.may:
            raise BrokerError(EXIT_REFUSED, f"VM {vm} may not publish reviews")
        if not REPO_RE.fullmatch(repo_name) or pr <= 0:
            raise BrokerError(EXIT_REFUSED, "bad repository name or PR number")
        repo = self.fleet_root / repo_name
        if not (repo / ".git").exists():
            raise BrokerError(EXIT_REFUSED, f"{repo_name} is not in the fleet")
        task_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self.now()))
        task_id += "-" + secrets.token_hex(3)
        env = {**os.environ, "REVIEW_ONEDEV_ENV": str(entry.onedev_env),
               "FLEET_ROOT": str(self.fleet_root)}  # fmt: skip
        facts_raw = _host(
            [str(DEVTOOLS / "scripts/forge/onedev-review-facts.sh"), repo_name,
             str(pr)], env, "read the pull request")  # fmt: skip
        facts = json.loads(facts_raw)
        sync_checkout(repo, str(facts["base"]))
        self.log(task_id, "review-admitted", vm=vm, repo=repo_name, pr=pr,
                 account=facts["login"], head=facts["head"])  # fmt: skip
        review_pr = ["sh", str(DEVTOOLS / "review-pr.sh"), repo_name, str(pr)]
        extra = ["--include-prose"] if include_prose else []
        extra += ["--targeted"] if targeted else []
        if not include_prose:
            scope = _host([*review_pr, "--print-scope"], env, "classify the PR")
            if scope.strip() == "prose":
                # --publish-only with no verdict file: a prose-only head gets
                # its scope attestation; if a push made it code meanwhile,
                # review-pr.sh refuses (2) instead of calling the model here.
                with tempfile.TemporaryDirectory(prefix="broker-") as tmp:
                    done = subprocess.run(
                        [*review_pr, "--publish-only", f"{tmp}/none",
                         "--harness", "codex"],
                        env=env, capture_output=True, text=True, check=False,
                    )  # fmt: skip
                sys.stderr.write(done.stderr)
                sys.stdout.write(done.stdout)
                self.log(task_id, "scope-attested", code=done.returncode)
                return done.returncode
        try:
            verdict = self._model_half(vm, repo, task_id, facts, facts_raw, extra)
        except BrokerError as err:
            self.log(task_id, "refused", code=err.code, reason=str(err))
            raise
        if verdict_out is not None:
            verdict_out.write_bytes(verdict)
        with tempfile.TemporaryDirectory(prefix="broker-") as tmp:
            path = Path(tmp) / "verdict.txt"
            path.write_bytes(verdict)
            done = subprocess.run(
                [*review_pr, "--publish-only", str(path), "--harness", "codex",
                 *extra],
                env=env, capture_output=True, text=True, check=False,
            )  # fmt: skip
        sys.stderr.write(done.stderr)
        sys.stdout.write(done.stdout)
        self.log(task_id, "review-published", code=done.returncode)
        return done.returncode

    def _model_half(
        self,
        vm: str,
        repo: Path,
        task_id: str,
        facts: dict[str, Any],
        raw: str,
        extra: list[str],
    ) -> bytes:
        """Run the model half in the guest; returns the verdict file."""
        guest = self.guest_for(vm)
        trusted = git(DEVTOOLS, "rev-parse", "HEAD").strip()
        if git(DEVTOOLS, "status", "--porcelain", "--untracked-files=no").strip():
            raise BrokerError(EXIT_REFUSED, "devtools has uncommitted changes")
        base_sha = git(repo, "rev-parse", f"refs/remotes/origin/{facts['base']}")
        refs = {
            f"refs/heads/{facts['base']}": base_sha.strip(),
            str(facts["head_ref"]): str(facts["head"]),
        }
        with tempfile.TemporaryDirectory(prefix="broker-") as tmp:
            files = {
                "devtools.bundle": _bundle_of(
                    DEVTOOLS, {"refs/heads/master": trusted}, Path(tmp), "devtools"
                ).read_bytes(),
                "repo.bundle": _bundle_of(repo, refs, Path(tmp), "repo").read_bytes(),
                "facts.json": raw.encode(),
            }
        try:
            for name, data in files.items():
                _check_guest(guest.run(GUEST_PUT, [task_id, name], data, 300),
                             f"hand over {name}")  # fmt: skip
            started = self.now()
            done = guest.run(
                GUEST_REVIEW,
                [task_id, repo.name, str(facts["pr"]), str(facts["base"]), *extra],
                None,
                self.agent_timeout,
            )
            self.log(task_id, "model-half", code=done.returncode,
                     seconds=round(self.now() - started))  # fmt: skip
            _check_guest(done, "run the model half of the review")
        finally:
            if not self.keep_workspace:
                guest.run(GUEST_CLEANUP, [task_id], None, 120)
        return done.stdout

    def _admit(self, task: Task) -> tuple[VmEntry, Profile, Path]:
        """Every check that needs no VM and no forge write."""
        entry = self.vms.get(task.vm)
        if entry is None:
            raise BrokerError(EXIT_REFUSED, f"VM {task.vm} is not in the map")
        missing = {"push", "open_pr"} - entry.may
        if missing:
            raise BrokerError(EXIT_REFUSED, f"VM {task.vm} may not {sorted(missing)}")
        if not REPO_RE.fullmatch(task.repo):
            raise BrokerError(EXIT_REFUSED, f"bad repository name {task.repo}")
        repo = self.fleet_root / task.repo
        if not (repo / ".git").exists():
            raise BrokerError(EXIT_REFUSED, f"{task.repo} is not in the fleet")
        if not task.text.strip() or len(task.text.encode()) > MAX_TASK_BYTES:
            raise BrokerError(EXIT_REFUSED, "task text is empty or too large")
        if not task.title.strip() or len(task.title) > 200 or "\n" in task.title:
            raise BrokerError(EXIT_REFUSED, "title must be one line of 1..200 chars")
        profile = read_profile(entry.onedev_env)
        actual = self.forge_for(profile).login()
        if actual != profile.login:
            raise BrokerError(
                EXIT_REFUSED,
                f"token of {entry.onedev_env} is {actual}, not {profile.login}",
            )
        return entry, profile, repo

    def _run(
        self, task: Task, task_id: str, branch: str, profile: Profile, repo: Path
    ) -> int:
        forge = self.forge_for(profile)
        path = project_path(repo, profile)
        git(repo, "fetch", "-q", "--no-tags", "origin",
            f"+refs/heads/{task.base}:refs/remotes/origin/{task.base}",
            token=profile.token)  # fmt: skip
        base_sha = git(repo, "rev-parse", f"refs/remotes/origin/{task.base}").strip()
        guest = self.guest_for(task.vm)
        with tempfile.TemporaryDirectory(prefix="broker-") as tmp:
            out_bundle = Path(tmp) / "out.bundle"
            self._prepare(guest, repo, task, task_id, branch, base_sha, profile, tmp)
            try:
                self._deps(guest, repo, task_id, task.base)
                self._agent(guest, task, task_id, branch)
                out_bundle.write_bytes(self._collect(guest, task_id, branch, base_sha))
                self._tests(guest, task_id, task.repo)
            finally:
                if not self.keep_workspace:
                    guest.run(GUEST_CLEANUP, [task_id], None, 120)
            head = accept_bundle(repo, out_bundle, branch, base_sha, task_id)
        self.log(task_id, "accepted", head=head, base=base_sha)
        git(repo, "push", "-q", "origin", f"{head}:refs/heads/{branch}",
            token=profile.token)  # fmt: skip
        self.log(task_id, "pushed", branch=branch, head=head)
        return self._open_pr(forge, path, task, task_id, branch, base_sha, head)

    def _prepare(
        self,
        guest: Guest,
        repo: Path,
        task: Task,
        task_id: str,
        branch: str,
        base_sha: str,
        profile: Profile,
        tmp: str,
    ) -> None:
        """Hand the guest a bundle of the base branch and a fresh workspace."""
        _check_sandbox(guest, task.vm)
        clean = _bundle_with_branch(repo, base_sha, task.base, Path(tmp))
        done = guest.run(
            GUEST_PREPARE,
            [task_id, task.base, base_sha, branch, profile.login],
            clean.read_bytes(),
            300,
        )
        _check_guest(done, "prepare the workspace")
        self.log(task_id, "prepared", base=base_sha)

    def _deps(self, guest: Guest, repo: Path, task_id: str, base: str) -> None:
        """Fetch the dependencies of `origin/<base>` for the sandbox.

        This is the one container with a network, so it gets the merged base,
        also in a fix round: never the tree of the agent's branch.
        """
        started = self.now()
        ref = f"refs/remotes/origin/{base}"
        tree = subprocess.run(
            ["git", "-C", str(repo), "archive", "--format=tar", ref],
            capture_output=True, check=True,
        ).stdout  # fmt: skip
        linter = REPO_LINTERS.get(repo.name)
        args = [task_id, linter] if linter else [task_id]
        done = guest.run(GUEST_DEPS, args, tree, 700)
        self.log(task_id, "sandbox-deps", code=done.returncode,
                 seconds=round(self.now() - started))  # fmt: skip
        if done.returncode != 0:
            raise BrokerError(
                EXIT_FAILED,
                f"dependencies not fetched: {done.stdout.decode()[-400:]}",
            )

    def _tests(self, guest: Guest, task_id: str, repo: str) -> None:
        """Log what the author ran, then run the suite on the returned head.

        The work tree is clean here (`_collect`), so it is that head. A red
        suite does not stop the pull request: the required build does. The
        author's own records come from a file it could write, the broker's run
        does not depend on them.
        """
        runs = guest.run(GUEST_AUTHOR_RUNS, [task_id], None, 60)
        self.log(task_id, "author-runs", runs=_author_runs(runs.stdout))
        started = self.now()
        done = guest.run(
            GUEST_TESTS, [task_id, *suite_command(repo)], None, SANDBOX_TIMEOUT_S
        )
        if done.returncode == 77:
            self.log(task_id, "tests", skipped="no uv.lock")
            return
        self.log(task_id, "tests", code=done.returncode,
                 sandbox_ok=done.returncode != SANDBOX_FAILED,
                 seconds=round(self.now() - started),
                 tail=done.stdout.decode(errors="replace")[-500:])  # fmt: skip

    def _agent(self, guest: Guest, task: Task, task_id: str, branch: str) -> None:
        """Run Claude Code in the guest on the task."""
        rules = PROMPT_RULES.format(
            branch=branch,
            title=task.title,
            suite=shlex.join(suite_command(task.repo)),
            lint=shlex.join(lint_command(task.repo)),
        )
        prompt = rules + task.text
        started = self.now()
        done = guest.run(
            GUEST_AGENT, [task_id, GUEST_TOOLS], prompt.encode(), self.agent_timeout
        )
        summary = _agent_summary(done.stdout)
        self.log(task_id, "agent", code=done.returncode,
                 seconds=round(self.now() - started), **summary)  # fmt: skip
        if done.returncode != 0:
            raise BrokerError(
                EXIT_FAILED,
                f"agent exited {done.returncode}: {done.stderr.decode()[-400:]}",
            )

    def _collect(self, guest: Guest, task_id: str, branch: str, base: str) -> bytes:
        """Take back the bundle of the agent's branch."""
        done = guest.run(GUEST_COLLECT, [task_id, branch, base], None, 300)
        if done.returncode in (10, 11, 12):
            raise BrokerError(EXIT_NOTHING, done.stderr.decode().strip()[-400:])
        _check_guest(done, "collect the branch")
        return done.stdout

    def _open_pr(
        self,
        forge: Forge,
        path: str,
        task: Task,
        task_id: str,
        branch: str,
        base_sha: str,
        head: str,
    ) -> int:
        """Open the pull request as the VM's account."""
        project = forge.project_id(path)
        description = (
            f"{task.text.strip()}\n\n---\n"
            f"Opened by the agent VM broker: VM `{task.vm}`, task `{task_id}`, "
            f"base `{base_sha[:12]}`, head `{head[:12]}`."
        )
        pr_id = forge.open_pr(
            {
                "targetProjectId": project,
                "sourceProjectId": project,
                "targetBranch": task.base,
                "sourceBranch": branch,
                "title": task.title,
                "description": description,
                "mergeStrategy": MERGE_STRATEGY,
                "reviewerIds": [],
                "assigneeIds": [],
            }
        )
        number = forge.pr_number(pr_id)
        self.log(task_id, "opened", pr=number, pr_id=pr_id)
        return number


def sync_checkout(repo: Path, base: str) -> None:
    """Bring the fleet clone's checkout to `origin/<base>` before a review.

    The host half of a review (`review-pr.sh`) reads the trusted kit, prompt
    and schema from the clone's working tree, while the guest reads them
    from the `origin/<base>` it is handed: a checkout behind the remote
    gives two fingerprints and the publication is refused. A clean checkout
    of `base` behind `origin/<base>` is fast-forwarded; any other state
    (another branch, local changes or commits) is refused, never reset.
    """
    remote = f"refs/remotes/origin/{base}"
    try:
        branch = git(repo, "symbolic-ref", "-q", "--short", "HEAD").strip()
    except BrokerError:
        branch = ""  # detached HEAD
    if branch != base:
        raise BrokerError(EXIT_REFUSED, f"{repo.name}: the checkout is not on {base}")
    if git(repo, "status", "--porcelain", "--untracked-files=no").strip():
        raise BrokerError(EXIT_REFUSED, f"{repo.name}: the checkout has changes")
    head = git(repo, "rev-parse", "HEAD").strip()
    target = git(repo, "rev-parse", remote).strip()
    if head == target:
        return
    try:
        git(repo, "merge-base", "--is-ancestor", head, target)
    except BrokerError as err:
        raise BrokerError(
            EXIT_REFUSED, f"{repo.name}: {base} has commits not on origin/{base}"
        ) from err
    git(repo, "merge", "-q", "--ff-only", target)


def _tree(repo: Path, commit: str) -> str:
    """Tree id of `commit`."""
    return git(repo, "rev-parse", f"{commit}^{{tree}}").strip()


def _bundle_with_branch(repo: Path, sha: str, base: str, tmp: Path) -> Path:
    """A bundle whose only ref is refs/heads/<base> at sha."""
    return _bundle_of(repo, {f"refs/heads/{base}": sha}, tmp, "base-only")


def _bundle_of(repo: Path, refs: dict[str, str], tmp: Path, name: str) -> Path:
    """A bundle of exactly these refs (ref -> sha), made in a scratch repo.

    The fleet clone's own refs (remotes, review refs) stay out of it.
    """
    scratch = tmp / f"{name}.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", str(scratch)], check=True, capture_output=True
    )
    specs = [f"{sha}:{ref}" for ref, sha in refs.items()]
    git(scratch, "fetch", "-q", "--no-tags", str(repo), *specs)
    bundle = tmp / f"{name}.bundle"
    git(scratch, "bundle", "create", "-q", str(bundle), *refs)
    return bundle


def _host(command: list[str], env: dict[str, str], what: str) -> str:
    """Run a host-side devtools script; its refusal becomes the broker's."""
    done = subprocess.run(command, env=env, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        code = EXIT_REFUSED if done.returncode == 2 else EXIT_FAILED
        raise BrokerError(code, f"could not {what}: {done.stderr.strip()[-400:]}")
    return done.stdout


def _check_guest(done: subprocess.CompletedProcess[bytes], what: str) -> None:
    """Turn a failed guest step into a failure with its stderr."""
    if done.returncode != 0:
        raise BrokerError(
            EXIT_FAILED,
            f"could not {what} in the VM (exit {done.returncode}): "
            f"{done.stderr.decode()[-400:]}",
        )


def _check_sandbox(guest: Guest, vm: str) -> None:
    """Refuse a VM whose sandbox is missing or is not the checkout's."""
    done = guest.run(GUEST_SANDBOX_FILES, [], None, 60)
    want = b"\0".join((SANDBOX_DIR / name).read_bytes() for name in SANDBOX_FILES)
    if done.returncode != 0 or done.stdout != want:
        raise BrokerError(
            EXIT_REFUSED,
            f"the test sandbox of {vm} is missing or outdated"
            f" (scripts/agentvm/install-sandbox.sh {vm})",
        )


def _author_runs(raw: bytes) -> list[dict[str, object]]:
    """The author's `sandbox-run` records: untrusted, so only known fields."""
    runs: list[dict[str, object]] = []
    for line in raw.decode(errors="replace").splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            keep = {k: record.get(k) for k in ("code", "seconds")}
            runs.append({**keep, "command": str(record.get("command", ""))[:200]})
    return runs


def _agent_summary(stdout: bytes) -> dict[str, object]:
    """The fields of Claude Code's JSON result worth keeping in the log."""
    try:
        result = json.loads(stdout.decode())
    except ValueError:
        return {"result": "unparsed output"}
    if not isinstance(result, dict):
        return {"result": "unparsed output"}
    keep = ("is_error", "num_turns", "total_cost_usd", "duration_ms")
    summary: dict[str, object] = {key: result.get(key) for key in keep}
    summary["result"] = str(result.get("result", ""))[:500]
    return summary


# --- CLI ---------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    args = _parse(argv)
    try:
        vms = load_map(args.map)
        if args.command == "check-map":
            for entry in vms.values():
                profile = read_profile(entry.onedev_env)
                print(f"{entry.name}: {profile.login} may {sorted(entry.may)}")
            return EXIT_OK
        if not host_filter_active():
            raise BrokerError(EXIT_REFUSED, "host network filter is not active")
        if not vm_running(args.vm):
            raise BrokerError(EXIT_REFUSED, f"VM {args.vm} is not running")
        if not guest_root_locked(args.vm):
            raise BrokerError(
                EXIT_REFUSED,
                f"guest root of {args.vm} is not locked"
                " (scripts/agentvm/guest-root.sh lock)",
            )
        broker = Broker(
            vms,
            args.fleet_root.expanduser(),
            args.log.expanduser(),
            keep_workspace=args.keep_workspace,
        )
        if args.command == "review":
            return broker.review(args.vm, args.repo, args.pr, args.include_prose,
                                 args.targeted, args.verdict_out)  # fmt: skip
        task = Task(args.vm, args.repo, args.title, args.task_file.read_text())
        if args.rework_pr is not None:
            task_id, head = broker.rework(task, args.rework_pr)
            print(f"task {task_id}: pull request #{args.rework_pr} updated"
                  f" on {args.repo} to {head}")  # fmt: skip
            return EXIT_OK
        task_id, number = broker.run(task)
    except BrokerError as err:
        print(f"agent_vm_broker: {err}", file=sys.stderr)
        return err.code
    print(f"task {task_id}: pull request #{number} opened on {args.repo}")
    return EXIT_OK


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--map", type=Path, default=DEFAULT_MAP)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check-map", help="validate the map and the env files")
    run = sub.add_parser("run-task", help="run one task in a VM, open a PR")
    run.add_argument("--vm", required=True)
    run.add_argument("--repo", required=True)
    run.add_argument("--task-file", type=Path, required=True)
    run.add_argument("--title", required=True)
    run.add_argument("--fleet-root", type=Path, default=DEFAULT_FLEET_ROOT)
    run.add_argument("--log", type=Path, default=DEFAULT_LOG)
    run.add_argument("--keep-workspace", action="store_true")
    run.add_argument(
        "--rework-pr", type=int, default=None,
        help="continue this open PR of the VM's own account instead of a new one",
    )  # fmt: skip
    review = sub.add_parser(
        "review", help="review a OneDev PR in a VM, publish from the host"
    )
    review.add_argument("--vm", required=True)
    review.add_argument("--repo", required=True)
    review.add_argument("--pr", type=int, required=True)
    review.add_argument("--fleet-root", type=Path, default=DEFAULT_FLEET_ROOT)
    review.add_argument("--log", type=Path, default=DEFAULT_LOG)
    review.add_argument("--keep-workspace", action="store_true")
    review.add_argument(
        "--include-prose",
        action="store_true",
        help="model review even if every changed path is prose",
    )
    review.add_argument(
        "--targeted", action="store_true",
        help="review only the commits after the last verdict (review-pr.sh)",
    )  # fmt: skip
    review.add_argument(
        "--verdict-out", type=Path, default=None,
        help="write the verdict text of a model review here",
    )  # fmt: skip
    return parser.parse_args(argv)


if __name__ == "__main__":
    sys.exit(main())
