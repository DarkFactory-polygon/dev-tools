# review-pr.sh on a second forge: OneDev adapter — design

Status: draft. Implementation follows only after the owner merges this spec.
`review-pr.sh` is a harness path: the agent neither reviews nor merges the
pull requests that implement it; the owner does.

## 1. Goal

`sh review-pr.sh <repo> <pr>` publishes a verdict on a pull request of a
repository whose `origin` is the LAN forge (OneDev), from the agent's own forge
account, with the same budget, stop rule, dedup and trust boundary as on
GitHub.

Done when a pull request of `discovery` on OneDev
gets an approve and a request-changes from an agent account through the
standard two-step flow, a second run on the same head publishes nothing, and
the existing `review-pr.sh` tests pass unchanged for GitHub.

Out of scope: `merge-pr.sh` (on OneDev a human merges), `attest-vendor.sh`,
`accept-pr`, the runner's S6/S7, moving any repository to OneDev.

## 2. What the script asks of a forge

`review-pr.sh` is forge-neutral except for five operations (lines of
`origin/master` at the time of writing):

| # | Operation | GitHub today |
|---|---|---|
| F1 | actual login of the publishing profile | `gh api user` (376) |
| F2 | PR facts: state, head sha, base ref, author | `gh pr view` (383, 481) |
| F3 | fetch the PR head into `refs/review/pr-<N>` | `git fetch origin +pull/<N>/head` (396) |
| F4 | past reviews of the agent with their bodies | `gh api pulls/<N>/reviews` (871) |
| F5 | publish approve / request-changes / comment with a body | `gh pr review` (499) |

The kit, the fingerprint, the budget journal, the scope router and the verdict
file do not talk to a forge.

## 3. Options considered

| | A. Forge layer inside the harness, chosen by `origin` | B. A separate `review-pr-onedev.sh` | C. Mirror OneDev PRs to GitHub and review there |
|---|---|---|---|
| Rules (budget, stop rule, dedup) | one copy | two copies that drift | one copy |
| Change to the harness path | five call sites move behind functions | none | none |
| Identity of author and reviewer on the LAN forge | kept | kept | lost: GitHub sees one account |
| LAN-only code leaves the LAN before review | no | no | yes, defeats the purpose |

Chosen: **A**. B loses when a rule changes in one copy only, which is the
failure this harness already had with duplicated barriers. C loses outright.
A loses if OneDev stays at one repository: then reviewing it by hand is
cheaper than this change (the owner's call, see §9).

## 4. Shape

`scripts/forge/github.sh` and `scripts/forge/onedev.sh` each define the same
five functions (`forge_login`, `forge_pr_facts`, `forge_fetch_head`,
`forge_past_reviews`, `forge_publish`). `review-pr.sh` sources exactly one.

The choice is made from the `origin` URL of the target clone and a closed map
in `contracts/forge-hosts/v1/hosts.env` (host → `github` | `onedev`). There is
no flag and no environment variable for it: an agent must not be able to point
a review of a GitHub PR at another forge's rules. An unknown host is a refusal
(exit 2). Both files and the map are harness paths and authority-root.

`forge_past_reviews` returns one normalized shape (author login, state, body,
commit) so the marker regexes, the inheritance rule and the stop rule stay
where they are and read both forges the same way.

**Step 1** moves the GitHub calls behind the functions with no behaviour
change; the existing tests are the proof. **Step 2** adds OneDev. Two pull
requests, both merged by the owner.

## 5. OneDev facts (measured 2026-12-14, v17.2.11)

Measured on `DarkFactory-polygon/discovery` (pull requests 1 and 2) with agent
tokens that have "Has Owner Permissions". Such a token carries exactly its
account's rights; a token with its own project list cannot be used here,
because that list may only name projects the account manages.

- `GET /~api/users/me` returns `id`, `name`, `fullName` of the token's account.
- A pull request is opened with `POST /~api/pulls` (`targetProjectId`,
  `sourceProjectId`, `targetBranch`, `sourceBranch`, `title`, `description`,
  `mergeStrategy`, `reviewerIds`); the submitter is the token's account.
- An update is `{id, headCommitHash, date, requestId}`. Approve and
  request-for-changes are posted against an update id, so the forge binds a
  verdict to a head.
- A review record is `{updateId, requestId, userId, status}`. **It has no
  body.** A requested review is `{updateId: null, status: PENDING}`; an
  approval is `{updateId: <id>, status: APPROVED}`.
- A PR comment is `{id, date, content, userId, requestId}`.
- `GET /~api/pulls?query=open and to be reviewed by me` lists the PRs that
  wait for the token's account.
- PR refs are `refs/pulls/<N>/head`, `/merge` and `/build`. A repository
  imported from GitHub also carries GitHub's `refs/pull/<N>/head`; the adapter
  uses only the OneDev form.
- Every reviewer on the PR, required by branch protection or added by hand,
  must approve or be removed before a merge. Required reviewers are recomputed
  when the PR is updated, not when the rule is created.
- Project settings and other users' profiles answer 403 to an agent.

Not measured: whether a push removes an approval record or changes its status
(§6 holds in both cases).

## 6. Mapping

**F5 and the marker.** The verdict body with the marker
`<!-- codex-terminal-review head=<sha> fp=<fp> -->` is published as a PR
comment; then the review is posted against the update whose `headCommitHash`
equals the reviewed head. Order: comment first, review second. If the review
call fails, the comment is deleted and the run exits 2; if that deletion
fails too, the comment stays, and it is harmless because of the pairing rule.

**F4, pairing rule.** A past verdict exists only as a pair: a comment by the
agent account carrying a strict marker for head H, and a review record by the
same `userId` on an update whose head is H. The state comes from the review
record, never from the comment text. A marker comment without its review
record is ignored (not a verdict, charges nothing, blocks nothing). A review
record without a marker comment is a verdict without a fingerprint: it counts
for the stop rule and is never inherited.

**Stop rule after a push.** OneDev withdraws the approval when the content
changes; the harness must not read that as "no approve yet". The stop rule
therefore reads the marker comments, which survive the reset: a strict marker
by the agent paired with a review record on any earlier update, or a marker
whose review record was reset, both count as "a verdict was published on this
PR". A new round after that needs `--budget-override`, as on GitHub.
Whether a reset removes the record or changes its status is to be measured in
step 2; the rule above holds in both cases.

**Draft and comment-only mode.** `mode = "test"` (one account, verdict as a
comment) is not offered on OneDev: accounts are separate there, which is the
reason to use it.

## 7. Identity (F1)

The script refuses to publish unless the profile's actual login equals the
configured one; a wrong profile would post an "independent" review from the
author. On OneDev this is the same check with `GET /~api/users/me`.

- The agent's env file holds `ONEDEV_SERVER_URL`, `ONEDEV_ACCESS_TOKEN` and
  `ONEDEV_LOGIN`. The file is selected by the configured agent, as the `gh`
  profile is today. The harness compares `ONEDEV_LOGIN` with `name` from
  `/users/me` before any paid call and refuses on a mismatch (exit 2).
- The numeric `id` from the same answer is compared with `submitterId` of the
  PR for the "reviewer is not the author" refusal.
- After the review is posted, the harness reads the review records back and
  requires one with that `id` on the reviewed update; otherwise exit 2.

The check earned its place on the first day: a token file prepared for one
agent held another agent's token, and `/users/me` showed it.

Deployment rules: an agent account holds no role above Code Writer, because
its token inherits the account; agent tokens are never administrator tokens.

## 8. Tests

- Step 1: the existing `review-pr.sh` tests, unchanged, green.
- Step 2: a fake OneDev (HTTP stub in `tests/`, like `forge_fake.py`) covering:
  publish approve and request-changes; second run on the same head publishes
  nothing; marker comment without a review record is not a verdict; approve,
  push, run again → exit 6; configured login differs from `/users/me` → exit 2 before
  any paid call; read-back mismatch → exit 2; unknown host → exit 2; a GitHub
  `origin` never loads the OneDev file.
- Live acceptance on `discovery`, by the owner's command, recorded in
  `docs/evidence/`.

## 9. Decisions

Decided by the owner on 2026-12-14:

- A second repository moves to OneDev: `discovery` (done; the first two pull
  requests there were authored by one agent account, reviewed by another and
  merged by the owner, and exported to GitHub as one commit).
- Token and expected login live in one per-agent env file (§7).
- **Who may publish verdicts:** any agent account the operator selects. The
  harness enforces only "the reviewer is not the submitter". "Reviewer from
  another vendor than the author" is a rule of assignment, not of the harness.
- **The human as required reviewer:** only for critical pull requests, those
  that change architecture or contracts. Everything else is to pass on an
  agent review and a green build once agent review runs automatically.

Further decisions of the same day, all outside this adapter:

- Critical = a change to the architecture spec, including its approval (the
  spec does not exist yet), or to a contract between repositories, modules or
  agents.
- A critical pull request is labelled at creation; the issue, ADR or TODO item
  it originates from carries the same label.
- An agent may merge a non-critical pull request after another agent's
  approval.

A label set by the author is a declaration, so it needs a check the author
does not control: a path rule on the forge if OneDev has one (not verified on
17.2.11), otherwise a build job that fails when a critical path changes without
the label. The reviewing agent may add the label itself. The draft list of
critical paths for `discovery` and `discovery-toolkit` and the open points
(no architecture spec path yet; a guard for agent merges on OneDev, as
`merge-pr.sh` is on GitHub) are in section R11 of the LAN-first proposal; they
get their own spec.

## 10. Owner's idea: a command-line review loop (2026-12-14)

An agent that finished its work
runs one script with the PR and the reviewers' settings; reviewers run in
turn and return the work when needed, like spec-runner tasks.

Weak points of the idea as stated:

- The author chooses its reviewers and their settings. That removes the
  separation the rest of the fleet keeps: the reviewed side must not configure
  the review.
- One long process holds the author's session while paid reviews run, and a
  crash loses the place in the loop.
- An unbounded "return until clean" loop is what the paid-round budget was
  introduced to stop (nine rounds on one PR).

Proposed form that keeps what the idea is for:

1. `request-review <pr>`: the only thing the author runs. It sets the reviewer
   on the forge from a policy file the author cannot edit (reviewer by vendor,
   never the submitter) and exits.
2. The doorbell sees the request and runs `review-pr.sh` (already built).
3. A third doorbell event, "changes requested on a PR I submitted", wakes the
   author with the published findings; the author pushes and runs
   `request-review` again.
4. The loop is bounded by the existing budget: one full round and one targeted
   recheck; after that the PR goes to the owner.

State lives on the forge, so a crash loses nothing. The idea as stated wins
when one operator sits at one machine and wants the result in one sitting;
then a synchronous wrapper over steps 1 and 2 is enough and no daemon is
needed. Separate spec once this one is merged.

## 11. As built (step 2, 2026-12-15)

Differences from the sections above, with the reason for each.

- **No host map.** §4 planned `contracts/forge-hosts/v1/hosts.env`. Built
  instead: a GitHub origin is matched first by the same literal patterns as
  before; any other origin is accepted only if it is a project of the server
  named in the reviewer's env file (`REVIEW_ONEDEV_ENV`). A review of a GitHub
  pull request still cannot be routed to another forge's rules, the LAN
  address stays out of the repository, and there is no second list to keep in
  step with the env file.
- **A verdict line of our own.** OneDev 17.2.11 (source,
  `DefaultPullRequestReviewService.reconcileReviews`) answers the question §6
  left open: a push sets the reviewer's record back to `PENDING` and keeps
  its update, so the earlier state is gone from the forge. `forge_publish`
  therefore appends `<!-- onedev-review-verdict state=<S> head=<sha> -->` to
  the comment. The state is read from the record while it stands on that
  head; from the line only when the head is no longer current. A line on the
  current head without its record is a failed publish and is not a verdict.
  This is the one place where state comes from text the agent wrote; it can
  only restrict the agent's own next round.
- **One record per reviewer.** The forge refuses a review on anything but the
  latest update (HTTP 406), which is the head binding; `forge_publish` also
  checks it itself and reads the record back.
- **A sixth function, `forge_git`.** The driver's refresh of the base branch
  needs the token on a private server. The token is passed in the environment
  of that one git call and in a curl config on stdin, never in an argument
  list and never to the kit or the reviewer process.
- **The budget ledger is keyed by forge**, so that same-named projects on two
  forges do not share a budget.
- **The clone's `origin` must be the OneDev project.** A clone whose `origin`
  is GitHub and whose OneDev remote has another name is reviewed as GitHub.
  For the live acceptance: a separate clone, or `FLEET_ROOT` pointing at a
  directory of OneDev-origin clones.

Measured against the live server, read-only, with the author's own token:
`forge_login`, `forge_pr_facts` (including the own-pull-request refusal),
`forge_pr_facts head`, `forge_past_reviews` on a pull request without
verdicts. Not exercised live: creating a comment, approve and
request-for-changes, deleting a comment. Those are the live acceptance of §8
and need the owner's command.

## 12. Live acceptance, round 1 (2026-12-15)

`discovery` pull request 3 on OneDev, author `claudebot`, reviewer `codex`,
one paid call, `--dry-run --write-verdict` then `--use-verdict`.

Held: the profile check, the head fetch, the comment with both markers, the
review record `APPROVED` on the reviewed update, the read-back.

Two defects, both invisible to the fake, both fixed with a regression test:

1. **The kit asked the operator for a password.** Its freshness probe
   (`git ls-remote`) runs without the token by design. `forge_kit` now runs
   the kit with terminal prompts off and no credential helper; the probe
   reports "not checked".
2. **A second comment of two quote characters.** The approve endpoint reads
   its body as a raw note, not as JSON, and posts a non-blank note as a
   comment. The call now has no body. The fake server now behaves like the
   real one here.

Not yet exercised live: request-for-changes, the stop rule after a push,
taking a comment back after a failed review call.

## 13. Live acceptance, round 2 (2026-12-15)

Same pull request after a fix commit, with both fixes of §12 merged.

Held: no password prompt; one comment, no stray one; `--targeted` with
`--budget-override` published an approval whose record moved to the new
update; the verdict header names the narrowed range and the override.

Measured, and it corrects §11: after the push the agent's record stayed
`APPROVED` on the old update. The server resets an approval only for a
reviewer its branch rule requires; a reviewer added by hand keeps it
(`reconcileReviews`). The pairing rule already handled both cases. The stop
rule (exit 6 on a plain run) was reported by the operator, not observed by
the author of this note.

Still not exercised live: request-for-changes, taking a comment back.

