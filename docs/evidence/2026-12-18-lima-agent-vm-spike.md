# Lima VM for an agent: isolation spike

Date: 2026-12-18. Machine: the owner's Mac (arm64, macOS 27.2.1).
Design that builds on it: `docs/superpowers/specs/2026-12-18-agent-vm-forge-broker-design.md`.

## Setup

- Lima 2.2.0 upgraded to 2.3.1 from `homebrew/core` (formula source
  `github.com/lima-vm/lima/archive/refs/tags/v2.3.1.tar.gz`).
- VM `claude-agent`, Ubuntu 26.04 cloud image, `vmType: vz`:

  ```yaml
  base: template:ubuntu-26.04
  vmType: vz
  plain: true
  cpus: 2
  memory: 4GiB
  disk: 20GiB
  mounts: []
  portForwards: []
  networkOpts:
    hostLoopback: false
  ```

- Guest egress filter `/etc/nftables.conf` (systemd `nftables` enabled):
  after `ct state established,related` and `lo`, allow DNS to the gateway
  192.168.5.2:53 only, then reject every destination in 0/8, 10/8,
  100.64/10, 127/8, 169.254/16, 172.16/12, 192.0.0/24, 192.168/16,
  198.18/15, 224/3, and IPv6 fc00::/7, fe80::/10, ::ffff:0:0/96.
- Unprivileged guest user `agent` (no sudo); Claude Code 2.1.352 installed
  for it with the official `claude.ai/install.sh`.

## Results

Probes are TCP connects from the guest (`/dev/tcp`, 5 s timeout) and `curl`.

| Check | Before nftables | After nftables, as `agent` | After VM restart |
|---|---|---|---|
| Host loopback service (127.0.0.1:18765) via 192.168.5.2 | blocked (hostLoopback) | blocked | blocked |
| OneDev 192.168.1.104:6610 | **open** | blocked | blocked |
| Huly 192.168.1.104:8087 | **open** | blocked | blocked |
| LAN router 192.168.1.1:80 | **open** | blocked | blocked |
| Host LAN IP 192.168.1.100:22 | n/a | blocked | blocked |
| Gateway 192.168.5.2:22 | n/a | blocked | blocked |
| api.anthropic.com (HTTPS) | 404 (reachable) | 404 | 404 |
| github.com (HTTPS) | 200 | 200 | 200 |
| DNS | ok | ok | ok |

The nftables reject counter rose (12 packets) during the probes, so the
blocks after the filter are the filter, not closed ports.

Files: no host filesystem is mounted (`--plain`); `/Users`, `/Volumes` do
not exist in the guest; the host's `~/.config/onedev` (present on the host)
has no counterpart in the guest. `agent` cannot read `/mnt/lima-cidata`
and `sudo` refuses it.

Claude Code: the owner logged in once interactively (subscription, browser
on the host, code pasted back). `claude -p` answered before and after
`limactl stop` / `limactl start` without a new login. The login is stored
as a plain file `~agent/.claude/.credentials.json` (mode 600, no keychain
on Linux). No OneDev, Huly or GitHub token was put in the guest.

## Limits of what this shows

- The LAN block is enforced inside the guest. The guest's `lima` user has
  passwordless sudo and could flush it; only `agent` is held by it.
- DNS to the host gateway stays open (a resolver and a possible exfil
  channel).
- How long the subscription login lasts without use, and whether its
  refresh works unattended for days, is not measured.
- `hostLoopback: false` does not cover a host service bound to all
  interfaces; that path is closed here only by the guest filter.
- During the test, macOS showed a firewall prompt for an ad-hoc `python3`
  listener on all interfaces; that listener was dropped from the test.

The VM is left stopped, not deleted.
