"""Repository facts and the vault check against them (no model call).

    uv run --frozen python -m kbfacts render --workspace <ws> [--manifest M] [--out FILE]
    uv run --frozen python -m kbfacts check  --workspace <ws> --vault <vault> [--manifest M]
                                             [--report FILE] [--history FILE] [--k N]

`render` reads the version, GitHub location, default branch, last commit and
CI workflows of every manifest repository from its clone at `<ws>/<git_dir>`
and writes them as a markdown page marked `generated: true`.

`check` compares the vault notes with the same facts. It lists the lines that
state another version or location, apart from notes that declare themselves
history and lines waived in `kbfacts/waivers.toml`, and it reports what a
search of the vault offers for one question per fact. `--history` appends the
counts of the run as one JSON line, so a weekly run shows a trend.

Exit 0 — nothing to review, 1 — lines to review, 2 — the input cannot be read.
"""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from datetime import date
from pathlib import Path

from kbfacts import check, facts

HERE = Path(__file__).resolve().parent
MANIFEST = HERE.parent / "release-manifest.toml"
WAIVERS = HERE / "waivers.toml"


def main(argv: list[str] | None = None) -> int:
    """Run one subcommand; see the module docstring for the exit codes."""
    parser = argparse.ArgumentParser(
        prog="kbfacts", description=__doc__.splitlines()[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("render", "check"):
        command = commands.add_parser(name)
        command.add_argument("--workspace", type=Path, required=True)
        command.add_argument("--manifest", type=Path, default=MANIFEST)
        command.add_argument("--date", default=date.today().isoformat())
    commands.choices["render"].add_argument("--out", type=Path)
    commands.choices["check"].add_argument("--vault", type=Path, required=True)
    commands.choices["check"].add_argument("--waivers", type=Path, default=WAIVERS)
    commands.choices["check"].add_argument("--report", type=Path)
    commands.choices["check"].add_argument("--history", type=Path)
    commands.choices["check"].add_argument("--k", type=int, default=8)
    args = parser.parse_args(argv)
    try:
        repos = facts.collect(args.workspace, args.manifest)
        if args.command == "check" and not args.vault.is_dir():
            raise OSError(f"no vault at {args.vault}")
        waived = check.read_waivers(args.waivers) if args.command == "check" else set()
    except (OSError, KeyError, tomllib.TOMLDecodeError) as error:
        print(f"kbfacts: cannot read the input: {error}", file=sys.stderr)
        return 2
    if args.command == "render":
        page = facts.render(repos, args.date)
        if args.out:
            args.out.write_text(page, encoding="utf-8")
        else:
            sys.stdout.write(page)
        return 0
    notes = check.read_notes(args.vault)
    found = check.scan(notes, repos, waived)
    asked = check.retrieve(notes, repos, args.k)
    text = check.report(args.date, found, asked)
    if args.report:
        args.report.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    counts = check.summary(args.date, found, asked)
    if args.history:
        with args.history.open("a", encoding="utf-8") as log:
            log.write(json.dumps(counts) + "\n")
    return 1 if counts["review"] else 0


if __name__ == "__main__":
    sys.exit(main())
