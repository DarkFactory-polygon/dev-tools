"""A variant (`harness:model[:effort]`) and the fingerprint of what it ran on."""

from __future__ import annotations

import hashlib
import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path

HARNESSES = ("claude", "codex")
_SEGMENT = re.compile(r"^[\w.\-]+$")

Run = Callable[[list[str]], str]


class VariantError(ValueError):
    """The variant string is not `harness:model[:effort]`."""


@dataclass(frozen=True)
class Variant:
    harness: str
    model: str
    effort: str | None = None

    @classmethod
    def parse(cls, text: str) -> Variant:
        parts = text.split(":")
        if len(parts) not in (2, 3) or not all(_SEGMENT.match(p) for p in parts):
            raise VariantError(f"expected harness:model[:effort], got {text!r}")
        if parts[0] not in HARNESSES:
            raise VariantError(
                f"harness {parts[0]!r} is not one of {', '.join(HARNESSES)}"
            )
        return cls(parts[0], parts[1], parts[2] if len(parts) == 3 else None)

    @property
    def label(self) -> str:
        return ":".join(p for p in (self.harness, self.model, self.effort) if p)


def tree_sha256(root: Path, subdirs: Iterable[str]) -> str:
    """Digest of every file under `subdirs` of `root`: sorted paths + bytes.

    A missing subdirectory contributes its name only, so adding it later
    changes the digest."""
    h = hashlib.sha256()
    for sub in sorted(subdirs):
        base = root / sub
        h.update(f"dir:{sub}\n".encode())
        if not base.is_dir():
            continue
        for path in sorted(p for p in base.rglob("*") if p.is_file()):
            rel = path.relative_to(root).as_posix()
            h.update(f"file:{rel}\n".encode())
            h.update(hashlib.sha256(path.read_bytes()).digest())
    return h.hexdigest()


def _run(argv: list[str]) -> str:
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True, check=False, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def fingerprint(
    variant: Variant, root: Path, skills: Iterable[str], run: Run = _run
) -> dict[str, object]:
    """What the run measured, beside the cases: the variant and its trees."""
    return {
        "variant": {**asdict(variant), "label": variant.label},
        "harness_version": run([variant.harness, "--version"]) or None,
        "skills_sha256": tree_sha256(root, skills),
        "devtools_head": run(["git", "-C", str(root), "rev-parse", "HEAD"]) or None,
    }
