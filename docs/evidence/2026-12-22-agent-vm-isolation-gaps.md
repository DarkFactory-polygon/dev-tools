# Agent VM isolation: ICMP, guest root, uninstall

Date: 2026-12-22. Machine: the owner's Mac (arm64, macOS 27.2), Lima 2.3.1. It works on the
three items left open in `docs/evidence/2026-12-18-agent-vm-host-filter.md`.
Runbook: `docs/runbooks/agent-vm-host-filter.md`.

## Before

Both VMs, guest nftables flushed as root, host pf anchor loaded:

| Ping from the guest | claude-agent | codex-agent |
|---|---|---|
| 192.168.1.1 (router) | 2 of 2 | 2 of 2 |
| 192.168.1.104 (OneDev/Huly) | 2 of 2 | 2 of 2 |
| 192.168.1.100 (the Mac) | 2 of 2 | 2 of 2 |
| 192.168.1.253 (no such host) | 0 of 2 | 0 of 2 |

The unused address does not answer, so the replies come from the LAN and not from Lima's
network stack. With the guest nftables loaded, `agent` cannot ping the router. `sudo -n -l` as
`lima` showed `(ALL) NOPASSWD: ALL` on both VMs.

## ICMP

gvisor-tap-vsock 0.9.1 forwards a guest's echo request through an unprivileged ICMP socket of
the hostagent (`pkg/services/forwarder/icmp_packet_unix.go`, destination port 0). Seatbelt
rules on `system-socket` had no effect on such a socket, and `(remote udp)` without a port
let it through. Allowing UDP only to ports 53, 123 and 443 denies it with `EPERM`.

Throwaway Ubuntu 26.04 VM with the same network settings, `limactl` under the profile, no guest
firewall: router, 192.168.1.104 and 1.1.1.1 all 0 of 2. The first web probes included
timeouts, so connections were compared side by side for 45 s:

| Where | Requests | Failed | Connect over 1 s | Slowest connect |
|---|---|---|---|---|
| VM under the profile | 36 | 0 | 2 | 3.19 s |
| claude-agent, no profile | 33 | 0 | 2 | 2.24 s |
| codex-agent, no profile | 36 | 0 | 1 | 4.17 s |
| the Mac | 39 | 0 | 2 | 2.18 s |

The slow connects are the network's: the Mac has them too.

## Guest root

`guest-root.sh lock` was run on both VMs. After a new boot, on each of them:

- `sudo -n id` and `sudo -n nft flush ruleset` as `lima` are refused; `sudo -u agent` works.
- github.com 200, api.anthropic.com 401, api.openai.com 401, chatgpt.com 200 as `agent`.
- `claude -p` answered on claude-agent; `codex exec` ran a command and answered on
  codex-agent.

On the throwaway VM `sudo -g root`, `sudo -u agent -g root` and `sudo -i` were refused as well.

## Uninstall

`tests/test_agentvm_scripts.py` runs the script on a copy of the layout with stubbed system
commands. It found that `--restore-vms --delete-user` deleted the disk of a VM it had not
restored, when `~/.lima` already had that name or the VM was not in `AGENTVM_VMS`. The script now
refuses to delete the user in that case. It also left the old `ssh.config` in a restored VM.

## Not proven here

- **The profile on claude-agent and codex-agent.** It needs the root install. The check is
  `scripts/agentvm/prove-host-filter.sh claude-agent codex-agent` after it.
- **Uninstall with real root.** pf, launchd and Directory Services are stubs in the test.
