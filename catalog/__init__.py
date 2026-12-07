"""Agent-readable tool catalog (DF-025 in `darkfactory-vault`).

`tools.generated.yaml` is written only by `python -m catalog generate` from the
code of the project's repositories; `tools.overlay.yaml` carries the authored
contract of every entry (when to use it, side effects, cost, who may run it).
`python -m catalog check` fails when either file drifts from the code.
"""
