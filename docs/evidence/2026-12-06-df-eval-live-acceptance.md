# df-eval live acceptance (slice 3), 2026-12-06

Issue: devtools#25. Spec: `docs/superpowers/specs/2026-12-06-df-eval-design.md`.
This is a record of paid live runs. Transcripts and per-case stdout are not
included; only exit codes, counts and the `df-eval.json` fields.

## Environment

| Field | Value |
|---|---|
| host | `EPGETBIW050F` (macOS 27.2.1) |
| devtools HEAD | `f9b97eea` (master after `git pull --ff-only`) |
| claude | `2.1.337 (Claude Code)` |
| steward rev recorded by df-eval | `68f46a9b2e5c` |
| skills_sha256 | `cdfe7854…6ab6` |
| variant | `claude:sonnet` |

`uv sync --frozen --group governance` succeeded. The Claude Code command
sandbox blocked the uv cache and the claude config, so the uv, claude and
`make df-eval` commands ran outside it; this does not affect the results.

## Step 1. Sync

`git switch master && git pull --ff-only && uv sync --frozen --group governance`:
exit 0, HEAD `f9b97eea`.

## Step 2. Cost field check (edge-triage argv)

The argv is the one built by `claude_json_agent` (`evals/edge_triage.py:196`),
with the prompt on stdin:

```bash
echo "reply ok" | claude -p --safe-mode --tools "" --model haiku --output-format json
```

Exit 0. Every flag was accepted by claude 2.1.337. The JSON has
`result` = `"ok"` and `total_cost_usd` = `0.00053949` (plus `type: result`,
`subtype: success`, `is_error: false`). **Pass.**

## Step 3. Review suite

Cache: `review-eval corpus materialize --corpus ../steward/eval/corpus
--cache ~/.cache/df-eval/review-cache --workspace-root ..` exited 0. All 26
objects came from the local `../steward` checkout; no network was needed.

Cases picked for size (all `adjudicated`): `steward-130` (defective, 1 major,
7 lines), `steward-152` (clean, 12 lines), `steward-156` (clean, 24 lines).

### 3a. The run as specified: exit 2

```bash
make df-eval ARGS='run --suite review --variant claude:sonnet \
  --corpus ../steward/eval/corpus --cache ~/.cache/df-eval/review-cache \
  --out ~/df-eval-runs/review-claude-sonnet \
  --cases andrei-shtanakov.steward-130,andrei-shtanakov.steward-152,andrei-shtanakov.steward-156 \
  --budget-usd 5'
```

- Case 130 ran: outcome `verdict`, 0 findings, real cost 0.0696 USD in
  `usage.json`.
- Case 152 was refused by review-eval with exit 2: the out dir's `run.json`
  manifest names only case 130, and adding another case to it needs `--rerun`
  or a new `--out`.
- df-eval stopped (code ≥ 2) and wrote `df-eval.json`: `exit_code: 2`,
  `cases_run: [steward-130]`, `spent_usd: 0.0`, `unpriced_calls: 1`,
  `overrun: false`.

**Fail**, caused by bug A below. `spent_usd: 0.0` is wrong too (bug B).

### 3b. Workaround: one `--out` per case

To still check the other two cases, each ran in its own directory
(`--budget-usd 2`, same variant, cache and corpus):

| Case | class | exit | outcome | findings | real cost (usage.json) | df-eval `spent_usd` / `unpriced_calls` |
|---|---|---|---|---|---|---|
| steward-130 (3a) | defective, 1 major | 2 (run) | verdict | 0 | 0.0696 | 0.00 / 1 |
| steward-152 | clean | 0 | verdict | 0 | 0.0547 | 0.00 / 1 |
| steward-156 | clean | 0 | verdict | 0 | 0.0476 | 0.00 / 1 |

review-eval metrics (`metrics.json`, status `ok` for every dir):
`valid_verdict_rate` 1/1 for each case; case 130 `blocking_recall` 0/1
(the gold major on TODO.md:776 was missed); cases 152 and 156
`false_block_rate` 0/1. With n=3 this proves only that the pipeline works, not
anything about review quality.

## Step 4. Edge-triage seed: skipped

No `edge-decisions.jsonl` exists on this host (searched the workspace and
`~` to depth 7), so no cases were drafted and the paid run did not happen.
`make df-eval ARGS='cases'` exits 0: `0 edge-triage cases, 0 draft`.

## Spend

About 0.17 USD in total: 0.0005 for step 2 and 0.172 for the three review calls.
df-eval itself reported 0.00 for each run (bug B).

## Bugs found (not fixed in this PR)

**A. `evals/review.py:96`: one-case-per-call delegation breaks review-eval's
run manifest.** `run()` calls `review-eval run … --out OUT --cases <one>` once
per case into the same `OUT`. review-eval records the first call's case set in
`OUT/run.json` and refuses any later call with a case outside it unless
`--rerun` is passed (steward
`src/steward/review_eval/runner.py:1029`). So any `--cases` list or full corpus with more than one case fails with
exit 2 on the second case. The unit tests mock `execute` and do not catch this.

**B. `evals/review.py:60`: cost is read from the wrong path.** `usage_path`
in `result.json` is relative to the run directory
(`cases/<case>/<variant>/<rep>/usage.json`, written by steward
`runner.py:716` as `_relative(usage_out, out_dir)`), but `_cost` joins it to
`result.parent`. The file is never found, so every call counts as unpriced,
`spent_usd` stays 0 and `--budget-usd` can never trip. The fixture in
`tests/test_df_eval.py:74` writes `usage_path: "usage.json"` next to
`result.json`, which matches the code but not review-eval.

## Open gaps

- Bugs A and B block a multi-case review run and any budget enforcement on it.
- The edge-triage suite has no cases: it needs real edge-check journals and
  owner adjudication before it can run live.
- `compare` was not exercised live (needs two runs of the same case set, which
  bug A prevents in one dir).
- `kit_under_test` is `null` in every `df-eval.json` (no `--steward-root`
  was passed); the run used the installed steward package.
