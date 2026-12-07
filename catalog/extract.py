"""Mechanical extraction of the public entry points of one repository.

Scope (owner decision 2026-12-07, DF-025): public entry points only.

* `make` — Makefile targets that `make help` names (`make <target>` in the
  recipe of `help`), the same root rule as `selfcheck.graph`;
* `cli` — `[project.scripts]` of `pyproject.toml` and the extra CLIs declared in
  `catalog/sources.toml`; a CLI with subcommands yields one entry per leaf
  subcommand (argparse `add_parser`, typer `@app.command` / `add_typer`),
  read from the AST, nothing is imported or executed;
* `skill` — `SKILL.md` files under the skill roots of `sources.toml`.

Scripts and `python -m` modules reached through a Make target are folded into
that target's `impl`; they get no entry of their own.
"""

from __future__ import annotations

import ast
import fnmatch
import importlib
import re
import shlex
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from selfcheck.graph.build import make_recipes

#: `make <target> <args> — <summary>` in an echo line of `help`
_HELP_LINE = re.compile(r"^\s*make\s+([A-Za-z0-9_.-]+)(.*)$")
_DASH = re.compile(r"\s*—\s*")
_FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)


@dataclass(frozen=True)
class Tool:
    """One generated catalog entry."""

    id: str
    repo: str
    kind: str
    name: str
    invoke: str
    summary: str
    source: str
    impl: str = ""
    source_authority_root: bool = False
    args: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "id": self.id,
            "repo": self.repo,
            "kind": self.kind,
            "invoke": self.invoke,
            "summary": self.summary,
            "source": self.source,
        }
        if self.impl:
            out["impl"] = self.impl
        if self.args:
            out["args"] = list(self.args)
        out["source_authority_root"] = self.source_authority_root
        return out


@dataclass
class Sources:
    """`catalog/sources.toml`: what `pyproject.toml` does not say."""

    skill_globs: list[str] = field(default_factory=list)
    skill_exclude: list[str] = field(default_factory=list)
    extra_clis: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    exclude: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> Sources:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        skills = data.get("skills", {})
        extra: dict[str, list[dict[str, str]]] = {}
        for entry in data.get("cli", []):
            extra.setdefault(entry["repo"], []).append(entry)
        exclude = {e["id"]: e["reason"] for e in data.get("exclude", [])}
        return cls(
            skill_globs=list(skills.get("globs", [])),
            skill_exclude=list(skills.get("exclude", [])),
            extra_clis=extra,
            exclude=exclude,
        )


class ExtractError(Exception):
    """A declared entry point cannot be resolved: the catalog would lie."""


# ── Make ────────────────────────────────────────────────────────────────


def _echo_text(cmd: str) -> str:
    """The printed text of one `@echo "…"` recipe line, else ``""``."""
    try:
        words = shlex.split(cmd.lstrip("@"))
    except ValueError:
        return ""
    if not words or words[0] != "echo":
        return ""
    return " ".join(words[1:])


def make_targets(text: str) -> list[tuple[str, str, str, str]]:
    """``(target, invoke, summary, impl)`` for every target `help` names."""
    recipes = make_recipes(text)
    help_lines = [_echo_text(cmd) for _, cmd in recipes.get("help", [])]
    help_text = " ".join(help_lines)
    first: dict[str, tuple[str, str]] = {}
    for line in help_lines:
        match = _HELP_LINE.match(line)
        if not match or match.group(1) in first:
            continue
        target, rest = match.group(1), match.group(2)
        parts = _DASH.split(rest, maxsplit=1)
        args = parts[0].strip()
        summary = parts[1].strip() if len(parts) > 1 else ""
        invoke = f"make {target}" + (f" {args}" if args else "")
        first[target] = (invoke, summary)
    out = []
    for target, lines in recipes.items():
        if target == "help":
            continue
        if not re.search(rf"\bmake {re.escape(target)}\b", help_text):
            continue
        invoke, summary = first.get(target, (f"make {target}", ""))
        impl = " && ".join(cmd.lstrip("@") for _, cmd in lines)
        out.append((target, invoke, summary, impl))
    return out


_PY_MODULE = re.compile(r"python3?(?:\s+-\S+)*\s+-m\s+([\w.]+)")
_SCRIPT = re.compile(r"(?:^|[\s/])((?:\./)?[\w./-]+\.(?:py|sh))\b")


def impl_source(impl: str, repo_root: Path) -> str:
    """The first in-repo file the recipe runs, else ``""``."""
    for match in _PY_MODULE.finditer(impl):
        rel = match.group(1).replace(".", "/")
        for cand in (f"{rel}.py", f"{rel}/__main__.py"):
            if (repo_root / cand).is_file():
                return cand
    for match in _SCRIPT.finditer(impl):
        rel = match.group(1).removeprefix("./")
        if (repo_root / rel).is_file():
            return rel
    return ""


# ── CLI subcommands from the AST ────────────────────────────────────────


def _first_str(node: ast.AST | None) -> str:
    """The first string literal inside ``node`` (sees through ``t("…")``)."""
    if node is None:
        return ""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            return " ".join(sub.value.split())
    return ""


def _kw(call: ast.Call, name: str) -> ast.AST | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def _attr_call(node: ast.AST, attr: str) -> ast.Call | None:
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == attr
    ):
        return node
    return None


def _base_name(node: ast.AST) -> str | None:
    return node.id if isinstance(node, ast.Name) else None


def argparse_commands(tree: ast.Module) -> dict[tuple[str, ...], str]:
    """Leaf subcommand path → help, for every argparse tree of the module.

    A parser variable maps to its command path, a subparsers variable to the
    path of its parser; `functools.partial(<subparsers>.add_parser, …)` is an
    alias of the subparsers. Names are file-wide (functions build one CLI)."""
    parsers: dict[str, tuple[str, ...]] = {}
    subs: dict[str, tuple[str, ...]] = {}
    paths: dict[tuple[str, ...], str] = {}

    def parent_of_add(call: ast.Call) -> tuple[str, ...] | None:
        func = call.func
        if isinstance(func, ast.Attribute) and func.attr == "add_parser":
            base = _base_name(func.value)
            if base in subs:
                return subs[base]
            return None
        name = _base_name(func)
        if name in subs:
            return subs[name]
        return None

    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = _base_name(node.targets[0])
        value = node.value
        if target is None or not isinstance(value, ast.Call):
            continue
        func = value.func
        if (isinstance(func, ast.Attribute) and func.attr == "ArgumentParser") or (
            isinstance(func, ast.Name) and func.id == "ArgumentParser"
        ):
            parsers[target] = ()

    # Resolve assignments in source order until nothing new is learnt.
    assigns = sorted(
        (n for n in ast.walk(tree) if isinstance(n, ast.Assign)),
        key=lambda n: (n.lineno, n.col_offset),
    )
    for _ in range(4):
        for node in assigns:
            if len(node.targets) != 1:
                continue
            target = _base_name(node.targets[0])
            value = node.value
            if target is None or not isinstance(value, ast.Call):
                continue
            call = _attr_call(value, "add_subparsers")
            if call is not None:
                base = _base_name(call.func.value)  # type: ignore[attr-defined]
                if base is not None:
                    # a parser of any class (subclasses of ArgumentParser too)
                    subs[target] = parsers.setdefault(base, ())
                continue
            func = value.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "partial"
                or isinstance(func, ast.Name)
                and func.id == "partial"
            ) and value.args:
                inner = value.args[0]
                if isinstance(inner, ast.Attribute) and inner.attr == "add_parser":
                    base = _base_name(inner.value)
                    if base in subs:
                        subs[target] = subs[base]
                continue
            parent = parent_of_add(value)
            name = _first_str(value.args[0]) if value.args else ""
            if parent is not None and name:
                parsers[target] = (*parent, name)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        parent = parent_of_add(node)
        name = (
            node.args[0].value
            if isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            else ""
        )
        if parent is None or not name:
            continue
        path = (*parent, name)
        paths[path] = _first_str(_kw(node, "help") or _kw(node, "description"))
    return {
        p: h
        for p, h in paths.items()
        if not any(len(o) > len(p) and o[: len(p)] == p for o in paths)
    }


def typer_commands(tree: ast.Module, app: str) -> dict[tuple[str, ...], str]:
    """Leaf command path → help for the typer app ``app`` of the module."""
    commands: dict[str, list[tuple[str, str]]] = {}
    mounts: dict[str, list[tuple[str, str]]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for deco in node.decorator_list:
                call = _attr_call(deco, "command")
                if call is None:
                    continue
                owner = _base_name(call.func.value)  # type: ignore[attr-defined]
                if owner is None:
                    continue
                name = _first_str(call.args[0]) if call.args else ""
                name = name or _first_str(_kw(call, "name"))
                name = name or node.name.replace("_", "-")
                help_ = (
                    _first_str(_kw(call, "help"))
                    or ((ast.get_docstring(node) or "").strip().splitlines() or [""])[0]
                )
                commands.setdefault(owner, []).append((name, help_))
        call = _attr_call(node, "add_typer")
        if call is not None and call.args:
            owner = _base_name(call.func.value)  # type: ignore[attr-defined]
            child = _base_name(call.args[0])
            name = _first_str(_kw(call, "name"))
            if owner and child and name:
                mounts.setdefault(owner, []).append((name, child))

    def walk(owner: str, prefix: tuple[str, ...], depth: int) -> dict:
        out: dict[tuple[str, ...], str] = {}
        if depth > 4:
            return out
        for name, help_ in commands.get(owner, []):
            out[(*prefix, name)] = help_
        for name, child in mounts.get(owner, []):
            out.update(walk(child, (*prefix, name), depth + 1))
        return out

    found = walk(app, (), 0)
    # typer runs a lone command as the app itself: no subcommand on the CLI
    if len(found) == 1 and not mounts.get(app) and len(commands.get(app, [])) == 1:
        return {(): next(iter(found.values()))}
    return found


def _module_file(root: Path, module: str) -> str | None:
    rel = module.replace(".", "/")
    for base in ("", "src/"):
        for cand in (f"{base}{rel}.py", f"{base}{rel}/__init__.py"):
            if (root / cand).is_file():
                return cand
    return None


def _defines(tree: ast.Module, attr: str) -> bool:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            if node.name == attr:
                return True
        if isinstance(node, ast.Assign):
            if any(_base_name(t) == attr for t in node.targets):
                return True
    return False


def _imported_from(tree: ast.Module, module: str, attr: str) -> str | None:
    """The module that ``from X import attr`` names, resolved to absolute."""
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and any(
            (a.asname or a.name) == attr for a in node.names
        ):
            if node.level == 0:
                return node.module
            parts = module.split(".")[: -node.level]
            return ".".join([*parts, node.module] if node.module else parts)
    return None


def resolve_entry(root: Path, ref: str) -> tuple[str, ast.Module, str]:
    """``module:attr`` → (file, parsed module, attr), following re-exports."""
    module, _, attr = ref.partition(":")
    attr = attr or "main"
    for _ in range(4):
        rel = _module_file(root, module)
        if rel is None:
            raise ExtractError(f"{ref}: module {module} not found")
        tree = ast.parse((root / rel).read_text(encoding="utf-8"), rel)
        if _defines(tree, attr):
            return rel, tree, attr
        nxt = _imported_from(tree, module, attr)
        if nxt is None:
            raise ExtractError(f"{ref}: {attr} not defined in {rel}")
        module = nxt
    raise ExtractError(f"{ref}: re-export chain too long")


def cli_commands(tree: ast.Module, attr: str) -> dict[tuple[str, ...], str]:
    """Subcommands of the CLI object ``attr``: typer app or argparse main."""
    typer_found = typer_commands(tree, attr)
    if typer_found:
        return typer_found
    found = argparse_commands(tree)
    if found:
        return found
    # A CLI without subcommands: its own description, else the module docstring.
    desc = ""
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute | ast.Name)
            and getattr(node.func, "attr", getattr(node.func, "id", ""))
            == "ArgumentParser"
        ):
            desc = _first_str(_kw(node, "description"))
            break
    if not desc:
        desc = ((ast.get_docstring(tree) or "").strip().splitlines() or [""])[0]
    return {(): desc}


# ── skills ──────────────────────────────────────────────────────────────


def skill_summary(text: str) -> tuple[str, str]:
    """(name, description) from the YAML front matter, line-based."""
    match = _FRONTMATTER.match(text)
    if not match:
        return "", ""
    fields: dict[str, str] = {}
    key = ""
    for line in match.group(1).splitlines():
        head = re.match(r"^([A-Za-z_-]+):\s*(.*)$", line)
        if head:
            key = head.group(1)
            fields[key] = head.group(2).strip().strip("\"'")
        elif key and line.startswith((" ", "\t")):
            fields[key] = (fields[key] + " " + line.strip()).strip()
    desc = re.sub(r"^[>|][-+]?\s*", "", fields.get("description", ""))
    return fields.get("name", ""), " ".join(desc.split())


# ── help dictionaries ───────────────────────────────────────────────────


#: the repository this package lives in: only its own code is ever imported
OWN_REPO = "devtools"


def _help_dictionary(ref: str, *, own: bool) -> dict[str, str]:
    """A help-string dictionary ``module:attr`` (e.g. dfl's Russian → English).

    Imported only from this repository: the generator never imports code of
    the repositories it scans."""
    if not ref:
        return {}
    if not own:
        raise ExtractError(f"help_en {ref}: only allowed for {OWN_REPO} CLIs")
    module, _, attr = ref.partition(":")
    try:
        value = getattr(importlib.import_module(module), attr)
    except (ImportError, AttributeError) as exc:
        raise ExtractError(f"help_en {ref}: {exc}") from exc
    if not isinstance(value, dict):
        raise ExtractError(f"help_en {ref}: not a dict")
    return {str(k): str(v) for k, v in value.items()}


# ── one repository ──────────────────────────────────────────────────────


def _authority_root(prefixes: tuple[str, ...], path: str) -> bool:
    return bool(path) and any(path.startswith(p) for p in prefixes)


def extract_repo(
    repo: str, root: Path, sources: Sources, authority: tuple[str, ...]
) -> list[Tool]:
    """Every public entry point of one repository clone."""
    tools: list[Tool] = []

    def add(kind: str, name: str, **kw: object) -> None:
        tool_id = f"{repo}:{kind}:{name}"
        if any(fnmatch.fnmatchcase(tool_id, pat) for pat in sources.exclude):
            return
        source = str(kw.get("source", ""))
        tools.append(
            Tool(
                id=tool_id,
                repo=repo,
                kind=kind,
                name=name,
                source_authority_root=_authority_root(authority, source),
                **kw,  # type: ignore[arg-type]
            )
        )

    makefile = root / "Makefile"
    if makefile.is_file():
        for target, invoke, summary, impl in make_targets(
            makefile.read_text(encoding="utf-8")
        ):
            add(
                "make",
                target,
                invoke=invoke,
                summary=summary,
                impl=impl,
                source=impl_source(impl, root) or "Makefile",
            )

    # (name, ref-or-file, invoke prefix, help dictionary "module:attr" or "")
    clis: list[tuple[str, str, str, str]] = []
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        project = tomllib.loads(pyproject.read_text(encoding="utf-8")).get(
            "project", {}
        )
        for name, ref in sorted(project.get("scripts", {}).items()):
            clis.append((name, ref, name, ""))
    for entry in sources.extra_clis.get(repo, []):
        clis.append(
            (entry["name"], entry["file"], entry["invoke"], entry.get("help_en", ""))
        )

    for name, ref, invoke, help_en in clis:
        english = _help_dictionary(help_en, own=repo == OWN_REPO)
        if ref.endswith(".py"):
            if not (root / ref).is_file():
                raise ExtractError(f"{repo}: declared CLI {name}: {ref} not found")
            rel = ref
            tree = ast.parse((root / rel).read_text(encoding="utf-8"), rel)
            attr = "main"
        else:
            rel, tree, attr = resolve_entry(root, ref)
        for path, help_ in sorted(cli_commands(tree, attr).items()):
            full = " ".join((name, *path))
            add(
                "cli",
                full,
                invoke=" ".join((invoke, *path)),
                summary=english.get(help_, help_),
                source=rel,
            )

    for pattern in sources.skill_globs:
        for path in sorted(root.glob(pattern)):
            rel = path.relative_to(root).as_posix()
            if any(fnmatch.fnmatch(rel, ex) for ex in sources.skill_exclude):
                continue
            skill_name, desc = skill_summary(path.read_text(encoding="utf-8"))
            skill_name = skill_name or path.parent.name
            add(
                "skill",
                skill_name,
                invoke=f"skill {skill_name} ({rel})",
                summary=desc,
                source=rel,
            )
    return tools


def authority_prefixes(paths_env: Path) -> tuple[str, ...]:
    """`AUTHORITY_ROOT_PREFIXES` of `contracts/authority-root/v1/paths.env`."""
    for line in paths_env.read_text(encoding="utf-8").splitlines():
        if line.startswith("AUTHORITY_ROOT_PREFIXES="):
            value = line.split("=", 1)[1].strip().strip("\"'")
            return tuple(value.split())
    raise ExtractError(f"{paths_env}: no AUTHORITY_ROOT_PREFIXES")
