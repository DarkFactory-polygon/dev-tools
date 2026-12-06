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

## Re-run after PR #37 (fixes for A and B)

devtools master `3d7ede7c` (PR #37 merged), same host, claude 2.1.337,
`claude:sonnet`, same cache, `--steward-root ../steward` (kit commit
`33a301ff` per review-eval's `run.json`; df-eval's `steward_rev` still names
the installed package `68f46a9b`). The runs ran under a pty, so the budget
prompt saw a terminal.

### R1. Three cases in one `--out`, budget 0.10

```bash
make df-eval ARGS='run --suite review --variant claude:sonnet \
  --corpus ../steward/eval/corpus --cache ~/.cache/df-eval/review-cache \
  --steward-root ../steward --out ~/df-eval-runs/review-claude-sonnet-v2 \
  --cases andrei-shtanakov.steward-130,andrei-shtanakov.steward-152,andrei-shtanakov.steward-156 \
  --budget-usd 0.10'
```

Exit 0. `cases_run`: all three. `spent_usd` 0.040886, `unpriced_calls` 0,
`overrun` false, `stopped_by` null. Per-case cost from `usage.json`: 0.015020
+ 0.017879 + 0.007987 = 0.040886, which **matches `spent_usd` exactly**. The
calls cost less than in the first run (prompt cache), so they stayed under
0.10 and the budget prompt **did not fire** in R1. R2 covers the prompt.
Metrics: `valid_verdict_rate` 3/3, `blocking_recall` 0/1 (the steward-130
major was missed again), `false_block_rate` 0/3.

Bugs A and B are fixed: one review-eval run covers all cases, and costs are read.

### R2. Stop path, budget 0.01, answer `y`

```bash
make df-eval ARGS='run --suite review --variant claude:sonnet \
  --corpus ../steward/eval/corpus --cache ~/.cache/df-eval/review-cache \
  --steward-root ../steward --out ~/df-eval-runs/review-claude-sonnet-stop \
  --cases andrei-shtanakov.steward-152,andrei-shtanakov.steward-156 \
  --budget-usd 0.01'
```

The prompt fired once after the first case: `Budget 0.01 USD exceeded
(spent 0.02). Stop now? [y/N]`; the answer was `y`. The run stopped after
one case: `cases_run` [steward-152], `spent_usd` 0.017677 (= usage.json),
`overrun` true, `stopped_by` "human". `run.json` has `finished: null` (a
resumable partial run). After exit, `ps` shows no review-eval, local.sh or
`claude -p` processes left.

**But the exit code is 2, not 0** (bug D below). After the stop, df-eval
ran `review-eval metrics`, which refused the unfinished run:
`run.json: прогон не завершён (finished отсутствует)`.

R1 + R2 spend: about 0.059 USD.

### Bugs still open (not fixed in this PR)

**C. `evals/__main__.py:226`: `kit_under_test` is always null.** It reads
`run.json["kit_under_test"]`, but review-eval writes the kit provenance under
`kit` (commit, sha256 of local.sh, prompt, schema, threshold, …). R1 and R2
passed `--steward-root` and still got `null`.

**D. `evals/review.py:175`/`182`: a human stop exits 2.** Line 175 sets
`code = 0` ("a human stop is a partial run, not a failure"), but line 182
still runs `review-eval metrics` on the unfinished run. review-eval refuses
it with exit 2, and `max()` makes that the df-eval exit code. Fix options:
skip metrics after a stop, or ignore their exit code then.

### R3. Continue path, budget 0.001, answer `n`

R1 never crossed its budget, so R3 tests the `N` answer: the same command
with `--out ~/df-eval-runs/review-claude-sonnet-continue`, `--cases
andrei-shtanakov.steward-152,andrei-shtanakov.steward-156` and
`--budget-usd 0.001`. The prompt fired once (`Budget 0.00 USD exceeded
(spent 0.06). Stop now? [y/N]`), the answer was `n`, and it did not ask
again. Exit 0. `cases_run` has both cases, `spent_usd` 0.066993 (=
usage.json), `overrun` true, `stopped_by` null. **Pass.**

Nit: the message prints a 0.001 budget as `0.00` (`.2f` in
`evals/budget.py:48`).

Total spend for the re-run (R1–R3): about 0.126 USD. The whole acceptance
cost about 0.30 USD.

### Updated gaps

- Resuming the R2 partial run was not tried.
- `compare` was still not run live.

## Final checks after PR #38 (fixes for C, D and the nit)

devtools master `07cad5c1` (PR #38 merged), same host, claude 2.1.337,
`claude:sonnet`, same cache, `--steward-root ../steward`, pty as before.

### F1. Resume the R2 partial run, budget 1

The R2 command again, into `~/df-eval-runs/review-claude-sonnet-stop`,
with `--budget-usd 1`. Exit 0, no prompt. Only steward-156 ran. review-eval
metrics ran (the artifacts were rewritten), and `run.json` now has
`finished: 2026-12-06T19:13:26Z`. `df-eval.json`: `cases_run`
[steward-156], `spent_usd` 0.070945 (= steward-156 `usage.json`),
`overrun` false, `stopped_by` null, `kit_under_test.commit` `33a301ff…`
(**C fixed**). **Pass.**

Observation: the resume overwrites `df-eval.json`, so the record of the R2
stop (`stopped_by: human`, 0.0177 USD for steward-152) is gone from the run
dir. The per-case `usage.json` files still have both costs.

### F2. Stop path again, budget 0.001, answer `y`

New `--out ~/df-eval-runs/review-claude-sonnet-stop2`, cases steward-152 and
steward-156. Prompt: `Budget 0.001 USD exceeded (spent 0.0546). Stop now?
[y/N]` (**nit fixed**). The answer was `y`, followed by
`df-eval: stopped; resume with the same command and --out …/review-claude-sonnet-stop2`.
**Exit 0** (**D fixed**). `cases_run` [steward-152], `spent_usd` 0.054609
(= usage.json), `overrun` true, `stopped_by` "human", kit not null,
`run.json` `finished: null`. No review-eval, local.sh or `claude -p`
processes were left. **Pass.**

### F3. Compare

```bash
make df-eval ARGS='compare ~/df-eval-runs/review-claude-sonnet-v2 \
  ~/df-eval-runs/review-claude-sonnet-stop \
  --corpus ../steward/eval/corpus --cache ~/.cache/df-eval/review-cache'
```

Exit 0. It accepted the different case sets (3 vs 2) and compared the
common ones: `n_common_cases: 2, n_pairs: 2`, same kit `33a301ff` and corpus
digest on both sides, both variants `ok`. `false_block_rate` 0/2 vs 0/2;
`blocking_recall` and `precision_lower_bound` n/a (no gold defects in the
common cases); `cost_usd_mean_per_case` 0.013 vs 0.044 (diff +0.031,
CI [-0.000, 0.063]). It also printed
`df-eval: run B is partial: missing cases are missing, not failures`,
which is wrong (bug E).

**E. `evals/__main__.py:261`: a resumed, complete run is reported as
partial.** compare flags a run when `cases_run != cases`. After a resume,
`cases_run` holds only that call's cases (`evals/review.py:177`, `done` is
built from `seen - before`), so run B (`cases` [152, 156], `cases_run`
[156], `finished` set, both results present) looks partial. Possible fixes:
build `cases_run` from all results in the run dir, or check partiality via
`run.json` `finished` and the result files.

### Spend

F1 0.0709 + F2 0.0546 = about 0.126 USD (compare makes no model calls).
The whole acceptance (all sections) cost about 0.42 USD.

### Remaining gaps

- Bug E (above).
- After a resume, `df-eval.json` no longer records the earlier stop or its
  spend (observation under F1).
- The edge-triage suite still has no cases (no edge-check journals on this host).
