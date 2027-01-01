# Huly bell: from a tracker card to a merged OneDev pull request

Date: 2026-12-19. Status: draft for the owner's review.
Builds on the VM broker (`2026-12-18-agent-vm-forge-broker-design.md`,
`agent_vm_broker.py`), the host network filter (dev-tools #68) and the
OneDev merge guard (`2026-12-15-onedev-merge-guard-design.md`).

Markers: **[measured]** seen in a run; **[source]** read in this repository,
not run; **[unverified]** neither.

## 1. Problem

Every piece of the chain exists and was run by hand on 2026-12-18
**[measured]**: `agent_vm_broker.py run-task` (author in `claude-agent`, PR
as `claudebot`), `agent_vm_broker.py review` (model half in `codex-agent`,
host publishes with `review-pr.sh --publish-only`), `onedev-merge.sh` (the
guard). A person still has to start each step, copy the PR number from one
to the next and tell the tracker what happened. `doorbell.py` rings for
reviews and for `todo_worker.py`, but it knows nothing of the VMs, OneDev
authoring or the merge.

## 2. Goal and non-goals

Goal: a host daemon, the **bell**, that takes a card from the Huly project
DFY and walks it through the chain, one step per tick, writing every
outcome back to the card:

    card queued → author (claude-agent) → review (codex-agent) → merge guard
                                                              ↘ owner

Non-goals:

- No new forge, review or merge logic. Each step is one call of an existing
  entry point; the bell only sequences them and reports.
- At most one fix round (§11). A second "request changes" verdict hands the
  card to the owner.
- No GitHub. Release to GitHub stays a human act (LAN-first workflow).
- Not a replacement for `doorbell.py`; the two may merge later.

## 3. The queue contract

A card is **queued** when all of these hold **[source: huly-mcp list_issues
filters]**:

| Field | Value |
|---|---|
| Project | `DFY` |
| Status | `Todo` |
| Label | `bell` |
| Creator | email or Person id in `bell.toml` `creators` (default: the owner); never a display name, which any member can set |
| Title | contains `[onedev://<repo>]`, `<repo>` in `bell.toml` `repos` |

The title marker is parsed with one strict pattern
(`\[onedev://([A-Za-z0-9][A-Za-z0-9._-]{0,99})\]`), like doorbell's
`[todo://…]`. The **description** is the task text handed to the author VM.
It is untrusted, as is everything from the tracker; it reaches only the
guest, never a host shell. Title and description are capped (title 200
chars, description 64 KiB, the broker's own limits).

The creator check matters because every agent account (Codex, Grok, Agent
Claude) is a DFY member: without it any of them could queue work for the
author VM. The description is read once, when the bell claims the card, and
kept in the state file: an edit after the claim changes nothing. Residual
risk: a member who may edit cards can change the description of a queued
card before the claim; Huly does not say who last edited it. The bell's own tracker account (the huly-mcp bot) is not a
default creator.

One card at a time per tick, oldest first. Cards in `Backlog` are never
touched, so DFY-1..33 and the TODO mirror are out of scope by construction.

## 4. States

The bell keeps per-card state in
`~/.local/state/darkfactory/bell/state.json` and mirrors every transition as
a card comment. The tracker status follows the coarse state.

| State | Entered when | Card status | Next tick does |
|---|---|---|---|
| `claimed` | queued card picked | In Progress | author step |
| `authored` | `run-task` exit 0, PR #N opened | In Progress | review step |
| `reviewed` | review exit 0 (approve published) | In Progress | merge step |
| `merged` | `onedev-merge.sh` exit 0 | Done | — |
| `rework` | review exit 1 in the first round | In Progress | fix round (§11) |
| `owner` | guard exit 3 or 6, review exit 1 after the fix round or 6, fix round with no commit | In Progress, label `owner` | — (owner acts) |
| `failed` | any other exit, or a step past its deadline | Backlog | — (owner re-queues) |

A pull request that someone merged by hand while the merge step was waiting
ends the card too (since 2026-12-24, DFY-44: the bell retried it until the
deadline and took no other card). The guard still answers exit 2, and prints
`already merged: <slug>#<N> head <sha>`. At the reviewed head the card becomes
`owner` with status Done and no label: planned (`after-fix`,
`no-merge-grant`, `manual-repo`) where the owner was to merge anyway, else `merged-by-hand`,
an unplanned human. At any other head it is `owner` with the label
(`merged-other-head`).

Retries: merge exit 2 ("fact not established yet", e.g. the required build
still runs) and review exit 4 ("head moved") are retried on later ticks
until the card is 3 h past `authored`; then `failed`. Every other exit
ends the card. Re-queueing = owner moves the card back to `Todo`; the bell
then starts a new attempt (state key `<card>#<attempt>`).

## 5. Steps

All commands run on the host, in the devtools checkout that holds this
file, with argv lists (no shell):

1. **Author:** `agent_vm_broker.py run-task --vm <author_vm> --repo <repo>
   --task-file <tmp> --title "<DFY-n>: <title without marker>"`. The PR
   number is read from the broker log (`step == "done"`, `pr`), matched by
   the task id the broker prints. The agent's prompt carries the title and
   the description (since 2026-12-22: DFY-37 named the file path only in the
   title, the agent never saw it and the file landed at the root).
2. **Review:** `agent_vm_broker.py review --vm <review_vm> --repo <repo>
   --pr <N>`. Exit codes are `review-pr.sh`'s. The reviewer gets the pull
   request's title and description, which are the card's, as untrusted text
   appended to the trusted prompt; the fix round's targeted re-review gets
   them too. They are part of the review fingerprint, so an edit of either
   between the model run and the publication refuses the publication. A
   prose-only pull request still gets no model and so no such check.
3. **Merge:** `scripts/forge/onedev-merge.sh <repo> <N> --squash
   --delete-branch --expect-head <reviewed head>` with
   `MERGE_ONEDEV_ENV` = the author VM's `onedev_env` from the broker map.
   The bell merges for real **only if the repository is in
   `auto_merge_repos` and the map grants `merge` to the author VM** (`may = [..., "merge"]`, owner-edited); otherwise it runs the same
   call with `--dry-run`, records the outcome and hands the card to the
   owner. Critical paths and the human-review rule stay in the guard: exit
   3 is "the owner merges this one", given before the guard looks at the
   build. Exit 6 is "the required build ended and is not green" (since
   2027-01-01, DFY-83: it was exit 3, so the card asked the owner to merge a
   pull request with a red build). The card then says so, and the metrics
   count an unplanned human (`build-failed`).

## 6. Tokens and trust

- The bell runs on the host as the owner. It reads no token itself: Huly
  through the huly-mcp launcher (`~/.config/huly/huly-mcp.sh`, as
  doorbell does), OneDev only through the broker and `onedev-merge.sh`,
  which parse the env files named in the broker map.
- Nothing from a card reaches the guests except the title and the
  description, and nothing reaches a host shell.
- The broker's own refusals hold: it runs only if the host pf filter is
  active (`agentvm-pf-status`), the author VM may not publish reviews and
  the review VM may not push.

## 7. VM lifecycle

The VMs run as `_agentvm` (`sudo -n -u _agentvm -H limactl`). The bell
starts a VM it needs if it is stopped, and stops it again at the end of the
tick if it started it, so two 4 GiB VMs are not left running. A first start
that times out on SSH gets one `limactl stop -f` + start retry
**[measured 2026-12-18]**.

## 8. Running

- `bell.py tick`: one step for at most one card, then exit. Lock file in
  the state directory; stop switch `~/.config/darkfactory/bell/STOP`.
- A user LaunchAgent (`com.darkfactory.bell`, every 5 min) runs the tick.
  It is installed by the owner, not by an agent. Logs go to
  `~/.local/state/darkfactory/bell/bell.log`.
- `bell.py tick --dry-run` reads the queue and prints what it would do.

`bell.toml` (`~/.config/darkfactory/bell/bell.toml`, owner-edited):

```toml
project = "DFY"
label = "bell"
creators = ["<owner's Huly email>"]
repos = ["discovery-toolkit"]
author_vm = "claude-agent"
review_vm = "codex-agent"
```

`auto_merge_repos` (optional, since 2026-12-24) lists the repositories the
bell may merge itself. The map's `merge` is a right of the VM, not of a
repository, so without this list a repository added to `repos` would be merged
automatically from its first card. The default is `discovery` and
`discovery-toolkit`. In any other one the guard runs with `--dry-run` and the
card goes to the owner (`manual-repo`, a planned human in the metrics).

## 9. Open questions for the owner

1. Creator allow-list: owner only, or also the huly-mcp bot (so a Claude
   session can queue cards on the owner's word)? Default: owner only.
2. Real merges: grant `merge` to `claude-agent` in the broker map now, or
   after a few dry-run cards? Default: dry-run until the owner edits the
   map.
3. Repos beyond discovery-toolkit: `discovery` is accepted for the guard
   too; add it after the first live card?

## 10. Order of work

1. This spec (owner review).
2. Minimal slice: `bell.py tick` with the queue contract, the state file,
   author → review → merge (dry-run unless the map grants `merge`), card
   comments, VM start/stop; unit tests with fakes for tracker, broker and
   guard. Live run on one discovery-toolkit card.
3. LaunchAgent plist and runbook.
4. Fix round (§11).

## 11. Fix round

The review budget of a pull request is one full review and one targeted
recheck (devtools CLAUDE.md, "Budget of paid runs"). The bell spends exactly
that and no more:

1. The first review (`agent_vm_broker.py review ... --verdict-out F`) exits
   1: the verdict is published on OneDev as usual, and the bell keeps its
   text (capped at 24 KiB) and moves the card to `rework`.
2. Fix: `agent_vm_broker.py run-task ... --rework-pr N`. The broker reads
   the pull request as the author VM's account and refuses unless it is
   open, targets the base, sits on an `agent/...` branch and was submitted by
   that same account. The guest gets a bundle of that branch at its head
   and the task text: the card title, the original description and the
   verdict, marked as untrusted model text. The broker takes back only commits on top
   of that head (the §7 checks with the old head as the base) and pushes
   them as a plain, fast-forward push to the same branch. No new pull
   request. No new commit: card to the owner.
3. Targeted re-review: `review ... --targeted`, model half in the review VM
   over the commits after the last verdict. Exit 1 again, or 6 (budget, stop
   rule): owner. Exit 0: the guard runs, but **with `--dry-run`, and the
   owner merges**, unless `bell.toml` sets `merge_after_fix = true`. The
   targeted review sees only the fix commits; an author that declined a
   finding with an empty-looking fix could otherwise pass on a review that
   never looked at the unresolved code again.

The verdict reaches only the author VM, which is already treated as hostile;
it never reaches a host shell. It is model text derived from the author's own
diff, so it can steer the author (prompt injection within the same trust
zone); it grants no capability the author VM does not already have, and the
re-review and the guard still stand between it and master. The guard still checks that the approval is a
verdict on the current head.

## 12. Journal and readiness

The state file keeps one attempt per card, so a retry used to erase the one
before it. The bell now also appends to
`~/.local/state/darkfactory/bell/events.jsonl`: one record per claim and per
step, with the exit code, the new state, the seconds and a reason slug. It is
never rewritten, and a failed write stops no card.

`make bell-metrics` joins it with the broker log and the card labels, and says
whether the bell may be tried in one more repository. It writes nothing.
Limits, set by the owner on 2026-12-22, over the last 10 ended code cards:

| Limit | Value |
|---|---|
| False approve | 0 |
| Without an unplanned human | at least 7 |
| False block | at most 2 |
| Infrastructure failures | at most 1 |

- **Sample.** It starts with the journal; DFY-34..38 are the baseline from
  before the fixes. `SINCE=DFY-N` starts it later, after another fix. A card
  reviewed as prose only is not a code card. A card that failed before any
  review is.
- **Owner's marks.** Labels on the card: `evaluated` on every card the owner has
  checked, plus `false-approve` or `false-block` where the review was wrong. A
  card without `evaluated` keeps the verdict at `INSUFFICIENT DATA`.
- **Planned human:** a protected path, the merge after a fix round, no merge
  grant. Everything else that needs a person is unplanned, a retry included.
- **Infrastructure failure:** a step that ended without an answer of the agent
  or the reviewer. The same step failing on tick after tick is one failure.
- **Verdicts:** `NOT READY` as soon as a limit is broken, `INSUFFICIENT DATA`
  until ten cards are evaluated, then `READY FOR PILOT`. The last one allows a
  pilot where a human merges, not automatic merges.
- The broker does not record what a review costs: `N/A`, never zero.
