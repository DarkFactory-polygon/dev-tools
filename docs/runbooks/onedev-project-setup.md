# Setting up a OneDev project for the merge guard

A checklist for the owner. Everything here is done by the owner's hands in
the OneDev UI; an agent has neither the right nor the task to change forge
settings. Design: `docs/superpowers/specs/2026-12-15-onedev-merge-guard-design.md`
§4.2. `discovery` was set up this way on 2026-12-15 and is the worked
example; the next project is `discovery-toolkit`.

## Already true for `discovery-toolkit` (read 2026-12-15, nothing to do)

- The project exists on the server as `DarkFactory-polygon/discovery-toolkit`
  and its `master` equals `master` on GitHub (`0782710b`).
- `.onedev-buildspec.yml` is on `master` with the job `test`.
- The critical paths of the repository are listed in
  `scripts/forge/critical-paths/v1/paths.toml`.
- The group `agents` and the label definition `human-merge-required` are
  server-wide and exist.

## To do in the UI

Project **discovery-toolkit**, Settings, Branch Protection, add a rule:

| Field | Value |
|---|---|
| Branches | `master` |
| Applicable Users | `anyone` |
| Prevent Forced Push, Prevent Deletion | on |
| Required Reviewers | `group(agents):1 user(<owner login>)` while the owner stays on every pull request; `group(agents):1` after that |
| Required Builds | `test` |
| Require Strict Pull Request Builds | `Yes` |
| File Protections, Paths | the line printed by the command below |
| File Protections, Reviewers | `user(<owner login>)` |

The path line, to paste as it is:

```sh
python3 scripts/forge/critical_paths.py render discovery-toolkit
```

On 2026-12-15 it prints:

```text
DISCOVERY-BRIEF-CONTRACT.md gate_check.py .claude/skills/discovery-interview/contract.md .claude/skills/discovery-interview/frames/** profiles/** scripts/review/** .github/codex/** .onedev-buildspec.yml .github/workflows/** .github/CODEOWNERS
```

Two things learned on `discovery`:

- Press save on the rule and reopen it. A change of "Required Reviewers"
  did not take effect once until it was saved again.
- "Applicable Users" set to `anyone except user(<owner>)` exempts the owner
  from the whole rule. `anyone` is the value that protects the branch from
  everybody.

## Check, by the owner

The comparison of the list with the server needs a token that may read
project settings, so an agent cannot run it:

```sh
python3 scripts/forge/critical_paths.py check discovery-toolkit \
    --project-id 8 --env-file <owner env file>
```

## Acceptance, by an agent, on the owner's word

No protection is tested by attempting a forbidden merge. An agent opens two
small pull requests and **reads** what the server did:

- an ordinary one: one agent other than the author is assigned, and the
  owner only if the general rule names the owner;
- one that touches a critical path: the owner is assigned.

Then `scripts/forge/onedev-merge.sh discovery-toolkit <number> --dry-run`
on both: exit 3 with the critical path named on the second. The probes are
discarded afterwards.

## What this does not cover

- An agent clone of the project with `origin` on OneDev next to the one of
  `discovery` (`FLEET_ROOT`). It does not exist yet; an agent makes it.
- The reviewing agent's env file: the same one as for `discovery`.
