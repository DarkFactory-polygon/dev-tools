# df-eval: regression evals with a soft budget — design

Status: draft (devtools#25). Decisions: DF-024 D5–D7 in `darkfactory-vault`.
Implementation follows only after the owner merges this spec.

## 1. Goal

One command answers: "did this change of model, harness, skill, script or
prompt make a DarkFactory agent step worse on cases we already know?".

Done when (#25): the `review` and `edge-triage` suites run through `df-eval`,
and `df-eval compare A B` prints per-case regressions between two variants.

Out of scope for v1: the `gate-repair` and `execute` suites, the CI check that
a skills/prompts PR carries an eval report (DF-024 D7, later step).

## 2. Options considered

| | A. Thin runner, `review` delegated to steward `review-eval` | B. One generic runner in devtools for all suites | C. Everything inside steward |
|---|---|---|---|
| Review suite | reuses 9.6k lines of `review-eval` as is: corpus, matcher, adjudication queue, `compare` | re-implements matcher, id registry and metrics; two sources of truth for review quality | as A |
| edge-triage suite | devtools-owned, next to `lite/edge_triage.py` | same | steward would evaluate devtools code it does not own |
| Coupling | devtools calls the `review-eval` CLI of the steward version pinned in `uv.lock` | none | devtools logic moves into steward |
| Cost of change | a new suite = one adapter module | a new suite = adapter, but review must be rewritten first | review-eval would need a plugin layer |

**Choice: A.** It is the only option where the review suite exists on day one,
and it keeps each suite next to the code it measures (steward owns review,
devtools owns edge-triage).

A loses to B if steward's `review-eval` CLI changes its run-directory format
often: every change breaks the adapter. Signal to revisit: two adapter fixes
caused by steward changes within one quarter.

## 3. Interface

```
df-eval run --suite review|edge-triage --variant H:M[:E]
            --repeat N --out DIR [--cases id,…] [--budget-usd X]
            [--corpus DIR]            # review: steward's eval/corpus (operator path)
df-eval compare DIR_A DIR_B           # per-case regressions, exit 1 if any
```

Exit codes follow `review-eval`: 0 success; 1 a run happened but there are
regressions, unexpected outcomes or an open adjudication queue; 2
configuration; 3 mechanical failure.

One run directory holds exactly one variant, so `compare DIR_A DIR_B`
always compares two variants and each manifest names one (PR #32 review).

`make df-eval ARGS='…'` is the Make alias. The code lives in `evals/`. Entry point: `python -m evals`.

## 4. Suites

### 4.1 `review` — delegated

`df-eval run --suite review` calls `review-eval run` of the installed steward
(`uv run --group governance review-eval …`) with the same `--variant`,
`--repetitions`, `--cases`, `--out`, then `review-eval metrics`. It is ONE
`review-eval run --jobs 1` over all chosen cases: review-eval's `run.json`
declares the case set of its first call and refuses a later top-up with any
other case, so one call per case into one `--out` fails from the second case
(live acceptance 2026-12-06). The budget is checked as each `result.json`
appears; a human stop sends SIGINT to review-eval's process group and leaves a
partial run that review-eval can resume (df-eval then exits 0 and skips
`review-eval metrics`, which refuses an unfinished run). `usage_path` in `result.json` is
relative to the run directory, not to the result. `compare`
delegates to `review-eval compare`. df-eval adds only the run manifest (§5)
and the budget (§6), reading cost from `review-eval`'s own `cost_status` /
usage sidecars. The corpus path is an operator argument: devtools code does
not resolve paths outside its tree (DF-021 D1).

### 4.2 `edge-triage` — devtools-owned

Unit under test: `lite.edge_triage.triage(findings, nodes, bases, prior, agent)`
— a pure function of its inputs plus one agent call, with no tools.

Case file `evals/edge-triage/cases/<id>.yaml`, schema `edge-triage-case/v1`:

```yaml
schema: edge-triage-case/v1
case_id: ET-0001                    # never reused; registry evals/edge-triage/_ids.txt
source: run:<run_id> | finding:F-YYYY-NNNN | manual
input:                              # frozen bytes, by value
  findings: [...]                   # edge_journal.Finding fields
  nodes: {<file>: <text>}
  bases: {<file>: <text>}
  prior: []                         # edge_journal.Decision rows
expected:                           # the mechanical oracle, per finding number
  - finding: 1
    kind: fix | decision
    must_not_remove: [FR-03]        # optional: ids no option may remove
annotation: {status: draft | adjudicated, adjudicated_by: github:<login>}
```

A case passes when every expected `kind` matches and no option removes a
protected id. Only `adjudicated` cases count; drafts are reported separately.
The id registry copies `review-eval`'s discipline: append-only, an id is never
reused, a changed `input` under an old id is refused.

The agent is built from the variant (`claude` only in v1; other harnesses are
refused with a named reason). It runs `claude -p --safe-mode --tools ""
--model M --output-format json` so the cost of each call is read from the
result instead of guessed (the `total_cost_usd` field is an assumption to
verify on the installed CLI before implementation).

Initial corpus: known-good cases from journals of past `dfl` runs plus cases
promoted from findings (§7). The owner adjudicates each case once.

## 5. Variant fingerprint

Every run writes `manifest.json`:

- `variant`: harness, harness version (`claude --version`), model id, effort;
- `skills_sha256`: digest of `.claude/skills/` and `skills/` trees (sorted
  paths + bytes);
- `prompts_sha256`: digest of the prompt sources the suite reads
  (`lite/` prompt templates for edge-triage; the steward kit prompt blob for
  review, taken from `review-eval`'s own run manifest);
- `repos`: devtools `HEAD`, steward version from `uv.lock`;
- `corpus_digest`, `cases`, `repeat`, `budget_usd`, `spent_usd`, `overrun`;
- `calls`: one record per call into the run directory (a stop and its
  resume are two calls); `cases_run`, `spent_usd`, `unpriced_calls` and
  `overrun` at the top sum over all calls, `stopped_by` is the last call's;
- `complete`: for review, review-eval's `run.json` has `finished`; for
  edge-triage, every asked case has run. `compare` calls a run partial only
  when `complete` is false.

`compare` refuses (code 2) when the two runs differ in anything but the
variant and the trees: comparing two corpora is not a regression check.

## 6. Soft budget (owner decision, DF-024 D6)

- `--budget-usd X` is optional; without it nothing is limited and the
  manifest records `budget_usd: null`.
- Spend is summed after each case from measured cost. Calls with unknown cost
  add nothing and are counted in `unpriced_calls`; the manifest names them.
- When the spend crosses X: on a terminal, df-eval prints the spend and asks
  `Budget X exceeded (spent Y). Stop now? [y/N]`. The default answer is to
  continue. Without a terminal it prints the warning, continues and records
  `overrun: true`. df-eval never stops a run by itself.
- A stopped run is a valid partial run: the manifest says `stopped_by: human`,
  and `compare` treats its missing cases as missing, not as failures.

## 7. Cases from findings

A finding becomes a case only when (DF-024 D5): its cause is `confirmed`, the
behaviour depends on an LLM, its input can be frozen and the oracle is
mechanical. The finding's `regression` field moves `candidate` →
`case:<suite>/<case_id>` in the same vault PR that the owner merges; the case
file carries `source: finding:F-…`. df-eval does not edit the vault.

## 8. compare output

Per suite and variant: pass rate with numerator/denominator; then per case:
`regressed` (pass → fail), `fixed` (fail → pass), `flaky` (mixed across
repeats), `missing`. With `--repeat N > 1`, a case regresses only when its
pass count drops by more than one repeat (single-run noise is not a
regression; threshold chosen, not derived).

## 9. Risks

- Small corpora: 13 review cases today, edge-triage starts near zero; pass
  rates will be noise for a while. Per-case verdicts carry the early signal.
- Every run costs money; the budget only warns.
- Adjudication load lands on the owner; draft cases do not count until then.
- `review-eval` format drift (see §2 condition).

## 10. Slices

1. `evals/` runner, manifest, soft budget, `review` delegation, `compare` for
   review; tests with a fake `review-eval`.
2. `edge-triage` suite: case schema, registry, oracle, claude-json agent;
   tests with a fake agent. Two adjudicated seed cases from past runs.
3. Live acceptance: one paid run of each suite on two variants and a
   `compare` printed into `docs/evidence/`.
