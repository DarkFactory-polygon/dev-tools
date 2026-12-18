# Agent VM broker, first slice: live run

Date: 2026-12-18. Machine: the owner's Mac. Design:
`docs/superpowers/specs/2026-12-18-agent-vm-forge-broker-design.md` (§10
step 2, plus the `review-pr.sh` split of §9 Q2).

## Defaults taken while §9 is open

The owner has not answered §9 yet. This slice runs on these defaults:

- **Q4, where:** the Mac, Lima VM `claude-agent` from the spike.
- **Q3, untrusted code:** none. Only a trusted, test-only task goes into the
  VM until a host-side network filter exists; the guest's LAN block is still
  the guest's own nftables.
- **Q1, subscription terms:** unverified. The guest uses the owner's
  subscription login from the spike.
- **Q2, the split:** `review-pr.sh --publish-only <verdict-file>`, as the
  spec proposed.

## What was built

- `agent_vm_broker.py run-task`: map → login check → base bundle into a fresh
  guest workspace → Claude Code as `agent` → bundle of `agent/<task id>` back
  → checks → push → pull request. Log: `~/.local/state/darkfactory/broker/log.jsonl`.
- The map `~/.config/darkfactory/broker/vms.toml` on the host holds one entry,
  `claude-agent` → `~/.config/onedev/claude.env` (claudebot), `may = ["push",
  "open_pr"]`.
- `review-pr.sh --publish-only <file>`: the publish half alone; see the tools
  table in `CLAUDE.md`.

## Live run

Task (trusted, test-only): append one HTML comment line to `README.md` of
discovery-toolkit.

```
agent_vm_broker.py run-task --vm claude-agent --repo discovery-toolkit \
    --task-file task.md --title "test: agent VM broker smoke test (do not merge)"
task 20261218T121801Z-22b6d2: pull request #5 opened on discovery-toolkit
```

Log, in order (12:18:01–12:18:11Z): `admitted` (account claudebot),
`prepared` (base `3a365a3`), `agent` (exit 0, 3 turns, 8 s,
$0.59 reported by Claude Code), `accepted` (head `bdf91bf`), `pushed`,
`opened` (PR 5, id 16), `done`.

Read back from OneDev: PR 5 `OPEN`, submitter id 8 (claudebot, the token's
own account), source `agent/20261218T121801Z-22b6d2`, target `master`,
strategy `SQUASH_SOURCE_BRANCH_COMMITS`; codex (id 6) was added as a pending
reviewer by branch protection, not by the broker. The commit, authored
`claudebot`, adds exactly the requested line.

Guest after the run: `~/work` empty (workspace removed); no file under
`/home/agent` outside `.claude`/`.local` names the OneDev host or carries an
`Authorization: Bearer` header. The guest received only a bundle whose one
ref is `refs/heads/master` and the task text.

## Not covered

- `publish_review` and `merge` through the broker; the model half of the
  review in the VM. `--publish-only` is covered by the fake forge only.
- The outbox/inbox pull loop (§4); the run is synchronous over `limactl shell`.
- §10 step 4 acceptance (refused self-review, named account, push to master):
  the broker has no request channel yet through which a guest could ask.
