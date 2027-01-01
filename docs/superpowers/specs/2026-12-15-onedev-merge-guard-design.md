# Critical-path check and merge guard on OneDev: design

Date: 2026-12-15. Status: accepted by the owner on 2026-12-15 (merged, §8
answered). Built so far: step 1 of §6. Follows `2026-12-14-onedev-review-adapter-design.md`
(the review half, live since 2026-12-15).

Markers: **[measured]** seen on the project's OneDev 17.2.11;
**[source]** read in the public source of tag `v17.2.11`, not run;
**[unverified]** neither.

## 1. Goal

The owner's decisions of 2026-12-14:

1. The human is a required reviewer only for critical pull requests: a
   change to the architecture spec (including its approval) or to a contract
   between repositories, modules or agents.
2. A non-critical pull request may be merged by an agent after another
   agent's approval.
3. A critical pull request carries the label `human-merge-required` from
   creation; the reviewing agent may add it; a mechanical path check backs
   the label.

Today none of it is enforced on OneDev. The human approves every pull
request there, and nothing but that approval stops an agent from merging.
Goal: enforce 1 to 3 so that the human can leave the required-reviewer seat
on non-critical pull requests without opening a hole.

Not a goal: the loop that wakes a reviewer for a OneDev pull request
(`doorbell.py` reads GitHub only). That is a separate small change, §9.

## 2. What the forge can do by itself

- **Path rule.** A branch protection holds *file protections*: path
  patterns, each with its own required reviewers and required builds. A
  pull request that changes a matching file gets those reviewers added.
  **[source]** `BranchProtection.fileProtections`, `FileProtection`,
  `DefaultPullRequestReviewService.reconcileReviews`.
- **Review rule.** `user(<name>)` and `group(<name>):<n>`. The submitter is
  never selected. A group member who is already a reviewer of the pull
  request is preferred over a random one, so the reviewer the operator chose
  satisfies the group rule. **[source]** `selectReviewers`.
- **Merge condition.** `POST /pulls/{id}/merge` needs code-write permission
  and refuses unless: open, not work-in-progress, no conflicts, **every**
  review record is `APPROVED` or `EXCLUDED`, required builds passed.
  **[source]** `PullRequest.checkMergeCondition`. That every listed reviewer
  must approve was also **[measured]** on pull requests 2 and 3.
- **Stale approvals.** After a push, the approval of a reviewer *required by
  the branch rule* is reset to pending if the diff changed; the approval of
  a reviewer who was merely added by hand is kept, unless a file rule needs
  them again. **[source]**. Consistent with **[measured]**: on pull request
  3 the agent, added by hand, stayed `APPROVED` on the old update after a
  push.
- **No head pin.** The merge call takes no expected commit. **[source]**
- **Labels.** A label must first exist as a server-wide label definition;
  none exist today **[measured]**. Anyone who may modify the pull request
  may add or remove a label **[source]**: its author included.
- **Reading the protection settings** needs more than an agent token: the
  project settings endpoint answers 403 to it **[measured]**.

Consequence: the forge can enforce "these paths need the human" and "one
agent other than the author must approve, and again after a push" without
any script of ours. It cannot enforce a label, and it cannot pin a head.

## 3. Options

| | A. Forge rules only | B. Harness only (`merge-pr.sh`) | C. Forge rules + harness (proposed) |
|---|---|---|---|
| Critical paths need the human | enforced by the server | refused by the script; a direct API merge passes | enforced by the server, refused earlier by the script |
| Author cannot self-approve | server | script | both |
| Approval is ours, on the current head, with a verdict body | no: any `APPROVED` record counts | yes | yes |
| Label `human-merge-required` stops an agent merge | no | yes | yes |
| Head pin | no | check-then-merge, a short race remains | same race, but a push also resets the required approval on the server |
| Survives a deliberate bypass by an agent | yes | no | yes for paths and for "another account approved" |
| Two lists of critical paths to keep in step | no (server only, invisible in git) | no (file only) | yes: file is the source, a check compares |
| Work | owner clicks, no code | medium | medium + owner clicks |

A alone loses the label, the verdict pairing and the audit trail in the
repository: the rule would live only in a settings page an agent cannot
read. B alone repeats the GitHub situation the fleet already names honestly
("a rule and defense-in-depth, not a security boundary"), but without the
forge boundary behind it. **C**: the forge is the boundary for the two
things it can enforce; the harness adds what it cannot.

## 4. Proposed shape

### 4.1 Source of truth for critical paths

One file in this repository, under `contracts/` (authority-root already, so
only a human merges a change to the list):

`contracts/critical-paths/v1/paths.toml`

```toml
label = "human-merge-required"

[repo.discovery]
paths = ["src/discovery/contract/**", "src/discovery/darkfactory/**", "…"]
```

Content: the table the owner approved on 2026-12-14 (LAN-first proposal,
section R11), nothing added. Keyed by repository name. The architecture
spec has no path yet; when it gets one, it is one line here.

### 4.2 Forge configuration (the owner's hands, once per project)

Applied by the owner in the OneDev UI from a printed checklist; an agent has
neither the right nor the task to change it.

1. Group `agents` with the agent accounts.
2. Branch protection on `master`:
   review requirement `group(agents):1`; required build `test`;
   one file protection per repository with the critical paths and reviewer
   `user(<owner>)`.
3. Label definition `human-merge-required`.
4. The owner's own accounts leave the unconditional required-reviewer seat.
   **Last step, after the acceptance of §7.**

A command `critical_paths.py render --repo <r>` prints the path patterns in
OneDev's syntax for pasting. `critical_paths.py check` compares the file
with the server; it needs a token that may read project settings, so the
owner runs it (§8, question 3).

### 4.3 Harness: `merge-pr.sh` on a OneDev origin

Same entry point, forge chosen by `origin` exactly as in `review-pr.sh`.
The GitHub path is untouched. On OneDev the script is a short separate
branch, because most of the GitHub path (App mode, approval branches,
`--approve-node`) has no meaning there and is refused by name.

Checks, in order, each a refusal with its own message:

1. Profile: token's account equals `ONEDEV_LOGIN`.
2. Pull request open, not work-in-progress; head = `--expect-head` if given.
3. Label `human-merge-required` present → exit 3, human merges.
4. Changed files (computed locally from the fetched head against the merge
   base) match a critical path → exit 3, and the label is added if missing.
5. A verdict exists: our comment with both markers for the **current** head,
   paired with an `APPROVED` record of an account that is neither the
   submitter nor (§8, question 1) the merging account.
6. No other reviewer is pending or requested changes.
7. Builds of the current head: the required job passed.
8. Re-read the head; if it moved, exit 5. Then `POST …/merge`.
9. Read back: status `MERGED`.

New forge-layer functions for this: `forge_pr_labels`, `forge_add_label`,
`forge_builds`, `forge_merge`. `forge_past_reviews` is reused as is.

### 4.4 The label

Set by the author at creation when the source (issue, ADR, TODO item)
carries it; added by the reviewing agent when it judges a change
architectural; added by the harness when paths match (4.3 step 4). It is a
signal and a harness stop, **not** the boundary: its author can remove it.
The boundary for paths is the file protection.

`review-pr.sh` gains one thing: a finding field the reviewer can set
("architectural: yes") makes the publishing step add the label.
**[unverified]** whether the kit's verdict schema has room for it without a
kit change; if not, this part waits for a kit wave.

## 5. Trade-offs and residual risk, stated plainly

- **Architecture in an ordinary code file** is caught only by the reviewing
  agent's judgment and the label. No path rule sees it. An agent that both
  misses it and merges is not stopped. Mitigation: none mechanical;
  the findings log records each miss.
- **Two agents, one operator.** "Another agent approved" is two accounts,
  not two independent minds; with one model behind both it is weaker still.
  The forge cannot tell. The owner already accepted reviewer ≠ author as the
  only identity rule.
- **Race between check and merge**: seconds. A push in that window resets
  the required approval on the server if the diff changed **[source]**,
  which closes most of it. Not measured.
- **Drift between the file and the server**: possible until `check` runs.
  When the file lists a path the server does not, the harness still
  refuses and only a direct API merge passes. The worse case is a new
  repository whose protection was never set up: the server then enforces
  nothing. `check` lists projects without a protection.
- **Direct merge through the API by an agent** skips the harness. For
  critical paths and for the approval of another account the server still
  refuses. For the label, the verdict body and the build of the *current*
  head (if the build rule is not strict), it does not.

## 6. Order of work

1. `contracts/critical-paths/v1/paths.toml` + `critical_paths.py`
   (`render`, `match <repo> <files…>`, `check`) + tests. No behaviour
   anywhere yet.
2. Owner applies §4.2 steps 1 to 3 on `discovery`, keeps himself required.
3. Forge-layer functions + the OneDev branch of `merge-pr.sh`, tests
   against the fake server (extended, as the review tests).
4. Acceptance, §7. Then §4.2 step 4.
5. Label from the reviewer's finding (after the kit question is answered).

Steps 1 and 3 touch authority-root paths: human merge.

## 7. Acceptance

No protection is tested by attempting a real forbidden merge.

- Path rule: open a pull request on `discovery` that touches a critical
  path; **read** that the server added the owner as a pending reviewer.
- Group rule: open an ordinary pull request with a chosen agent reviewer;
  read that no second agent was drafted and that the author is not listed.
- Stale approval: approve, push a change, read that the agent's record
  returned to pending (this is where **[source]** becomes **[measured]**).
- Harness refusals: `merge-pr.sh … --dry-run` on the critical pull request
  (exit 3), on an unapproved one, on one whose head moved after approval.
- One real agent merge of an ordinary, approved, green pull request, by the
  owner's command; read back `MERGED` and who merged.

## 8. Questions for the owner

1. **May the author's own account press merge** once another agent approved
   and the build is green, or must the merging account differ from the
   author too? Proposed: the author may. The decision of 2026-12-14 says
   "merged by an agent after another agent's approval" and the approval is
   the independent act; a third account adds a step and no information.
2. **Is a non-strict build enough?** The server can require the build of the
   merged result rather than of the branch head ("strict"). Proposed: strict
   on, at the cost of a rebuild after every merge to `master`.
3. **Who runs `critical_paths.py check`?** It needs a token that reads
   project settings. Proposed: the owner, by hand, after any change to the
   list; no such token is stored for agents.
4. **`discovery-toolkit`**: its branch protection was never verified.
   Include it in step 2, or keep the pilot to `discovery`?

**Answered by the owner on 2026-12-15: yes to all four proposals.** The
author's account may merge after another agent's approval; the build
requirement is strict; the owner runs `check` by hand; the first step covers
`discovery` only.

## 9. Out of scope, named so it is not lost

- Doorbell for OneDev review requests (reads the reviewer's pending
  records, calls `review-pr.sh`).
- One-call publish: the review call accepts a note that the server posts as
  a comment, so the verdict body could travel with the approval atomically
  instead of comment-then-record. Found in the live acceptance.
- The same critical-path check on GitHub, where `merge-pr.sh` already
  refuses authority-root paths and the label.

## 10. As built: step 3 (2026-12-15)

The merge on OneDev is `scripts/forge/onedev-merge.sh`, an entry point of its
own, and not a branch inside `merge-pr.sh` as §4.3 proposed. Reason: the
trust-chain check of the merge scripts (`tests/harness_trust.py`) accepts a
closed list of commands in `merge-pr.sh` and everything it sources, and
`test_shell_reads_authority_ssot_and_hardcodes_nothing` forbids naming a
protected path in it. A branch inside would have meant widening both checks
for `curl`, `mktemp` and the whole forge layer, that is, weakening the guard
of the GitHub merge to add another forge. `merge-pr.sh` is byte for byte
unchanged and still refuses a non-GitHub origin; a test pins that.

Trade-off, stated plainly: the new script is under authority-root (prefix
`scripts/forge/`), but it is **not** covered by the trust-chain check, which
knows only `merge-pr.sh` and `human-merge.sh`. It starts `python3 -I
critical_paths.py`, which is not under authority-root either, and reads
`contracts/critical-paths/`, which is. Putting `critical_paths.py` and the
new script under the same check is a decision for the owner, not taken here.

Differences from §4.3:

- Arguments and exit codes are those of `merge-pr.sh`, and 6. `--print-globs` and
  App mode are not offered.
- The merge strategy is not sent with the merge call: the server merges with
  the strategy stored on the pull request. The script refuses (2) when the
  flag and the stored strategy differ, and never changes it.
- Check 6: a pending reviewer is exit 2 (wait and retry), a request for
  changes is exit 3.
- Check 7: the build is read from `/pulls/{id}/current-builds` by job name
  (`MERGE_ONEDEV_JOB`, default `test`); the newest build of that job decides.
  Whether this is the build of the merge result is the server's rule
  (`requireStrictBuilds`), not something the script can see. A build that
  ended and is not green is exit 6 (3 until 2027-01-01): no human should
  merge it either, and the bell must tell the two apart.
- Check 8: a head that moved after the checks is exit 4, not 5: 5 stays "the
  caller's pin does not hold", as in `merge-pr.sh`.
- The verdict is strict: an APPROVED record on the latest update, by an
  account other than the submitter, and a comment of the same account with
  both the driver's marker and the line `onedev-review-verdict
  state=APPROVED` for the current head. An approval clicked in the UI does
  not let an agent merge.

Not measured, read from the server's source only: the routes
`/pulls/{id}/labels`, `/label-specs`, `/pull-request-labels`,
`/pulls/{id}/current-builds`, `/pulls/{id}/merge`,
`/pulls/{id}/delete-source-branch` and the shapes of their answers. The fake
server implements what the source says. The read-only ones are checked in
the acceptance of §7; the merge call only by the one real merge the owner
orders.

### 10.1 After a security review of the first commit

Fixed: the verdict of an account is its latest comment with a verdict line,
and a comment with two such lines is no verdict; right before the merge call
the script re-reads the head, the status, target branch and merge strategy,
the labels and the tip of the target branch, and merges nothing if any moved.

Left as it is, with the reason:

- **The build is not bound to the head by the script.** It trusts the
  server's "current builds" of the pull request. Which commit such a build
  carries under strict builds (the head or the merge preview) is not
  measured, and a check against an unmeasured field would either pass
  everything or refuse everything. To measure in the acceptance of §7; until
  then the required build on the forge is the only binding.
- **The authority-root list of devtools is not applied to the target
  repository.** On OneDev the per-repository list of critical paths plays
  that part; a repository missing from the list is refused. Approval
  branches belong to the strict pipeline on GitHub.
- **`CRITICAL_PATHS` can be pointed at another file through the
  environment**, as `merge-pr.sh` allows for its own list. Whoever controls
  the environment of the call can also call the merge API directly; the
  boundary is the file protection on the forge.
- **Any account other than the author may be the approver** (owner decision
  2026-12-14). Which accounts count is the forge's group rule.

### 10.2 Trust chain closed (owner decision 2026-12-15)

`scripts/forge/onedev-merge.sh` is the third entry point of the trust-chain
check. What it took:

- **Correction of §10.** It said the list `contracts/critical-paths/` was
  under authority-root. It was not, in either list: an agent-merged pull
  request could have emptied it. The check found this as soon as the script
  was added to it.
- The matcher and the list moved to `scripts/forge/critical_paths.py` and
  `scripts/forge/critical-paths/v1/paths.toml`. The prefix `scripts/forge/`
  is already in both protected lists, so nothing in those lists changed.
  Trade-off: the list no longer sits under `contracts/` with the other
  SSOT files. The alternative is one line (`contracts/critical-paths/`) in
  each of the two lists plus `critical_paths.py` itself; the owner can ask
  for the move back at that price.
- The OneDev layer is split: `onedev-api.sh` (profile, the API call, git
  with the token, shared facts) and `onedev.sh` (the review half, which
  sources the first). The merge sources only the API half, because the
  review half runs the kit's command line (`"$@"`), a form the check must
  keep refusing.
- The check got a per-entry command list (`ENTRY_COMMANDS`): `curl`,
  `mktemp`, `rm` and the forge functions are allowed in the OneDev entry and
  the files it sources, and remain an unrecognised launch in `merge-pr.sh`
  and `human-merge.sh`. Tests pin both directions.

Not covered, as before: the tests of the new script and of the matcher are
not authority-root (the tests of `merge-pr.sh` are not either).

### 10.3 File names git would quote (security review, 2026-12-15)

`git diff --name-only` prints a name with a non-ASCII byte, a quote or a
control character in C quotes, and such a line matched no critical path: a
file `profiles/ф.toml` would not have stopped an agent merge. The merge
script now asks for raw NUL-separated names (`-z`) and the matcher reads
them with `match --null`; `**` also covers a newline inside a name. Tests
build pull requests with such names.

Measured on the server the same day (read-only, agent token): the label
definition exists; `/pulls/{id}/labels` answers; `/pulls/{id}/current-builds`
returns `jobName`, `status`, `commitHash` and `refName`, and the build of a
pull request runs on `refs/pulls/<n>/merge`, the merge preview, not on the
head. So the script cannot bind the build to the head by comparing hashes;
the binding is the server's (§10.1).

### 10.4 Scope attestation counts as a verdict (live acceptance, 2026-12-15)

Found on the first real candidate, pull request 8 of `discovery` (docs
only): `review-pr.sh` published a scope attestation as an approval, with the
marker `ai-prosto-scope-review` and no `codex-terminal-review`, and the
merge script would have answered "no approving verdict". On GitHub such a
pull request is merged by an agent: the attestation closes the review step
together with the required checks. The OneDev script now accepts the
attestation marker for the current head in place of the verdict marker; the
pair with the account's approval record and our verdict line is still
required. A docs-only pull request is therefore merged without a model
review, as on GitHub; that is the rule of the scope router, not a new one.

### 10.5 First real agent merge (2026-12-15)

By the owner's command: pull request 8 of `discovery` on OneDev (docs only,
head `fe80a3bf`), approved by the reviewing agent with a scope attestation
and by the owner, build `test` green, merged by the author's agent account
through `scripts/forge/onedev-merge.sh`, exit 0, status read back `MERGED`,
squash commit `df425712` on `master`.

Measured by it: the whole chain of checks against the live server, the
merge call, the read-back. Before it, on probe pull requests: the group rule
picks an agent other than the submitter; the file protection adds the owner
on a critical path and only there; the script answers 2 on a pending
reviewer and 3 on a critical path.

Defect found by it: the merge call sent no body, the server takes the body
as the commit message, and the squash commit on `master` has an **empty
message**. It cannot be repaired without rewriting a protected branch and
stays as it is. The script now sends `<title> (#<number>)` and refuses a
pull request without a title.

Still not exercised live: the label being added by the script, a refusal on
a failed build, the re-reads catching a change, branch deletion.

### 10.6 After acceptance (2026-12-15)

The owner accepted the guard on 2026-12-15 and keeps the general rule at
`group(agents):1 user(<owner>)`: an agent merges only after the owner's
approval too. §4.2 step 4 (the owner leaves that seat) is not done and is
the owner's to do.

The **[unverified]** of §4.4 is answered: the kit's verdict schema
(`.github/codex/review-schema.json`, vendored from the review kit) is
closed. A finding has `kind` from `defect | file-missing` and
`additionalProperties: false` on both levels, so the reviewer has no place
to say "architectural". §6 step 5 therefore needs a kit wave first (a new
optional field or a new `kind`, re-vendored into every repository), and
`review-pr.sh` can add the label only after that. Until then the label
comes from the author and from the path match.

Since the list was written: the doorbell for OneDev review requests (§9)
is `scripts/forge/onedev-pending.sh` plus two flags of `doorbell.py`; the
checklist of §4.2 for the next project is
`docs/runbooks/onedev-project-setup.md`.

