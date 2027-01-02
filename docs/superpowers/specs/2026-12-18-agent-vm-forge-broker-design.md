# Agents in VMs, forge actions through a host broker: design draft

Date: 2026-12-18. Status: draft for the owner's review, nothing built.
Follows the Lima spike of 2026-12-18
(`docs/evidence/2026-12-18-lima-agent-vm-spike.md`).

Markers: **[measured]** seen in the spike; **[source]** read in this
repository or in vendor docs, not run; **[unverified]** neither.

## 1. Problem

Today every agent runs on the owner's Mac as the owner's user. Any agent
can read every file in `~/.config/onedev/`, so any agent can act on OneDev
as any agent account: approve its own pull request as `codex`, merge as
`claudebot`. The merge guard (`2026-12-15-onedev-merge-guard-design.md`)
checks who approved, not who asked; an agent holding another agent's token
passes it.

## 2. Goal and non-goals

Goal:

1. An agent runs in its own VM and holds **no forge token of any kind**
   (OneDev, Huly, GitHub).
2. Every forge action of an agent goes through one host-side broker. The
   broker decides the OneDev account from **which VM asked**, never from
   anything the request says.
3. The broker publishes review verdicts and merges only through the
   existing guarded paths: the publish half of `review-pr.sh` and
   `onedev-merge.sh`. It adds no merge logic of its own.

Non-goals: choosing between Lima, Tart Linux and Docker Sandboxes (the
broker does not depend on the VM technology); filtering the guest's
internet egress by domain; running untrusted pull-request code (separate
disposable sandbox inside the VM, §8).

## 3. Trust boundary

| Side | Holds | Trusted for |
|---|---|---|
| Host broker | OneDev tokens per account, VM→account map, fleet clones | identity, publishing, merging |
| Guest VM | model login (subscription or API key), task workspace | nothing it asserts about identity |

The guest is assumed hostile after the first task: a pull request it read
may have prompted it. The broker treats every guest request as untrusted
input.

What the spike showed **[measured]** with Lima 2.3.1, `--plain`,
`networkOpts.hostLoopback: false` and a guest nftables egress filter: the
guest sees no host path, cannot open a connection to the host's loopback,
the host's LAN address, the gateway, OneDev or Huly on 192.168.1.104, or
any RFC 1918 / CGNAT range; it reaches the public internet and the model
API. **Caveat:** the LAN block is a guest firewall. It holds against the
unprivileged `agent` user, not against the guest's `lima` user, which has
passwordless sudo. Host-side enforcement is a follow-up (§9, Q3).

## 4. Transport: the host pulls, the guest never connects

Because the guest cannot reach the host at all, the broker **pulls**:

1. The guest writes a request as one JSON file into
   `/home/agent/outbox/` and its git work as a `git bundle` next to it.
2. The broker, on a timer or a doorbell tick, opens a session into each
   known VM (`limactl shell <vm>` or the VM's SSH config, both host-held),
   moves new files out of the outbox, and processes them.
3. Results go back the same way into `/home/agent/inbox/`.

Identity falls out of the transport: the broker knows which VM it opened
the session into, so the VM name is the caller's identity. No secret lives
in the guest for this, so there is nothing for a hostile guest to steal or
forge. This is the "per-VM credential" of the critique, held on the host
side: the host's SSH key and pinned host key for that VM
(`~/.lima/<vm>/ssh.config`).

Rejected alternative: a broker socket the guest connects to, with a
per-VM key. It needs a hole in the egress filter and a secret in the guest;
a stolen key from VM A would let another VM speak as A. Keep it only if
latency of the pull loop becomes a problem.

## 5. The map

`~/.config/darkfactory/broker/vms.toml` on the host, owner-editable only,
outside every agent's reach:

```toml
[vm.claude-agent]
onedev_env = "~/.config/onedev/claude.env"   # claudebot
may = ["push", "open_pr", "request_review", "publish_review", "merge"]

[vm.codex-agent]
onedev_env = "~/.config/onedev/codex.env"    # codex
may = ["push", "open_pr", "request_review", "publish_review", "merge"]
```

One VM maps to exactly one OneDev account. Two VMs may not share an
account (the broker refuses to start).

## 6. Requests

Every request carries `kind`, `repo`, and the fields below. The broker
fills `account` itself from §5; a request that names an account is
rejected.

| kind | fields | broker does |
|---|---|---|
| `push` | `branch`, bundle | verifies the bundle, refuses `master` and any protected branch, pushes as the VM's account |
| `open_pr` | `branch`, `title`, `description` | opens the PR with the VM's account as submitter |
| `request_review` | `pr` | sets the reviewer from the policy file (vendor ≠ submitter, devtools review-adapter §10), never from the request |
| `publish_review` | `pr`, `head`, `verdict`, `body` | publishes through the publish half of `review-pr.sh` as the VM's account; refuses if the VM's account submitted the PR or `head` is not the PR's head |
| `merge` | `pr` | runs `onedev-merge.sh <repo> <pr>` with `MERGE_ONEDEV_ENV` from the map; exit code returned to the guest as is |

The author agent and the reviewer both get the task as title plus
description. For a review the host reads them from the pull request into the
facts file (`onedev-review-facts.sh`), next to base and head.

Checks the broker adds on top of the forge: request size limit, a fixed
schema (unknown fields rejected), repository from the fleet list only,
rate limit per VM, and an append-only log on the host of every request
and its outcome.

## 7. Git without a forge token

The guest never clones from OneDev. The broker hands it a bundle of the
fleet clone (`git bundle create`) for the task; the guest returns a bundle
of its branch. The broker checks it (`git bundle verify`, only the declared
branch, no tags, no refs outside `refs/heads/<branch>`) before pushing.

## 8. Model login and task code

- Model login lives in the VM (subscription via `claude` login or
  `claude setup-token`, or an API key). The spike checked that the login
  survives a VM restart **[measured]**. On Linux it is a plain file,
  `~agent/.claude/.credentials.json`, readable by anything running as
  `agent`.
- A pull request under review can try to read that login. So the reviewed
  code's tests never run as the `agent` user; they run in a disposable
  container inside the VM with no access to `~agent`. Needed from day one,
  not later.
- The same holds for the author's own code (since 2026-12-22). The author may
  run code only with `sandbox-run <command>`; no interpreter is in its allowed
  tools. `sandbox-run` (root-owned in the VM, source
  `scripts/agentvm/sandbox/`) copies the work tree through a pipe into a
  throwaway rootless podman container: no mounted directory of the VM, no
  network, no capability, a read-only root, a subordinate uid, 2 GB, 2 CPUs,
  512 processes, 600 s.
- Dependencies are fetched before the agent starts, by `sandbox-deps`: the only
  container with a network. It gets the tree of the merged base from the host,
  in a fix round too, never the agent's branch. So a card that adds a
  dependency cannot test with it; the required build still does.
- uv installs only the default dependency groups. The linter of devtools is in
  the group `selfcheck`, so the broker passes the linter to `sandbox-deps`
  (`REPO_LINTERS`) and names the command with it in the prompt. Without it the
  author could not check the format, and the build went red on it (DFY-87,
  DFY-88). Only the linter and not the group: `shellcheck-py` downloads a
  program from GitHub when it is installed, and one refused connection ended
  DFY-89 before the author started.
- The image also has Rust 1.85, clippy and rustfmt, for a Python package with a
  compiled part (prograph). `sandbox-deps` fetches the crates and compiles the
  base branch once; `sandbox-run` compiles the changed code offline. Cargo needs
  the interpreter of the environment: `sandbox-run uv run cargo test`.
- The image has `ps` (procps), which tests of spec-runner call.
- After the agent, the broker runs `uv run pytest -q` in the same sandbox on the
  returned head and logs the result (`tests`), next to the author's own runs
  (`author-runs`, from a file the agent could write). For spec-runner both use
  `-m "not slow"`, as its CI does: its slow tests need a package index. A red
  suite does not stop the pull request: the required build decides.
- The suite of devtools is a part of the whole (`REPO_SUITES`): all of it does
  not fit in 600 s, `tests/df` refuses Linux on ARM and `tests/selfcheck` needs
  a network. The required build runs the rest.
- Nothing the agent can write steers what `sandbox-run` does in the VM itself:
  podman gets a clean environment and a root-owned empty home, the image is run
  by an id that root recorded, and the tree is found by path, not by git config.
- The author model writes and reads only inside its task directory, and not in
  `.git` or `.claude`: `acceptEdits` gives exactly that, so no bare `Read`,
  `Edit` or `Write` is allowed, and no rule for `git diff` or `git log`, which
  take `--output=<file>`. Settings and hooks in the repository are not loaded
  (`--setting-sources user`). **[measured]** 2026-12-22, Claude Code 2.1.352:
  nine attempts refused, the normal work done.
- Collecting the result trusts only objects and refs: `.git/config`, hooks,
  `info/` and the index are replaced before the first git call. The broker's
  suite then runs on exactly the returned head.
- The broker compares the installed sandbox files with the checkout's before
  each task and refuses (exit 2) a VM where they differ. This finds an outdated
  VM, not a hostile one: the guest reports its own files.
- Golden image without any token; one long-lived VM per agent; a fresh
  workspace per task.

## 9. Open questions for the owner

1. **Subscription terms for unattended use.** Official docs present
   `claude setup-token` as the way for scripts and CI on Pro/Max plans
   **[source]**, but whether autonomous fleet use fits the consumer
   subscription terms is **[unverified]**. If it does not, the VMs use API
   keys and the comparison of VM tools loses "built-in subscription login"
   as a criterion.
2. **Splitting `review-pr.sh`.** It runs the reviewer and publishes in one
   script **[source]**. The broker needs the publish half alone (verdict
   mapping, head check, budget barrier) with the model run moved into the
   VM. Is a `--publish-only <verdict-file>` mode acceptable?
3. **Host-side network enforcement.** The guest firewall can be undone by
   the guest's `lima` user (passwordless sudo). Options: remove that sudo
   after provisioning, a macOS `pf` rule (needs a check that Lima's user-mode
   network traffic is filterable there **[unverified]**), or Tart with
   Softnet block lists. DNS to the host gateway stays open in all of them.
4. **Where it runs.** The Mac (43 GiB free after cleanup) or the Linux
   host .104 with KVM, where the broker would sit next to OneDev.
5. **Tart and Softnet source.** The upstream is `github.com/cirruslabs/tart`
   and `github.com/cirruslabs/softnet` **[source]**, not `openai/...`; the
   earlier links were wrong. Tart's license has usage thresholds; personal
   use is probably fine **[unverified]**.

## 10. Order of work

1. Owner answers §9.
2. Broker skeleton: map, pull loop, `push` and `open_pr`, log.
3. `publish_review` after the `review-pr.sh` split; `merge` via
   `onedev-merge.sh`.
4. Acceptance: VM A tries to publish a review on its own PR, to name
   another account, and to push `master`; all three refused and logged.
