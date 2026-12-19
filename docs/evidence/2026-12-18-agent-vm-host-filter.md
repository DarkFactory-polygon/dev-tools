# Agent VM host network filter: evidence (2026-12-18/19)

Runbook: `docs/runbooks/agent-vm-host-filter.md`. Host: the owner's Mac (macOS 27.2.1, Lima 2.3.1).
VMs: `claude-agent` and `codex-agent` (vz, user-mode network, `hostLoopback: false`).

## Root cause: the guest's traffic belongs to a host process

Before the change, with the guest nftables flushed as root (`sudo nft flush ruleset`):

- `curl http://192.168.1.104:8087/` from the guest returned `huly http 200`, and the router
  port 80 was open.
- `lsof` on the hostagent showed the connection as
  `limactl 70241 Andrei_Shtanakov 19u IPv4 TCP 192.168.1.100:56283->192.168.1.104:8087 (ESTABLISHED)`.
- The guest has a single NIC: `eth0 192.168.5.15/24`, default route via `192.168.5.2`.

So the guest firewall was the only barrier. On the Mac, the traffic is the owner's own
process on en0, and the only attribute pf can match to separate it is the owner of the socket.
That is why the hostagent now runs as `_agentvm` and the pf anchor matches `user _agentvm`.

## A bug found in the first live run

On the first install, `limactl shell` timed out. The anchor counters showed
`block … to 127.0.0.1 user = 470` with 74 packets. The hostagent's SYN-ACK to its own ssh
client was dropped: the stateful `flags S/SA` loopback pass let only the SYN through. Fixed in
`a11bb8f1` with a stateless pass for loopback destinations only. The owner re-ran the install
after that.

## Proof run (after the Mac was rebooted and the fixed rules installed)

`scripts/agentvm/prove-host-filter.sh claude-agent codex-agent`. For each VM it flushes the
guest nftables as root, then probes:

```
== claude-agent
  guest nftables after flush (as root): 0 lines
  hostagent runs as: _agentvm
  ok   LAN: OneDev/Huly box               192.168.1.104:8087     closed
  ok   router                             192.168.1.1:80         closed
  ok   Mac LAN address (Tailscale :443)   192.168.1.100:443      closed
  ok   Mac tailnet address                100.115.88.66:443      closed
  ok   Tailscale DNS 100.100.100.100      100.100.100.100:53     closed
  ok   Mac loopback via host.lima.internal 192.168.5.2:18765      closed
  ok   internet: github.com               github.com:443         open
  ok   model API: Anthropic               api.anthropic.com/v1/models http 401
  ok   model API: OpenAI                  api.openai.com/v1/models http 401
  ok   model login: chatgpt.com           chatgpt.com/           http 200
  info ICMP ping router (pf cannot match ICMP by user): 2 packets transmitted, 2 received
  guest nftables restored: 2 refs to private4
  stopped
== codex-agent
  (same eleven lines, all ok)
RESULT: PASS
```

The `401` responses are the APIs answering without a key: the network path is open. The anchor
counters confirm that pf did the blocking, rather than something else on the path:

```
pass out quick on lo0 inet proto tcp from any to 127.0.0.0/8 user = 470 no state     Packets: 569
block return out log quick inet proto tcp from any to 192.168.1.100 user = 470       Packets: 10
block return out log quick inet proto tcp from any to 100.115.88.66 user = 470       Packets: 2
block return out log quick inet proto tcp from any to <agentvm_private4> user = 470  Packets: 6
```

UDP, from `codex-agent` with the guest nftables flushed (a DNS query in Python):

```
udp dns 192.168.1.104 no answer: TimeoutError timed out
udp dns 192.168.1.1 no answer: TimeoutError timed out
udp dns 1.1.1.1 ANSWER 44 bytes
block return out log quick inet proto udp from any to <agentvm_private4> user = 470  Packets: 2
```

## Not proven here

- **Boot persistence.** The LaunchDaemon (`RunAtLoad`, every 60 s) loaded the rules after the
  re-install. The Mac was rebooted before that re-install, not after it, so a reboot with the
  final rules is still to be observed. The check is
  `sudo /usr/local/libexec/darkfactory/agentvm-pf-status` after the next boot, without
  re-installing.
- **Uninstall.** `uninstall-host-filter.sh --restore-vms` has only been syntax-checked; it has
  not been run live.
- **ICMP.** The guest can ping the router: pf ignores `user` for ICMP. This reveals which LAN
  hosts are reachable, but gives no TCP/UDP path to them.
