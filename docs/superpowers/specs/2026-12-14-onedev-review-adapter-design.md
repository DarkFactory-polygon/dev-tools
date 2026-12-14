# review-pr.sh on a second forge: OneDev adapter — design

Status: draft. Implementation follows only after the owner merges this spec.
`review-pr.sh` is a harness path: the agent neither reviews nor merges the
pull requests that implement it; the owner does.

## 1. Goal

`sh review-pr.sh <repo> <pr>` publishes a verdict on a pull request of a
repository whose `origin` is the LAN forge (OneDev), from the agent's own forge
account, with the same budget, stop rule, dedup and trust boundary as on
GitHub.

Done when a pull request of the pilot repository `discovery-toolkit` on OneDev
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

## 5. OneDev facts (measured 2026-12-14, v17.2.11, pilot PR 1, read-only)

- A review record is `{updateId, requestId, userId, status}`. **It has no
  body.**
- A PR comment is `{id, date, content, userId, requestId}`.
- An update is `{id, headCommitHash, date, requestId}`; approve and
  request-for-changes are posted against an update id, so a verdict is bound
  to a head by the forge itself, and a push resets the approval.
- `GET /~api/users/me` answers 403 to an agent (service account) token.
- `GET /~api/pulls?query=open and to be reviewed by me` works with an agent
  token.
- Read from the OneDev source, not exercised: creating a comment is refused
  unless the comment's `userId` is the token's own user (or the token is an
  administrator).

Not verified: the name of the PR head ref for F3. Until it is, F3 fetches the
head commit by sha (taken from the latest update) — this needs the server to
allow fetching a reachable sha, to be checked in step 2.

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
author. On OneDev an agent token cannot read its own profile.

Owner's proposal (2026-12-14): keep the token and the expected identity in one
per-agent secret, so there is nothing to compare. Adopted, with one addition,
because a pairing in a file is a declaration, and the failure it must catch is
exactly a wrong token in the right file.

- The agent's env file holds `ONEDEV_ACCESS_TOKEN`, `ONEDEV_LOGIN` and
  `ONEDEV_USER_ID` (the numeric id, entered by the owner from the admin UI).
  The file is selected by the configured agent, as the `gh` profile is today.
- The forge checks the pairing for us: the marker comment is created with
  `userId = ONEDEV_USER_ID`, and OneDev refuses it when the token belongs to
  another user. So the first write of a publication fails closed before any
  verdict exists.
- After the review is posted, the harness reads the review records back and
  requires one with `userId = ONEDEV_USER_ID` on the reviewed update;
  otherwise exit 2 with a named reason.

Limit: an administrator token passes the comment check under any `userId`.
An agent token must not be an administrator; the read-back catches the
mismatch after the fact, not before. This is a deployment rule; step 2 states
it in the README.

Alternative rejected: regular user accounts instead of service accounts. The
owner found no difference except e-mail and password login, and nothing
measured says a regular account can read its own profile through a token.

The PR author for the "author is not the reviewer" refusal comes from
`submitterId` of the PR compared with `ONEDEV_USER_ID`.

## 8. Tests

- Step 1: the existing `review-pr.sh` tests, unchanged, green.
- Step 2: a fake OneDev (HTTP stub in `tests/`, like `forge_fake.py`) covering:
  publish approve and request-changes; second run on the same head publishes
  nothing; marker comment without a review record is not a verdict; approve,
  push, run again → exit 6; comment refused for a foreign `userId` → exit 2 and
  no review; read-back mismatch → exit 2; unknown host → exit 2; a GitHub
  `origin` never loads the OneDev file.
- Live acceptance on the pilot repository, by the owner's command, recorded in
  `docs/evidence/`.

## 9. Open questions for the owner

1. Is a second repository going to move to OneDev? If not, stop after this
   spec.
2. `ONEDEV_USER_ID` for each agent account has to be entered by the owner; the
   agents cannot read it.
3. The agent account that reviews on OneDev: the fleet has one reviewer login
   on GitHub (`ai-prosto`). On OneDev there are three agent accounts. Which of
   them may publish verdicts, and is "reviewer vendor differs from author
   vendor" a rule the harness enforces or a rule of assignment?

## 10. Owner's answers and a proposed review loop (2026-12-14)

**Second repository.** The owner wants one moved. Proposed: `discovery`. It
pairs with `discovery-toolkit`, which is already on OneDev, its pack is about
1 MiB, and none of the review or merge machinery of the fleet lives in it.
Cost: its four GitHub workflows (`python`, `governance`, `vendor-drift`,
`vendor-integrity`) need a `.onedev-buildspec.yml` equivalent before branch
protection can require a build.

**Who may publish verdicts** is a rule, not a forge setting. OneDev already
decides whose approval counts through the branch protection's reviewer list.
The harness enforces only "the reviewer is not the submitter" (§7). "Reviewer
from another vendor than the author" is a rule of assignment: whoever requests
the review picks the reviewer by it.

**`ONEDEV_USER_ID`.** The owner sees only Login Name and Full Name in the
account form. If the id cannot be read from the admin page address, the
harness can learn it read-only: a review requested from an account appears in
`GET /pulls/{id}/reviews` as a record with that account's `userId`.

**Owner's idea: a command-line review loop.** An agent that finished its work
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

## 11. Measured after the tokens were recreated (2026-12-14, supersedes parts of §5–§7)

The first agent tokens carried their own project list (the deleted pilot
project). A token's project list can only name projects its owner manages, so
an agent with the Code Writer role can pick none. The tokens were recreated
with "Has Owner Permissions", which gives a token exactly its account's rights.

- `GET /~api/users/me` now answers 200 with `id`, `name`, `fullName` for every
  agent token. **F1 is therefore the same check as on GitHub**: the actual
  login must equal the configured one, before anything is published. The env
  file keeps `ONEDEV_LOGIN`; `ONEDEV_USER_ID` and the forge-side trick with the
  comment's `userId` (§7) are not needed. The read-back of the review record
  after publication stays as a cheap second check.
- This check already caught a real fault on the day it started working: the
  file meant for one agent held another agent's token.
- F3: OneDev's own pull request refs are `refs/pulls/<N>/head`, `/merge` and
  `/build` (seen on PR 1 of `discovery`). Repositories imported from GitHub
  also carry GitHub's `refs/pull/<N>/head`; the adapter uses only the OneDev
  form.
- A requested review appears as `{updateId: null, userId, status: PENDING}`
  and the PR shows up in the reviewer's `to be reviewed by me` query.
- Opening a PR: `POST /~api/pulls` with `targetProjectId`, `sourceProjectId`,
  `targetBranch`, `sourceBranch`, `title`, `description`, `mergeStrategy`,
  `reviewerIds`; the submitter is the token's account.

Deployment rule that replaces the administrator caveat of §7: an agent account
holds no role above Code Writer, because its token inherits the account.
