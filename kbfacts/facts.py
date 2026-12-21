"""Facts about each repository of the manifest, read from manifests and git."""

from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any

SECTIONS = ("cores", "apps", "tools")
REMOTE = re.compile(r"github\.com[:/]([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")


def git(repo: Path, *args: str) -> str:
    """Output of a read-only git command; an error gives an empty string."""
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )
    return done.stdout.strip() if done.returncode == 0 else ""


def slug(url: str) -> str:
    """`owner/name` of a GitHub remote URL; anything else stays as it is."""
    match = REMOTE.search(url)
    return f"{match[1]}/{match[2]}" if match else url


def read_toml(path: Path) -> dict[str, Any]:
    """A parsed TOML file; a missing or broken file gives an empty table."""
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def declared_version(repo: Path, pyproject: Path | None) -> tuple[str, str]:
    """The declared version and the name of the file that declares it."""
    candidates = [pyproject] if pyproject else []
    candidates += [repo / "pyproject.toml", repo / "Cargo.toml"]
    for path in candidates:
        data = read_toml(path)
        tables = (
            data.get("project", {}),
            data.get("package", {}),
            data.get("workspace", {}).get("package", {}),
        )
        for table in tables:
            if isinstance(table.get("version"), str):
                return table["version"], path.name
    return "", ""


def collect(workspace: Path, manifest: Path) -> list[dict[str, Any]]:
    """Facts of every manifest repository that has a clone in the workspace."""
    data = tomllib.loads(manifest.read_text(encoding="utf-8"))
    entries = [
        entry for section in SECTIONS for entry in data.get(section, {}).values()
    ]
    result = []
    for entry in sorted(entries, key=lambda item: item["git_dir"]):
        repo = workspace / entry["git_dir"]
        if not (repo / ".git").exists():
            continue
        pyproject = entry.get("pyproject_path")
        version, source = declared_version(
            repo, workspace / pyproject if pyproject else None
        )
        workflows = repo / ".github" / "workflows"
        head_ref = git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        result.append(
            {
                "name": entry["git_dir"],
                "package": entry.get("package_name", entry["git_dir"]),
                "version": version,
                "version_source": source,
                "repository": slug(git(repo, "remote", "get-url", "origin")),
                "default_branch": head_ref.removeprefix("origin/"),
                "head": git(repo, "rev-parse", "--short=12", "HEAD"),
                "head_date": git(repo, "log", "-1", "--format=%cs"),
                "workflows": sorted(path.name for path in workflows.glob("*.y*ml"))
                if workflows.is_dir()
                else [],
            }
        )
    return result


def render(facts: list[dict[str, Any]], today: str) -> str:
    """The facts as a markdown page marked as generated."""
    lines = [
        "---",
        "generated: true",
        "source: dev-tools kbfacts (python -m kbfacts render)",
        f"updated: {today}",
        "---",
        "",
        "# Repository facts",
        "",
        "Read from `release-manifest.toml`, each clone's manifest and git. The",
        "last commit is the state of the clones the page was rendered from.",
        "Edit the source, not this page.",
        "",
        "| Repository | GitHub | Version | Default branch | Last commit | CI workflows |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for item in facts:
        cells = [
            item["name"],
            item["repository"],
            item["version"] or "not declared",
            item["default_branch"] or "unknown",
            f"{item['head_date']} `{item['head']}`",
            ", ".join(item["workflows"]) or "none",
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"
