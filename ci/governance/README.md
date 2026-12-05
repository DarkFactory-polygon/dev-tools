# Governance gate (ADR-ECO-004 D5)

The reusable workflow `.github/workflows/governance-gate.yml` and its scripts
live here since 2026-12-05 (DF-002 D5, devtools#4). They were moved from
`andrei-shtanakov/ai-orchestrators-workspace@9a25f97` (`ci/governance/`),
which is outside the project.

| Gate | Rule | Script | Maturity |
|---|---|---|---|
| authority-root guard | GOV-009 / I2 | `authority_root_guard.py` | advisory, `--strict` blocks |

Dropped with the move:

- GOV-003 "no `_cowork_output` in runtime code" (`no_cowork_in_runtime.py`):
  the project has no such folder.
- The meta-enforcer of caller pins (`check_caller_pins.py`, `caller-policy.toml`)
  and the umbrella-only manifest check: they served the old fleet.

A caller in another repository of the project pins the workflow by commit SHA
and passes the same SHA as `gate-ref`; see the header of the workflow.
