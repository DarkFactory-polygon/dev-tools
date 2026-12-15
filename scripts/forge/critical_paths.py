#!/usr/bin/env python3
"""Critical paths: which changed files make a pull request need the human.

The list is `scripts/forge/critical-paths/v1/paths.toml`, keyed by repository
(design `docs/superpowers/specs/2026-12-15-onedev-merge-guard-design.md`).
Three commands, none of which writes anywhere:

    match  <repo> [file ...]   print the files that match (stdin if none given;
                               --null: stdin is NUL-separated, for `git diff -z`);
                               exit 1 when at least one matches, 0 when none
    render <repo>              print the patterns as one space-separated line,
                               the form the OneDev file-protection field takes
    check  <repo> --project-id N --env-file F [--branch master]
                               compare the list with the file protections of
                               the OneDev project; exit 1 on any difference

`check` reads the project settings, which an agent token may not: it is the
owner's command, run with the owner's own env file (`ONEDEV_SERVER_URL`,
`ONEDEV_ACCESS_TOKEN`). The file is parsed, never executed, and the token is
sent only in a request header to that server.

Exit codes: 0 clean, 1 a finding (a match, a difference), 2 usage or an
unreadable input. Stdlib-only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
CONTRACT = ROOT / "scripts/forge/critical-paths/v1/paths.toml"
EXIT_CLEAN, EXIT_FINDING, EXIT_USAGE = 0, 1, 2
Fetch = Callable[[str, str], object]


class CriticalPathsError(Exception):
    """An input that cannot be read or does not have the expected shape."""


def main(argv: list[str] | None = None, fetch: Fetch | None = None) -> int:
    """Run one command; `fetch` replaces the HTTP call in tests."""
    args = _parse_args(argv)
    try:
        patterns = load_patterns(args.repo, args.contract)
        if args.command == "render":
            print(" ".join(patterns))
            return EXIT_CLEAN
        if args.command == "match":
            hits = matching(_files(args), patterns)
            print("\n".join(_printable(h) for h in hits), end="\n" if hits else "")
            return EXIT_FINDING if hits else EXIT_CLEAN
        url, token = read_env_file(args.env_file)
        setting = (fetch or fetch_json)(
            f"{url}/~api/projects/{args.project_id}/setting", token
        )
        findings = compare(patterns, setting, args.branch)
    except CriticalPathsError as err:
        print(f"critical_paths: {err}", file=sys.stderr)
        return EXIT_USAGE
    for finding in findings:
        print(finding)
    return EXIT_FINDING if findings else EXIT_CLEAN


def _files(args: argparse.Namespace) -> list[str]:
    """Names to match: arguments, else stdin by line, or NUL-separated.

    `--null` is for `git diff --name-only -z`: without `-z` git prints a name
    with a non-ASCII byte, a quote or a control character in C quotes
    (`"dir/\\321\\204.py"`), and such a line matches no pattern.
    """
    if args.files:
        return args.files
    if args.null:
        raw = sys.stdin.buffer.read().split(b"\0")
        return [name.decode("utf-8", "surrogateescape") for name in raw if name]
    return [line.strip() for line in sys.stdin if line.strip()]


def _printable(name: str) -> str:
    """A name that is safe to print even when its bytes are not UTF-8."""
    return name.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


def load_patterns(repo: str, contract: Path = CONTRACT) -> list[str]:
    """The patterns of one repository, in file order."""
    try:
        data = tomllib.loads(contract.read_text())
    except (OSError, tomllib.TOMLDecodeError) as err:
        raise CriticalPathsError(f"cannot read {contract}: {err}") from err
    entry = data.get("repo", {}).get(repo)
    if entry is None:
        raise CriticalPathsError(
            f"repository '{repo}' has no entry in {contract.name}: "
            "an unlisted repository is not 'no critical paths', it is unknown"
        )
    patterns = entry.get("paths")
    if not isinstance(patterns, list) or not all(
        isinstance(p, str) and p and " " not in p for p in patterns
    ):
        raise CriticalPathsError(f"'{repo}': paths must be non-empty strings")
    return patterns


def matching(files: Iterable[str], patterns: Iterable[str]) -> list[str]:
    """The files that match at least one pattern, in input order."""
    compiled = [pattern_regex(p) for p in patterns]
    return [f for f in files if any(rx.fullmatch(f) for rx in compiled)]


def pattern_regex(pattern: str) -> re.Pattern[str]:
    """`**` crosses directories, `*` and `?` do not; the rest is literal."""
    parts = re.split(r"(\*\*|\*|\?)", pattern)
    wild = {"**": ".*", "*": "[^/]*", "?": "[^/]"}
    # DOTALL: a file name may hold a newline, and `**` must cover it too.
    return re.compile("".join(wild.get(p, re.escape(p)) for p in parts), re.DOTALL)


def compare(patterns: list[str], setting: object, branch: str) -> list[str]:
    """Differences between the list and the project's file protections."""
    protections = (
        setting.get("branchProtections") if isinstance(setting, dict) else None
    )
    if not isinstance(protections, list):
        raise CriticalPathsError("project settings carry no branchProtections list")
    mine = [
        p
        for p in protections
        if isinstance(p, dict)
        and p.get("enabled", True)
        and branch in str(p.get("branches", "")).split()
    ]
    if not mine:
        return [f"no enabled branch protection names '{branch}'"]
    findings: list[str] = []
    protected: set[str] = set()
    for protection in mine:
        for rule in protection.get("fileProtections") or []:
            paths = str(rule.get("paths", "")).split()
            if "user(" not in str(rule.get("reviewRequirement") or ""):
                findings.append(f"no named reviewer on: {' '.join(paths)}")
            protected.update(paths)
    findings += [
        f"not protected on the forge: {p}" for p in patterns if p not in protected
    ]
    findings += [
        f"protected on the forge, not in the list: {p}"
        for p in sorted(protected - set(patterns))
    ]
    return findings


def read_env_file(path: Path) -> tuple[str, str]:
    """Server URL and token from a KEY=value file; the file is not executed."""
    try:
        lines = path.read_text().splitlines()
    except OSError as err:
        raise CriticalPathsError(f"cannot read the env file: {err}") from err
    values = dict(
        line.split("=", 1) for line in lines if "=" in line and not line.startswith("#")
    )
    try:
        url = values["ONEDEV_SERVER_URL"].strip().strip("'\"").rstrip("/")
        token = values["ONEDEV_ACCESS_TOKEN"].strip().strip("'\"")
    except KeyError as err:
        raise CriticalPathsError(f"the env file has no {err.args[0]}") from err
    if not url.startswith(("http://", "https://")) or not token:
        raise CriticalPathsError("the env file has an empty URL or token")
    return url, token


def fetch_json(url: str, token: str) -> object:
    """GET a JSON document with the token in a header."""
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return json.load(response)
    except (OSError, ValueError) as err:
        raise CriticalPathsError(f"cannot read {url}: {err}") from err


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--contract", type=Path, default=CONTRACT)
    commands = parser.add_subparsers(dest="command", required=True)
    match = commands.add_parser("match")
    match.add_argument("repo")
    match.add_argument("files", nargs="*")
    match.add_argument("--null", action="store_true", help="stdin is NUL-separated")
    commands.add_parser("render").add_argument("repo")
    check = commands.add_parser("check")
    check.add_argument("repo")
    check.add_argument("--project-id", type=int, required=True)
    check.add_argument("--env-file", type=Path, required=True)
    check.add_argument("--branch", default="master")
    return parser.parse_args(argv)


if __name__ == "__main__":
    sys.exit(main())
