"""Check the vault's findings against `finding/v1` (devtools#21, DF-024).

    uv run --frozen python -m findings.check --vault <vault checkout> [--base <ref>]

Checks every `findings/F-*.md`: schema, id equal to the file name, unique ids,
`duplicate_of` pointing at an existing finding, and `_occurrences.jsonl`
lines. With `--base` (a git ref of the vault, e.g. `origin/main` on a PR) it
also checks what a PR may not do: change a fact field of an existing
finding, delete a finding, or rewrite earlier occurrence lines.

Output: one line per violation, `<path>: <message>`. Exit 0 — clean,
1 — violations, 2 — the vault or the base ref cannot be read.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

from findings import schema

FINDINGS_DIR = "findings"
OCCURRENCES = "_occurrences.jsonl"
SKIP = {"README.md"}


class CheckError(Exception):
    """The input cannot be read: exit 2."""


def check(vault: Path, base: str | None = None) -> list[str]:
    """All violations in `vault`; with `base`, also those against that ref."""
    root = vault / FINDINGS_DIR
    if not root.is_dir():
        raise CheckError(f"{root}: no findings directory")
    out: list[str] = []
    metas: dict[str, dict] = {}
    for path in sorted(root.glob("*.md")):
        if path.name in SKIP:
            continue
        rel = f"{FINDINGS_DIR}/{path.name}"
        try:
            meta = dict(schema.parse(_read(path)).meta)
        except schema.FindingError as exc:
            out.append(f"{rel}: {exc}")
            continue
        out += [f"{rel}: {v}" for v in schema.violations(meta)]
        fid = meta.get("id")
        if fid != path.stem:
            out.append(f"{rel}: id {fid!r} differs from the file name")
        if isinstance(fid, str):
            if fid in metas:
                out.append(f"{rel}: id {fid} is used twice")
            metas[fid] = meta
    for fid, meta in metas.items():
        target = meta.get("duplicate_of")
        if isinstance(target, str) and target not in metas:
            out.append(f"{FINDINGS_DIR}/{fid}.md: duplicate_of {target} does not exist")
    occ = root / OCCURRENCES
    head_occ = _read(occ) if occ.is_file() else ""
    out += _occurrence_lines(head_occ)
    if base is not None:
        out += _against_base(vault, base, root, head_occ)
    return out


def _read(path: Path) -> str:
    """File text; unreadable or not UTF-8 is a `CheckError` (exit 2)."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CheckError(f"{path}: cannot be read: {exc}") from exc


def _occurrence_lines(text: str) -> list[str]:
    out = []
    rel = f"{FINDINGS_DIR}/{OCCURRENCES}"
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            out.append(f"{rel}:{n}: not JSON")
            continue
        if not (
            isinstance(item, dict)
            and isinstance(item.get("fingerprint"), str)
            and item["fingerprint"]
            and isinstance(item.get("source"), str)
            and item["source"]
            and schema.aware_time(item.get("observed_at"))
        ):
            out.append(
                f"{rel}:{n}: needs fingerprint, source and observed_at with a timezone"
            )
    return out


def _against_base(vault: Path, base: str, root: Path, head_occ: str) -> list[str]:
    _git(
        vault,
        "rev-parse",
        "--verify",
        "--quiet",
        f"{base}^{{commit}}",
        missing_ok=False,
    )
    out = []
    names = _git(vault, "ls-tree", "--name-only", f"{base}:{FINDINGS_DIR}")
    for name in names.splitlines() if names is not None else []:
        rel = f"{FINDINGS_DIR}/{name}"
        if name == OCCURRENCES:
            old = _git(vault, "show", f"{base}:{rel}") or ""
            if not head_occ.startswith(old):
                out.append(f"{rel}: earlier lines changed; occurrences are append-only")
            continue
        if not name.endswith(".md") or name in SKIP:
            continue
        if not (root / name).is_file():
            out.append(f"{rel}: deleted; a finding is never removed (use status)")
            continue
        old_text = _git(vault, "show", f"{base}:{rel}")
        try:
            old = schema.parse(old_text or "").meta
            new = schema.parse(_read(root / name)).meta
        except schema.FindingError:
            continue  # reported by the head check, or the base was already broken
        out += [
            f"{rel}: fact field {k} changed" for k in schema.changed_facts(old, new)
        ]
    return out


def _git(vault: Path, *args: str, missing_ok: bool = True) -> str | None:
    """`git -C vault …` stdout; a failure is `None` (a path absent at the ref)
    unless `missing_ok` is false, then it is a `CheckError`."""
    done = subprocess.run(
        ["git", "-C", str(vault), *args], capture_output=True, text=True, check=False
    )
    if done.returncode == 0:
        return done.stdout
    if missing_ok:
        return None
    raise CheckError(f"git {' '.join(args)}: {done.stderr.strip() or done.returncode}")


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="findings.check", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument("--vault", type=Path, required=True, help="vault checkout")
    parser.add_argument(
        "--base", help="git ref to check a PR against (e.g. origin/main)"
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        problems = check(args.vault, args.base)
    except CheckError as exc:
        print(f"findings.check: {exc}", file=sys.stderr)
        return 2
    for line in problems:
        print(line)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
