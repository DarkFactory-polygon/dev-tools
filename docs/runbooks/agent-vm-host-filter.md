# Agent VM host network filter

The agent VMs `claude-agent` and `codex-agent` must not reach the LAN (OneDev/Huly on
192.168.1.104, the router, other RFC1918/CGNAT ranges, Tailscale) or the Mac's own services.
The internet and the model APIs stay reachable. The filter lives on the Mac, so root inside a
guest cannot remove it. The guest nftables (in `/etc/nftables.conf`) stay as a second layer,
and nobody in the guest has root to flush them (see "Guest root").

Three controls make up the isolation:

| Control | Where | Stops |
|---|---|---|
| pf anchor on `user _agentvm` | Mac, root | TCP/UDP to the LAN, Tailscale and the Mac |
| Seatbelt profile `agentvm.sb` around `limactl` | Mac, root | ICMP to every address, UDP other than ports 53, 123, 443 |
| guest root lock (`guest-root.sh`) | `lima.yaml` on the Mac, applied at each boot | the guest user `lima` becoming root |

## Why the filter is a pf anchor matched on a user

Lima 2.3.1 runs these VMs (`vmType: vz`, no `networks:`) on its default user-mode network.
The guest has a single NIC, `eth0`, at 192.168.5.15 with gateway 192.168.5.2. The other end
is the gvisor network stack inside the `limactl hostagent` process. Each guest connection
becomes an ordinary socket of that process. On 2026-12-18, with the guest nftables flushed,
`lsof` showed
`limactl <pid> Andrei_Shtanakov TCP 192.168.1.100:56283->192.168.1.104:8087` and Huly
answered `200`. The Mac kernel therefore sees the owner's own process on `en0`, and no
bridge or VM interface carries the traffic.

How the options compare:

- **pf matched on address or interface** cannot tell the VM apart from the owner's own
  traffic, because both come from 192.168.1.100 on `en0`.
- **Lima `networkOpts`** has only `hostLoopback`. It is set to `false`, so the hostagent
  refuses guest traffic to the Mac's loopback. That is a host-side control, but it does not
  cover the LAN or the Mac's other addresses.
- **vzNAT or socket_vmnet** would add a second NIC that pf could filter on `bridge100`.
  Lima still attaches the user-mode `eth0`, though, so root in the guest can route around
  the filter.
- **pf `user`** matches the owner of the socket. The guest cannot change that. So the VMs
  run as a dedicated hidden user, `_agentvm` (uid 470). The anchor
  `com.apple/250.DarkFactoryAgentVM` blocks `_agentvm` TCP/UDP to the Mac's own addresses
  (`self`) and to RFC1918, CGNAT/Tailscale, link-local, multicast and broadcast. It allows
  loopback only for `limactl shell`'s ssh to its own hostagent.
  The main `/etc/pf.conf` already evaluates `anchor "com.apple/*"`, so `/etc/pf.conf` is not
  edited.

The guest's DNS queries are answered through the Mac's resolver (mDNSResponder, root). They
work, and they are not a socket of `_agentvm`.

## Install (owner, once)

Stop both VMs, then from `devtools/`:

```bash
sudo scripts/agentvm/install-host-filter.sh
```

It does five things. Each one needs root.

1. **Creates the hidden user/group `_agentvm`** (uid/gid 470, no shell, no password, home
   `/private/var/agentvm`, mode 700). pf can only match the VM's sockets through a user
   that only the VMs use.
2. **Installs the rules, the Seatbelt profile and three helpers.** The rules and the profile
   go to `/usr/local/etc/darkfactory/agentvm.{pf.conf,sb}`. The helpers go to
   `/usr/local/libexec/darkfactory/agentvm-{pf-apply,pf-status,limactl}`. They are
   root-owned, so neither the guests nor the owner's agents can edit them.
3. **Installs the LaunchDaemon** `/Library/LaunchDaemons/com.darkfactory.agentvm-pf.plist`.
   It runs `agentvm-pf-apply` at boot and every 60 s, which enables pf if it is off and
   reloads the anchor. This keeps the filter across reboots. It also undoes a macOS reload of
   `/etc/pf.conf` or a stray `pfctl -d` within a minute.
4. **Installs the sudoers drop-in** `/etc/sudoers.d/darkfactory-agentvm` (checked with
   `visudo -c`). It lets the owner run `agentvm-limactl` as `_agentvm` and run the
   read-only `agentvm-pf-status` without a password. The broker needs both. Plain
   `limactl` is not granted: a VM started with it could ping.
5. **Moves both instances** from `~/.lima` to `/private/var/agentvm/.lima` and changes
   their owner to `_agentvm`. The disks and the guest logins (Claude, Codex) are kept, and
   the Lima SSH key is copied. It also pins `user: lima (uid 501)` in each `lima.yaml`,
   because Lima would otherwise derive a new guest user from `_agentvm`.

Then lock guest root, as the owner without `sudo`:

```bash
scripts/agentvm/guest-root.sh lock claude-agent codex-agent
```

## Guest root

cloud-init gives Lima's guest user `lima` the rule `ALL=(ALL) NOPASSWD:ALL` and adds it again
when it is removed. `guest-root.sh lock` puts a provision script into the VM's `lima.yaml`.
At every boot it writes `/etc/sudoers.d/zz-darkfactory-agentvm`, which sorts last and so wins:
`lima` may run commands as `agent`, and nothing as root. `agent` never had sudo. Lima's own
`user.passwordlessSudo: false` is not used, because it leaves the password of `lima` in a file
that `lima` can read.

For maintenance (packages, `/etc`), unlock, do the work and lock again:

```bash
scripts/agentvm/guest-root.sh unlock claude-agent
```

`lock` and `unlock` restart the VM and leave it stopped. `status` reads a running VM. The
broker refuses with exit 2 (`guest root of <vm> is not locked`) while a VM is unlocked.

## Test sandbox of the author VM

The author runs code only in a throwaway container (`sandbox-run`; broker spec
section 8). Install it once, and again after a change in `scripts/agentvm/sandbox/`.
The script unlocks the guest root, installs podman and the image, and locks it again:

```bash
scripts/agentvm/install-sandbox.sh claude-agent
```

It leaves the VM stopped. To check the isolation, start the VM and run the proof. Every
line must say PASS:

```bash
scripts/agentvm/prove-sandbox.sh claude-agent
```

Without the sandbox the broker refuses each task of that VM with exit 2 and names the
install script.

## Daily use

```bash
sudo -u _agentvm -H /usr/local/libexec/darkfactory/agentvm-limactl start claude-agent
```

```bash
sudo -u _agentvm -H /usr/local/libexec/darkfactory/agentvm-limactl shell claude-agent sudo -u agent -i claude
```

```bash
sudo -u _agentvm -H /usr/local/libexec/darkfactory/agentvm-limactl stop claude-agent
```

`agent_vm_broker.py` calls `limactl` this way. It refuses with exit 2 (`host network filter
is not active`) before it touches a VM when `sudo -n agentvm-pf-status` fails. A plain
`limactl list` run by the owner no longer shows these two VMs. That is expected.

## Check and prove

```bash
sudo /usr/local/libexec/darkfactory/agentvm-pf-status
```

This prints the rules with their counters, and exits 0 only when pf is enabled and the
anchor is loaded.

```bash
scripts/agentvm/prove-host-filter.sh claude-agent codex-agent
```

For each VM, the proof script:

1. Unlocks guest root and starts the VM as `_agentvm`.
2. Flushes the guest nftables as guest root.
3. Probes the targets:
   - It expects these to be closed: the LAN box, the router, the Mac's LAN and tailnet
     addresses, Tailscale DNS, and the Mac's loopback through `host.lima.internal`.
   - It expects no answer to a ping of the router, the LAN box, the Mac and 1.1.1.1.
   - It expects these to work: github.com, api.anthropic.com, api.openai.com and
     chatgpt.com.
4. Restores the guest nftables, locks guest root, checks the lock and stops the VM.

It prints `RESULT: PASS` or `FAIL`. Evidence of a run:
`docs/evidence/2026-12-18-agent-vm-host-filter.md`,
`docs/evidence/2026-12-22-agent-vm-isolation-gaps.md`.

## Undo

```bash
sudo scripts/agentvm/uninstall-host-filter.sh --restore-vms
```

This stops the VMs, removes the daemon, flushes the anchor, and deletes the sudoers file and
helpers. With `--restore-vms` it moves the instances back to `~/.lima`. Add `--delete-user`
to remove `_agentvm` and its home as well; it refuses while any VM is still in that home, for
example because `~/.lima` already has one of that name. pf stays enabled, holding only
Apple's own anchors. The guest root lock stays in `lima.yaml`; remove its `provision` entry to
undo it.

## Limits

- Ping does not work from a guest at all, not even to the internet: the profile matches
  ICMP as UDP to port 0 and cannot tell addresses apart. For the same reason UDP leaves a
  guest only to ports 53, 123 and 443.
- `sandbox-exec` is marked deprecated by Apple. If a macOS update breaks it, `agentvm-limactl`
  fails and no VM starts; the filter does not open.
- The lock stops `lima`. An exploit of the guest kernel still gives guest root, and then the
  two host controls are what holds.
- `self` is expanded when the anchor loads. A new Mac address, such as a new network or a
  VPN, is covered within 60 s by the periodic reload. The RFC1918/CGNAT ranges are covered
  at all times.
- Guest DNS resolves names through the Mac's resolver, including the LAN DNS on .104. Names
  of LAN hosts resolve, but connecting to them is blocked.
- install works as root in the home of `_agentvm`. It ends the user's processes and refuses
  links there first. Code that had escaped a VM and left a cron or at job as `_agentvm` could
  still race it. After a suspected escape, delete the user and its home instead of
  re-installing.
