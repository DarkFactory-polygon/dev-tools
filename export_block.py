#!/usr/bin/env python3
"""Export a reviewed tree from the LAN forge to the release remote, one commit.

The LAN forge (OneDev) holds the full history; the release remote (GitHub)
receives curated blocks. An export is one commit on top of the release branch
whose content at the exported paths equals the source commit, with trailers
that say where it came from:

    Export-Source: <forge project path>
    Export-Source-Commit: <full sha on the LAN forge>
    Export-Evidence: <build or review reference>

`make` writes that commit (it never pushes); `verify` re-reads the trailers
and compares content, so the provenance claim is checked, not trusted.
Stdlib-only, Python 3.11.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

TRAILER_SOURCE = "Export-Source"
TRAILER_COMMIT = "Export-Source-Commit"
TRAILER_EVIDENCE = "Export-Evidence"
ALL_PATHS = (".",)


class ExportError(Exception):
    """An export could not be made or did not verify."""


def main(argv: list[str] | None = None) -> int:
    """Run the CLI; return a process exit code."""
    args = _parse_args(argv)
    repo = Path(args.repo)
    paths = tuple(args.path) or ALL_PATHS
    try:
        if args.command == "make":
            sha = make_export(
                repo,
                source=args.source,
                base=args.base,
                source_name=args.source_name,
                evidence=args.evidence,
                subject=args.subject,
                paths=paths,
            )
            print(sha)
        else:
            source = verify_export(repo, commit=args.commit, paths=paths)
            print(f"ok: {args.commit} matches {source}")
    except ExportError as err:
        print(f"export_block: {err}", file=sys.stderr)
        return 1
    return 0


def make_export(
    repo: Path,
    *,
    source: str,
    base: str,
    source_name: str,
    evidence: str,
    subject: str,
    paths: tuple[str, ...] = ALL_PATHS,
) -> str:
    """Create the export commit on top of `base`; return its sha.

    The commit is only written to the object store. The caller decides which
    branch points at it and whether it is pushed.
    """
    source_sha = _git(repo, "rev-parse", "--verify", f"{source}^{{commit}}")
    base_sha = _git(repo, "rev-parse", "--verify", f"{base}^{{commit}}")
    tree = _export_tree(repo, base_sha, source_sha, paths)
    if tree == _git(repo, "rev-parse", f"{base_sha}^{{tree}}"):
        raise ExportError("nothing to export: base already matches the source")
    message = (
        f"{subject}\n\n"
        f"{TRAILER_SOURCE}: {source_name}\n"
        f"{TRAILER_COMMIT}: {source_sha}\n"
        f"{TRAILER_EVIDENCE}: {evidence}\n"
    )
    return _git(repo, "commit-tree", tree, "-p", base_sha, "-m", message)


def verify_export(
    repo: Path, *, commit: str, paths: tuple[str, ...] = ALL_PATHS
) -> str:
    """Check that `commit` equals its declared source at `paths`.

    Returns the source sha. Raises `ExportError` when a trailer is missing,
    the source commit is not available locally, or the content differs.
    """
    trailers = read_trailers(repo, commit)
    for key in (TRAILER_SOURCE, TRAILER_COMMIT, TRAILER_EVIDENCE):
        if not trailers.get(key):
            raise ExportError(f"{commit}: trailer {key} is missing")
    source_sha = trailers[TRAILER_COMMIT]
    present = _run(repo, "cat-file", "-e", f"{source_sha}^{{commit}}")
    if present.returncode != 0:
        raise ExportError(f"source commit {source_sha} is not in this repository")
    diff = _run(repo, "diff", "--quiet", source_sha, commit, "--", *paths)
    if diff.returncode != 0:
        raise ExportError(f"{commit} differs from source {source_sha} at {paths}")
    return source_sha


def read_trailers(repo: Path, commit: str) -> dict[str, str]:
    """Return the trailers of `commit` as a mapping."""
    out = _git(repo, "show", "-s", "--format=%(trailers:only,unfold)", commit, "--")
    pairs = (line.split(":", 1) for line in out.splitlines() if ":" in line)
    return {key.strip(): value.strip() for key, value in pairs}


def _export_tree(
    repo: Path, base_sha: str, source_sha: str, paths: tuple[str, ...]
) -> str:
    """Tree of `base_sha` with `paths` replaced by their state in the source."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        _git(repo, "read-tree", base_sha, env=env)
        _git(repo, "rm", "-rfq", "--cached", "--ignore-unmatch", *paths, env=env)
        listed = _git(repo, "ls-tree", "-r", "-z", source_sha, "--", *paths)
        if listed:
            _git(repo, "update-index", "-z", "--index-info", env=env, stdin=listed)
        return _git(repo, "write-tree", env=env)


def _git(
    repo: Path,
    *args: str,
    env: dict[str, str] | None = None,
    stdin: str | None = None,
) -> str:
    done = _run(repo, *args, env=env, stdin=stdin)
    if done.returncode != 0:
        raise ExportError(f"git {args[0]} failed: {done.stderr.strip()}")
    return done.stdout.strip("\n")


def _run(
    repo: Path,
    *args: str,
    env: dict[str, str] | None = None,
    stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        input=stdin,
        env={**os.environ, **(env or {})},
        check=False,
    )


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=".", help="path to the git repository")
    sub = parser.add_subparsers(dest="command", required=True)
    make = sub.add_parser("make", help="write the export commit, print its sha")
    make.add_argument("--source", required=True, help="reviewed commit to export")
    make.add_argument("--base", required=True, help="release branch tip")
    make.add_argument("--source-name", required=True, help="forge project path")
    make.add_argument("--evidence", required=True, help="build or review ref")
    make.add_argument("--subject", required=True, help="commit subject line")
    verify = sub.add_parser("verify", help="check an export commit")
    verify.add_argument("--commit", required=True, help="export commit to check")
    for command in (make, verify):
        command.add_argument(
            "--path", action="append", default=[], help="exported path (repeatable)"
        )
    return parser.parse_args(argv)


if __name__ == "__main__":
    sys.exit(main())
