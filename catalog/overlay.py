"""`tool-catalog/v1` overlay: the authored contract of every generated entry."""

from __future__ import annotations

from typing import Any

SCHEMA = "tool-catalog/v1"

#: Union of effects across all modes of an entry point, including optional flags.
#: Closed vocabulary; a new effect is a schema change, not a free-text value.
SIDE_EFFECTS = frozenset(
    {
        "read-only",  # reads files / git / GitHub, writes nothing anywhere
        "writes-repo",  # writes inside a repository clone (files, branches, commits)
        "writes-vault",  # writes into a darkfactory-vault clone
        "writes-out",  # writes reports/state under out/ or ~/.local/state
        "writes-home",  # installs into ~/.local/bin, ~/.config, launchd
        "opens-pr",  # opens or updates a pull request
        "merges",  # merges a pull request
        "github-write",  # issues, labels, comments, reviews (not PR open/merge)
        "network",  # reads the network beyond GitHub (or GitHub API reads at scale)
        "llm-call",  # calls a model harness (claude / codex)
        "spawns-agent",  # starts an autonomous agent session that may do any of the above
        "interactive",  # needs a human at a terminal (TUI, prompts)
    }
)
COST = frozenset({"free", "paid"})
AUTHORITY = frozenset({"agent", "human"})
STATUS = frozenset({"active", "deprecated"})
REQUIRED = ("when", "outputs", "side_effects", "cost", "authority", "status")
OPTIONAL = ("verified", "notes")


def check_entry(tool_id: str, entry: Any) -> list[str]:
    """Violations of one overlay entry."""
    where = f"overlay {tool_id}"
    if not isinstance(entry, dict):
        return [f"{where}: not a mapping"]
    out = [f"{where}: missing {k}" for k in REQUIRED if k not in entry]
    out += [
        f"{where}: unknown field {k}"
        for k in entry
        if k not in REQUIRED and k not in OPTIONAL
    ]
    for key in ("when", "outputs"):
        value = entry.get(key)
        if key in entry and (not isinstance(value, str) or not value.strip()):
            out.append(f"{where}: {key} must be a non-empty string")
    effects = entry.get("side_effects")
    if "side_effects" in entry:
        if not isinstance(effects, list) or not effects:
            out.append(f"{where}: side_effects must be a non-empty list")
        else:
            out += [
                f"{where}: unknown side effect {e!r}"
                for e in effects
                if not isinstance(e, str) or e not in SIDE_EFFECTS
            ]
            if "read-only" in effects and len(effects) > 1:
                out.append(f"{where}: read-only excludes every other side effect")
    for key, allowed in (("cost", COST), ("authority", AUTHORITY), ("status", STATUS)):
        if key in entry and entry[key] not in allowed:
            out.append(f"{where}: {key} must be one of {sorted(allowed)}")
    if (
        isinstance(effects, list)
        and "llm-call" in effects
        and entry.get("cost") == "free"
    ):
        out.append(f"{where}: llm-call implies cost: paid")
    if "verified" in entry and not isinstance(entry["verified"], bool):
        out.append(f"{where}: verified must be true or false")
    return out


def check_overlay(
    data: Any, generated_ids: set[str], scope: set[str] | None = None
) -> list[str]:
    """Violations of the whole overlay against the generated id set.

    ``scope`` limits the key-set comparison to those repositories (a partial
    check from one repository's CI)."""
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        return [f"overlay: schema must be {SCHEMA}"]
    tools = data.get("tools")
    if not isinstance(tools, dict):
        return ["overlay: tools must be a mapping id -> contract"]

    def in_scope(tool_id: str) -> bool:
        return scope is None or tool_id.split(":", 1)[0] in scope

    out: list[str] = []
    for tool_id in sorted(i for i in generated_ids - set(tools) if in_scope(i)):
        out.append(f"overlay {tool_id}: no contract for a generated tool")
    for tool_id in sorted(i for i in set(tools) - generated_ids if in_scope(i)):
        out.append(f"overlay {tool_id}: contract for a tool the code no longer has")
    for tool_id, entry in sorted(tools.items()):
        if in_scope(tool_id):
            out += check_entry(tool_id, entry)
    return out
