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

_STATUS_LINE = re.compile(r"^status: resolved$", re.MULTILINE)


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
            if status == "resolved":
                _reopen(path, obs)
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


def _reopen(path: Path, obs: Observation) -> None:
    text = path.read_text(encoding="utf-8")
    text = _STATUS_LINE.sub("status: new", text, count=1)
    if not text.endswith("\n"):
        text += "\n"
    text += f"\nReopened: a new occurrence after resolution, `{obs.source}` at {obs.observed_at}.\n"
    path.write_text(text, encoding="utf-8")
