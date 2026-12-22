"""The agent VM host scripts (scripts/agentvm), run in a sandbox directory.

install/uninstall need root and change launchd, pf and Directory Services. Here a copy
with its absolute paths moved under tmp_path runs with stubs of those commands first on
PATH, so the file handling is real and nothing outside tmp_path is touched.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts" / "agentvm"
VMS = ("claude-agent", "codex-agent")
WRAPPER = "/usr/local/libexec/darkfactory/agentvm-limactl"
STUBS = {
    "id": 'case "$*" in "-u _agentvm") echo 470;; *) echo 0;; esac',
    # $AGENTS: macOS's own processes of the user; $VM: a hostagent.
    "pgrep": 'case "$*" in *" -f "*) [ -e "$VM" ];; *) [ -e "$AGENTS" ];; esac',
    "pkill": 'rm -f "$AGENTS"',
    "chflags": "exit 0",  # macOS only; CI runs these tests on Linux
    "chmod": "exit 0",
    "launchctl": 'echo "launchctl $*" >> "$CALLS"',
    "pfctl": 'echo "pfctl $*" >> "$CALLS"',
    "dscl": (
        'echo "dscl $*" >> "$CALLS"; case "$*" in '
        '*NFSHomeDirectory*) echo "NFSHomeDirectory: $OWNER_HOME";; esac'
    ),
    "sudo": 'echo "sudo $*" >> "$CALLS"',
    "chown": "exit 0",
    "sleep": "exit 0",
    "install": (
        'for a in "$@"; do last=$a; done; case " $* " in *" -d "*) mkdir -p "$last";; esac'
    ),
}


class Host:
    """A fake Mac under tmp_path with both VMs installed for _agentvm."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.owner = root / "Users/owner"
        self.vm_home = root / "private/var/agentvm"
        self.calls = root / "calls"
        self.calls.touch()
        self.bin = root / "bin"
        self.bin.mkdir()
        for name, body in STUBS.items():
            stub = self.bin / name
            stub.write_text(f"#!/bin/sh\n{body}\n")
            stub.chmod(0o755)
        (self.owner / ".lima").mkdir(parents=True)
        for vm in VMS:
            home = self.vm_home / ".lima" / vm
            home.mkdir(parents=True)
            (home / "disk").write_text(f"disk of {vm}")
            (home / "lima.yaml").write_text("user:\n  name: lima\n")
            (home / "ssh.config").write_text("IdentityFile /private/var/agentvm/x\n")
        for path in self.installed():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("installed\n")

    def installed(self) -> list[Path]:
        """Every file install-host-filter.sh puts outside the VM home."""
        text = (SCRIPTS / "install-host-filter.sh").read_text()
        names = set(re.findall(r"/usr/local/(?:etc|libexec)/darkfactory/[\w.-]+", text))
        names |= {
            "/etc/sudoers.d/darkfactory-agentvm",
            "/Library/LaunchDaemons/com.darkfactory.agentvm-pf.plist",
        }
        return [self.root / name.lstrip("/") for name in sorted(names)]

    def uninstall(self, *args: str) -> subprocess.CompletedProcess[str]:
        """Run the uninstall script with its absolute paths under the root."""
        text = (SCRIPTS / "uninstall-host-filter.sh").read_text()
        text = re.sub(
            r"(?<![\w}.])/(?=(?:private/var|etc|Library|usr/local)/)",
            f"{self.root}/",
            text,
        )
        script = self.root / "uninstall.sh"
        script.write_text(text)
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "SUDO_USER": "owner",
            "OWNER_HOME": str(self.owner),
            "CALLS": str(self.calls),
            "AGENTS": str(self.root / "agents"),
            "VM": str(self.root / "vm"),
        }
        return subprocess.run(
            ["sh", str(script), *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


def test_uninstall_restores_the_vms_and_leaves_nothing(host: Host) -> None:
    done = host.uninstall("--restore-vms", "--delete-user")
    assert done.returncode == 0, done.stderr
    for vm in VMS:
        restored = host.owner / ".lima" / vm
        assert (restored / "disk").read_text() == f"disk of {vm}"
        assert not (restored / "ssh.config").exists()  # it names the old home
    assert [p for p in host.installed() if p.exists()] == []
    assert not host.vm_home.exists()
    calls = host.calls.read_text()
    assert "pfctl -q -a com.apple/250.DarkFactoryAgentVM -F all" in calls
    assert "dscl . -delete /Users/_agentvm" in calls


def test_macos_agents_of_the_user_are_not_running_vms(host: Host) -> None:
    """cfprefsd, lsd and secd outlive the VMs; live, uninstall refused over them."""
    (host.root / "agents").touch()
    done = host.uninstall("--restore-vms")
    assert done.returncode == 0, done.stderr
    assert not (host.root / "agents").exists()
    assert (host.owner / ".lima/claude-agent/disk").exists()


def test_a_running_vm_stops_uninstall_before_any_change(host: Host) -> None:
    (host.root / "vm").touch()
    (host.root / "agents").touch()
    done = host.uninstall("--restore-vms")
    assert done.returncode == 1
    assert "nothing changed" in done.stderr
    assert (host.root / "agents").exists()
    assert all(p.exists() for p in host.installed())


def test_uninstall_without_restore_keeps_the_vms(host: Host) -> None:
    done = host.uninstall()
    assert done.returncode == 0, done.stderr
    for vm in VMS:
        assert (host.vm_home / ".lima" / vm / "disk").exists()
    assert [p for p in host.installed() if p.exists()] == []


def test_delete_user_never_deletes_a_vm_that_was_not_restored(host: Host) -> None:
    """A name taken in ~/.lima leaves the VM behind; its disk must survive."""
    (host.owner / ".lima/claude-agent").mkdir()
    done = host.uninstall("--restore-vms", "--delete-user")
    assert (host.vm_home / ".lima/claude-agent/disk").exists()
    assert done.returncode != 0
    assert "dscl . -delete" not in host.calls.read_text()
    assert (host.owner / ".lima/codex-agent/disk").exists()


def test_delete_user_never_deletes_a_vm_it_was_not_told_about(host: Host) -> None:
    other = host.vm_home / ".lima/third-agent"
    other.mkdir()
    (other / "lima.yaml").write_text("plain: true\n")
    done = host.uninstall("--restore-vms", "--delete-user")
    assert (other / "lima.yaml").exists()
    assert done.returncode != 0


def test_a_link_planted_as_a_vm_deletes_nothing_behind_it(host: Host) -> None:
    """_agentvm owns the VM home, so root must not follow what lies there."""
    victim = host.root / "victim"
    victim.mkdir()
    for name in ("a.pid", "ssh.config"):
        (victim / name).write_text("keep")
    vm = host.vm_home / ".lima/claude-agent"
    vm.rename(host.root / "moved")
    vm.symlink_to(victim)
    done = host.uninstall("--restore-vms")
    assert done.returncode != 0
    assert sorted(p.name for p in victim.iterdir()) == ["a.pid", "ssh.config"]


def test_delete_user_needs_restore(host: Host) -> None:
    assert host.uninstall("--delete-user").returncode == 2
    assert all(p.exists() for p in host.installed())


def test_sudoers_allows_only_the_sandboxed_limactl() -> None:
    """A plain limactl grant would start a VM whose ICMP nothing stops."""
    rules = [
        line
        for line in (SCRIPTS / "sudoers.in").read_text().splitlines()
        if line and not line.startswith("#")
    ]
    assert f"@OWNER@ ALL=(_agentvm) NOPASSWD: {WRAPPER}" in rules
    assert not [r for r in rules if r.endswith("/bin/limactl")]


@pytest.mark.skipif(
    not Path("/usr/bin/sandbox-exec").exists(), reason="Seatbelt is macOS only"
)
def test_profile_denies_icmp_and_keeps_dns_and_tcp() -> None:
    """Sends to loopback: ICMP and odd UDP ports are denied, 53/udp and TCP are not."""
    probe = """
import socket
def denied(kind, proto, port, data):
    s = socket.socket(socket.AF_INET, kind, proto)
    s.settimeout(1)
    try:
        s.connect(("127.0.0.1", port)); s.send(data)
    except PermissionError:
        return True
    except OSError:
        pass
    return False
echo = bytes.fromhex("0800f7fd00010001")
srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen()
print(denied(socket.SOCK_DGRAM, 1, 0, echo), denied(socket.SOCK_DGRAM, 0, 9999, b"x"),
      denied(socket.SOCK_DGRAM, 0, 53, b"x"),
      denied(socket.SOCK_STREAM, 0, srv.getsockname()[1], b"x"))
"""
    command = ["/usr/bin/sandbox-exec", "-f", str(SCRIPTS / "agentvm.sb")]
    done = subprocess.run(
        [*command, "/usr/bin/python3", "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    if "sandbox_apply" in done.stderr:
        pytest.skip("already inside a sandbox")
    assert done.stdout.split() == ["True", "True", "False", "False"], done.stderr
