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

## After the root install

The owner ran `uninstall-host-filter.sh --restore-vms` and then `install-host-filter.sh`: both
VMs went to `~/.lima` and back, and the filter is active. A first attempt was refused because
the script took macOS's own processes of `_agentvm` (`cfprefsd`, `lsd`, `secd`) for running
VMs; that is fixed. Plain `limactl` as `_agentvm` is no longer granted.

`scripts/agentvm/prove-host-filter.sh`, one run per VM, guest nftables flushed as root:
`RESULT: PASS` on claude-agent and on codex-agent. TCP to the LAN, the Mac and Tailscale is
closed; ping to 192.168.1.1, 192.168.1.104, 192.168.1.100 and 1.1.1.1 is silent; github.com
is open; the Anthropic and OpenAI APIs answer 401 and chatgpt.com 200; guest root is locked
again at the end.

The broker's own calls (`host_filter_active`, `guest_root_locked`, `LimaGuest.run`) worked
against both VMs, with an answer from `claude -p` and from `codex exec`.

## Broker timeouts

`limactl` runs through sudo, and the owner may not signal root's sudo process. On claude-agent a
guest command past its timeout made `run_capped` raise in its timer thread and wait for ever.
After the fix the same check returned after 2.0 s (timeout) and 0.1 s (output over the limit).

## Not proven here

- `uninstall-host-filter.sh --delete-user` with real root.
- A whole bell card through both VMs after the change.
