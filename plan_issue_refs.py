"""Issue-form blockers are resolved on GitHub, outside the legacy slug graph."""

import re

ISSUE_REF_RE = re.compile(r"^([a-z0-9][a-z0-9._-]*)#([0-9]+)$", re.IGNORECASE)


def issue_ref_from_diagnostic(code: str, message: str) -> str | None:
    """Extract the numeric ref from the pinned parser's legacy slug warning."""
    if code != "PF-LEGACY-AMBIGUOUS" or not message.startswith("legacy reference "):
        return None
    raw, separator, _ = message.removeprefix("legacy reference ").partition(" matches ")
    return raw if separator and ISSUE_REF_RE.fullmatch(raw) else None
