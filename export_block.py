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
and compares content, so the provenance claim is checked, not trusted. The
trailers are written by whoever made the commit, so `verify` also requires
two refs the caller trusts: the reviewed branch fetched from the LAN forge
(the source must be on it) and the current release tip (the export must sit
directly on it, and must not roll back the export recorded below it).

The release receives content only through exports: both commands refuse to
go on when the release tip no longer equals the previous export's source at
the exported paths, because the next export would silently erase that change.
Stdlib-only, Python 3.11.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

TRAILER_SOURCE = "Export-Source"
TRAILER_COMMIT = "Export-Source-Commit"
TRAILER_EVIDENCE = "Export-Evidence"
ALL_PATHS = (".",)
_CANONICAL_KEYS = {
    key.casefold(): key for key in (TRAILER_SOURCE, TRAILER_COMMIT, TRAILER_EVIDENCE)
}
FULL_SHA = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")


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
            source = verify_export(
                repo,
                commit=args.commit,
                trusted_ref=args.trusted_ref,
                release_ref=args.release_ref,
                source_name=args.source_name,
                paths=paths,
            )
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
    _check_release_state(repo, base_sha, source_sha, paths)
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
    repo: Path,
    *,
    commit: str,
    trusted_ref: str,
    release_ref: str,
    source_name: str | None = None,
    paths: tuple[str, ...] = ALL_PATHS,
) -> str:
    """Check that `commit` equals a reviewed source commit at `paths`.

    Nothing is taken from the candidate on trust. Its only parent must be the
    tip of `release_ref`; the declared source must be a full sha reachable
    from `trusted_ref`; the latest export recorded under `release_ref` must
    have a source the new source contains (no rollback) and the release
    must still equal that source at `paths` (no drift); its tree must be
    exactly the release tip with `paths` taken from the source, so nothing
    rides along outside the exported paths. `source_name`, when given, must
    match the `Export-Source` trailer. Returns the source sha; raises
    `ExportError` otherwise.
    """
    release_tip = _git(repo, "rev-parse", "--verify", f"{release_ref}^{{commit}}")
    if _git(repo, "rev-parse", f"{commit}^@").split() != [release_tip]:
        raise ExportError(f"{commit} is not a single commit on top of {release_ref}")
    trailers = read_trailers(repo, commit)
    for key in (TRAILER_SOURCE, TRAILER_COMMIT, TRAILER_EVIDENCE):
        if not trailers.get(key):
            raise ExportError(f"{commit}: trailer {key} is missing")
    if source_name is not None and trailers[TRAILER_SOURCE] != source_name:
        raise ExportError(f"{commit}: {TRAILER_SOURCE} is not {source_name}")
    source_sha = trailers[TRAILER_COMMIT]
    if not FULL_SHA.fullmatch(source_sha):
        raise ExportError(f"{commit}: {TRAILER_COMMIT} is not a full sha")
    present = _run(repo, "cat-file", "-e", f"{source_sha}^{{commit}}")
    if present.returncode != 0:
        raise ExportError(f"source commit {source_sha} is not in this repository")
    reviewed = _run(repo, "merge-base", "--is-ancestor", source_sha, trusted_ref)
    if reviewed.returncode != 0:
        raise ExportError(f"source {source_sha} is not reachable from {trusted_ref}")
    _check_release_state(repo, release_tip, source_sha, paths)
    expected = _export_tree(repo, release_tip, source_sha, paths)
    if _git(repo, "rev-parse", f"{commit}^{{tree}}") != expected:
        raise ExportError(
            f"{commit} is not exactly {release_ref} with {paths} taken from "
            f"source {source_sha}"
        )
    return source_sha


def _check_release_state(
    repo: Path,
    release_tip: str,
    source_sha: str,
    paths: tuple[str, ...],
) -> None:
    """Refuse a rollback and a release that drifted from its last export.

    The release receives content only through exports. If its tip differs
    from the previous export's source at `paths`, someone committed there
    directly, and the next export would silently erase that change.
    The path set of a repository is expected to stay the same between
    exports. With no earlier export there is nothing to compare.
    """
    previous = _previous_source(repo, release_tip)
    if previous is None:
        return
    forward = _run(repo, "merge-base", "--is-ancestor", previous, source_sha)
    if forward.returncode != 0:
        raise ExportError(
            f"source {source_sha} does not include the previous export "
            f"source {previous}: rollback or stale source"
        )
    drift = _run(repo, "diff", "--quiet", previous, release_tip, "--", *paths)
    if drift.returncode != 0:
        changed = _git(repo, "diff", "--name-only", previous, release_tip, "--", *paths)
        raise ExportError(
            f"release drifted from the previous export source {previous}: "
            f"{', '.join(changed.splitlines())}"
        )


def _previous_source(repo: Path, release_tip: str) -> str | None:
    """Source sha of the latest export recorded under the trusted release tip.

    Walks the release history in topological order and reads real trailers
    only. A malformed record fails closed. The caller requires the result to
    be an ancestor of the new source, which `verify` has tied to the trusted
    reviewed ref.
    """
    fmt = f"--format=%H %(trailers:key={TRAILER_COMMIT},valueonly,separator=%x2C)"
    log = _git(repo, "log", "--topo-order", fmt, release_tip, "--")
    for line in log.splitlines():
        earlier, _, value = line.partition(" ")
        if not value:
            continue
        if not FULL_SHA.fullmatch(value):
            raise ExportError(f"{earlier}: malformed {TRAILER_COMMIT} in release")
        return value
    return None


def read_trailers(repo: Path, commit: str) -> dict[str, str]:
    """Return the trailers of `commit`; a repeated key is an error.

    Git matches trailer keys case-insensitively, so keys are compared
    casefolded and the export keys are returned in their canonical spelling.
    """
    out = _git(repo, "show", "-s", "--format=%(trailers:only,unfold)", commit, "--")
    trailers: dict[str, str] = {}
    seen: set[str] = set()
    for line in out.splitlines():
        key, sep, value = line.partition(":")
        if not sep:
            continue
        folded = key.strip().casefold()
        if folded in seen:
            raise ExportError(f"{commit}: trailer {key.strip()} is repeated")
        seen.add(folded)
        trailers[_CANONICAL_KEYS.get(folded, key.strip())] = value.strip()
    return trailers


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
    verify.add_argument(
        "--trusted-ref", required=True, help="reviewed LAN ref the source must be on"
    )
    verify.add_argument(
        "--release-ref", required=True, help="trusted current release branch tip"
    )
    verify.add_argument("--source-name", help="expected forge project path")
    for command in (make, verify):
        command.add_argument(
            "--path", action="append", default=[], help="exported path (repeatable)"
        )
    return parser.parse_args(argv)


if __name__ == "__main__":
    sys.exit(main())
