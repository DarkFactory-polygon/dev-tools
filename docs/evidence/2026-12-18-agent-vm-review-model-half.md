# Review of a pull request in an agent VM: live run

Date: 2026-12-18. Follows `2026-12-18-agent-vm-broker-first-slice.md`.

## Second VM

`codex-agent`, made from the `claude-agent` template (Lima 2.3.1, vz,
`--plain`, `hostLoopback: false`, 2 vCPU / 4 GiB / 20 GiB). The first start
timed out waiting for SSH; a forced stop and a second start came up normally.
Provisioning:

- packages `jq python3 git curl nftables`; user `agent` without sudo;
- Codex CLI 0.179.0, `codex-aarch64-unknown-linux-musl.tar.gz` from the
  `openai/codex` release `rust-v0.179.0`, sha256 `822d7add…7a04` checked,
  installed root-owned as `/usr/local/bin/codex` (the agent cannot replace
  it);
- the `claude-agent` nftables file, unchanged. Probes as `agent`: OneDev
  192.168.1.104:6610, router 192.168.1.1:80 and gateway 192.168.5.2:22
  blocked; `api.openai.com` and `chatgpt.com` reachable;
- the owner logged in with `codex login --device-auth` (ChatGPT plan);
  `codex login status` as `agent`: "Logged in using ChatGPT".

Map entry: `[vm.codex-agent]`, `~/.config/onedev/codex.env` (codex),
`may = ["publish_review"]`.

## Live run on discovery-toolkit PR 5

PR 5 (claudebot, from the first slice) changes only `README.md`, so it is
prose-only. The first run without `--include-prose` stopped in the guest:
the offline forge refused to publish the scope attestation and wrote no
verdict file; nothing reached OneDev. The broker now handles that case on
the host (scope attestation, no model). To exercise the model half the
second run used `--include-prose`:

```
agent_vm_broker.py review --vm codex-agent --repo discovery-toolkit --pr 5 --include-prose
published: --approve on DarkFactory-polygon/discovery-toolkit#5 (head bdf91bf…) by codex
```

Log: `review-admitted` (account codex, head `bdf91bf`), `model-half`
(exit 0, 16 s, `codex exec` in the guest), `review-published` (exit 0).
The guest's verdict file carried fp `8be41ffa…44ea`; the host recomputed
the same fingerprint with its own kit before publishing, so the guest and
the host saw the same input. OneDev afterwards: codex (id 6) `APPROVED` on
update 26 (head `bdf91bf`).

`onedev-merge.sh discovery-toolkit 5 --squash --delete-branch
--expect-head bdf91bf… --dry-run` as claudebot: all checks passed, it would
merge. The real merge waits for the owner (see the PR).

## Not covered

- A code (non-prose) pull request through the model half.
- Merge through the broker (`merge` kind); a refused self-review through
  the broker, other than review-pr.sh's own refusal (covered by tests).
