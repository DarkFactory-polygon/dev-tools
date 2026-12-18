# Agent VM host network filter

The agent VMs `claude-agent` and `codex-agent` must not reach the LAN (OneDev/Huly on
192.168.1.104, the router, other RFC1918/CGNAT ranges, Tailscale) or the Mac's own services.
The internet and the model APIs stay reachable. The filter lives on the Mac, so root inside a
guest cannot remove it. The guest nftables (in `/etc/nftables.conf`) stay as a second layer.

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
2. **Installs the rules and two helpers.** The rules go to
   `/usr/local/etc/darkfactory/agentvm.pf.conf`. The helpers go to
   `/usr/local/libexec/darkfactory/agentvm-pf-{apply,status}`. They are root-owned, so
   neither the guests nor the owner's agents can edit them.
3. **Installs the LaunchDaemon** `/Library/LaunchDaemons/com.darkfactory.agentvm-pf.plist`.
   It runs `agentvm-pf-apply` at boot and every 60 s, which enables pf if it is off and
   reloads the anchor. This keeps the filter across reboots. It also undoes a macOS reload of
   `/etc/pf.conf` or a stray `pfctl -d` within a minute.
4. **Installs the sudoers drop-in** `/etc/sudoers.d/darkfactory-agentvm` (checked with
   `visudo -c`). It lets the owner run `/opt/homebrew/bin/limactl` as `_agentvm` and run
   the read-only `agentvm-pf-status` without a password. The broker needs both.
5. **Moves both instances** from `~/.lima` to `/private/var/agentvm/.lima` and changes
   their owner to `_agentvm`. The disks and the guest logins (Claude, Codex) are kept, and
   the Lima SSH key is copied. It also pins `user: lima (uid 501)` in each `lima.yaml`,
   because Lima would otherwise derive a new guest user from `_agentvm`.

## Daily use

```bash
sudo -u _agentvm -H /opt/homebrew/bin/limactl start claude-agent
```

```bash
sudo -u _agentvm -H /opt/homebrew/bin/limactl shell claude-agent sudo -u agent -i claude
```

```bash
sudo -u _agentvm -H /opt/homebrew/bin/limactl stop claude-agent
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

1. Starts the VM as `_agentvm`.
2. Flushes the guest nftables as guest root.
3. Probes the targets:
   - It expects these to be closed: the LAN box, the router, the Mac's LAN and tailnet
     addresses, Tailscale DNS, and the Mac's loopback through `host.lima.internal`.
   - It expects these to work: github.com, api.anthropic.com, api.openai.com and
     chatgpt.com.
4. Restores the guest nftables and stops the VM.

It prints `RESULT: PASS` or `FAIL`. Evidence of a run:
`docs/evidence/2026-12-18-agent-vm-host-filter.md`.

## Undo

```bash
sudo scripts/agentvm/uninstall-host-filter.sh --restore-vms
```

This stops the VMs, removes the daemon, flushes the anchor, and deletes the sudoers file and
helpers. With `--restore-vms` it moves the instances back to `~/.lima`. Add `--delete-user`
to remove `_agentvm` and its home as well. pf stays enabled, holding only Apple's own
anchors.

## Limits

- pf cannot match ICMP by user. The proof script reports whether a guest can ping the router.
  It is reachability only, with no payload channel to a LAN service.
- `self` is expanded when the anchor loads. A new Mac address, such as a new network or a
  VPN, is covered within 60 s by the periodic reload. The RFC1918/CGNAT ranges are covered
  at all times.
- Guest DNS resolves names through the Mac's resolver, including the LAN DNS on .104. Names
  of LAN hosts resolve, but connecting to them is blocked.
