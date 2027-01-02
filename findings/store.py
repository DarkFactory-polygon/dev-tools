"""Write observations into a vault checkout as findings and occurrences.

- An observation whose `source` is already in `_occurrences.jsonl` is skipped:
  collecting twice adds nothing.
- A new fingerprint becomes a new finding `F-<year>-<NNNN>` (status `new`,
  interpretation empty) and its first occurrence.
- A known fingerprint adds an occurrence; if its finding is `resolved`, the
  finding is reopened (`status: new`, a line in its body): the fix did not hold.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from findings import schema
from findings.check import FINDINGS_DIR, OCCURRENCES, SKIP
from findings.sources import Observation


@dataclass
class Summary:
    """What one collection changed."""

    new: list[str] = field(default_factory=list)
    occurrences: int = 0
    reopened: list[str] = field(default_factory=list)
    skipped: int = 0

    def changed(self) -> bool:
        return bool(self.new or self.occurrences or self.reopened)


@dataclass
class _Index:
    by_fp: dict[str, tuple[str, Path, str]]  # fingerprint → (id, path, status)
    seq: dict[str, int]  # year → highest number used
    sources: set[str]


def _index(root: Path) -> _Index:
    idx = _Index(by_fp={}, seq={}, sources=set())
    for path in sorted(root.glob("F-*.md")):
        if path.name in SKIP:
            continue
        try:
            meta = schema.parse(path.read_text(encoding="utf-8")).meta
        except (schema.FindingError, OSError, UnicodeDecodeError):
            meta = {}
        fid = str(meta.get("id") or path.stem)
        m = re.match(r"^F-(\d{4})-(\d{4})$", fid)
        if m:
            idx.seq[m.group(1)] = max(idx.seq.get(m.group(1), 0), int(m.group(2)))
        fp = meta.get("fingerprint")
        if isinstance(fp, str) and fp and fp not in idx.by_fp:
            idx.by_fp[fp] = (fid, path, str(meta.get("status")))
    occ = root / OCCURRENCES
    if occ.is_file():
        for line in occ.read_text(encoding="utf-8").splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and isinstance(item.get("source"), str):
                idx.sources.add(item["source"])
    return idx


def apply(vault: Path, observations: Iterable[Observation], today: dt.date) -> Summary:
    """Add `observations` to `vault/findings`; return what changed."""
    root = vault / FINDINGS_DIR
    root.mkdir(parents=True, exist_ok=True)
    idx = _index(root)
    summary = Summary()
    lines: list[str] = []
    for obs in sorted(observations, key=lambda o: (o.observed_at, o.source)):
        if obs.source in idx.sources or not obs.observed_at:
            summary.skipped += 1
            continue
        idx.sources.add(obs.source)
        known = idx.by_fp.get(obs.fingerprint)
        if known is None:
            fid = _next_id(idx, today.year)
            path = root / f"{fid}.md"
            path.write_text(render(fid, obs), encoding="utf-8")
            idx.by_fp[obs.fingerprint] = (fid, path, "new")
            summary.new.append(fid)
        else:
            fid, path, status = known
            if status == "resolved" and _reopen(path, obs):
                idx.by_fp[obs.fingerprint] = (fid, path, "new")
                summary.reopened.append(fid)
        record = {
            "fingerprint": obs.fingerprint,
            "observed_at": obs.observed_at,
            "source": obs.source,
            "finding": fid,
        }
        lines.append(json.dumps(record, ensure_ascii=False))
        summary.occurrences += 1
    if lines:
        occ = root / OCCURRENCES
        lead = ""
        if occ.is_file() and occ.stat().st_size:
            with occ.open("rb") as f:
                f.seek(-1, 2)
                lead = "" if f.read(1) == b"\n" else "\n"
        with occ.open("a", encoding="utf-8") as f:
            f.write(lead + "\n".join(lines) + "\n")
    return summary


def _next_id(idx: _Index, year: int) -> str:
    key = f"{year:04d}"
    idx.seq[key] = idx.seq.get(key, 0) + 1
    return f"F-{key}-{idx.seq[key]:04d}"


def render(fid: str, obs: Observation) -> str:
    """A new finding file: fact fields from `obs`, empty interpretation."""
    meta = {
        "schema": schema.SCHEMA,
        "id": fid,
        "kind": obs.kind,
        "title": obs.title,
        "scope": obs.scope,
        "product": obs.product,
        "observed_at": obs.observed_at,
        "reported_by": obs.reported_by,
        "component": obs.component,
        "stage": obs.stage,
        "signal": obs.signal,
        "fingerprint": obs.fingerprint,
        "evidence": list(obs.evidence),
        "symptom": obs.symptom,
        "severity": None,
        "cause": {"status": "unknown", "text": ""},
        "remedy_type": None,
        "status": "new",
        "action": None,
        "resolved_by": None,
        "duplicate_of": None,
        "regression": "none",
        "verified": False,
    }
    front = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, width=1000)
    return f"---\n{front}---\n\nCollected by `{obs.reported_by}` from `{obs.source}`.\n"


def _reopen(path: Path, obs: Observation) -> bool:
    """Set the finding at `path` back to `new`; False if its status was not found.

    The file is read and written as bytes, so CRLF (or mixed) line endings of
    the existing lines are kept; the added line uses the file's own ending.
    """
    text = _set_status_new(path.read_bytes().decode("utf-8"))
    if text is None:
        return False
    eol = "\r\n" if re.match(r"[^\n]*\r\n", text) else "\n"
    if not text.endswith(("\n", "\r")):
        text += eol
    text += (
        f"{eol}Reopened: a new occurrence after resolution, "
        f"`{obs.source}` at {obs.observed_at}.{eol}"
    )
    path.write_bytes(text.encode("utf-8"))
    return True


def _set_status_new(text: str) -> str | None:
    """Rewrite the top-level frontmatter `status: resolved` to `status: new`.

    The frontmatter is delimited and loaded as `schema.parse` does it, and the
    top-level `status` value is found in the YAML node tree, so a common
    indentation of the whole mapping, quotes and a trailing comment all count.
    Only that value becomes `new`: the rest of its line (a comment, or the other
    fields of a `{...}` mapping), nested keys such as `cause.status`, the other
    frontmatter lines and the body are kept byte for byte. None when there is
    no top-level `status: resolved` to rewrite.
    """
    lines = text.splitlines(keepends=True)
    # The same split as `schema.parse`, so line numbers and `---` agree.
    content = [line.splitlines()[0] for line in lines]
    if not content or content[0].strip() != "---":
        return None
    try:
        end = next(i for i, c in enumerate(content[1:], 1) if c.strip() == "---")
    except StopIteration:
        return None
    front = content[1:end]
    try:
        root = yaml.compose("\n".join(front), Loader=yaml.SafeLoader)
    except yaml.YAMLError:
        return None
    if not isinstance(root, yaml.MappingNode):
        return None
    found = None
    for key, value in root.value:
        if isinstance(key, yaml.ScalarNode) and key.value == "status":
            found = (key, value)  # with a duplicate key the last one wins
    if found is None:
        return None
    key, value = found
    if (
        not isinstance(value, yaml.ScalarNode)
        or value.value != "resolved"
        or value.start_mark.index < key.end_mark.index  # an alias of an anchor
    ):
        return None
    offset = 0
    for i, c in enumerate(front):
        lo, hi = value.start_mark.index - offset, value.end_mark.index - offset
        if 0 <= lo <= len(c):
            if hi > len(c):
                return None  # a value over several lines: leave it to a person
            lines[i + 1] = c[:lo] + "new" + lines[i + 1][hi:]
            return "".join(lines)
        offset += len(c) + 1
    return None
