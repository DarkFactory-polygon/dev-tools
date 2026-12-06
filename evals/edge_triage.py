"""The `edge-triage` suite (spec §4.2): `lite.edge_triage.triage` on frozen input.

A case holds its input by value (findings, node and base texts, prior
decisions) and a mechanical oracle: the expected `fix`/`decision` kind per
finding number, and ids no option may remove. Only `adjudicated` cases count;
drafts are run and reported but never scored.

The registry `_ids.txt` is append-only, one line per case: `<case_id>
<sha256 of the case input>`. An id is never reused; a case whose input changed
under an old id is refused (a different input is a different case).
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from evals.budget import SoftBudget
from evals.variant import Variant

SCHEMA = "edge-triage-case/v1"
CORPUS = Path(__file__).resolve().parent / "edge-triage" / "cases"
REGISTRY = "_ids.txt"
KINDS = ("fix", "decision")
AGENT_TIMEOUT = 600


class CaseError(ValueError):
    """A case file or the registry is invalid: exit code 2."""


@dataclass(frozen=True)
class Expect:
    finding: int
    kind: str
    must_not_remove: tuple[str, ...] = ()


@dataclass(frozen=True)
class Case:
    case_id: str
    source: str
    findings: tuple[dict[str, Any], ...]
    nodes: dict[str, str]
    bases: dict[str, str]
    prior: tuple[dict[str, Any], ...]
    expected: tuple[Expect, ...]
    adjudicated: bool
    input_sha256: str


def _input_digest(raw: dict[str, Any]) -> str:
    blob = json.dumps(raw, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(blob).hexdigest()


def _typed(cid: str, field: str, value: Any, kind: type) -> Any:
    """An optional mapping/list field: absent is empty, another type an error."""
    if value is None:
        return kind()
    if not isinstance(value, kind):
        raise CaseError(f"{cid}: {field}: a {'mapping' if kind is dict else 'list'}")
    return value


def parse_case(path: Path) -> Case:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise CaseError(f"{path.name}: unreadable: {exc}") from exc
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
        raise CaseError(f"{path.name}: schema is not {SCHEMA}")
    cid = raw.get("case_id")
    if cid != path.stem:
        raise CaseError(f"{path.name}: case_id {cid!r} must equal the file name")
    inp = raw.get("input")
    if not isinstance(inp, dict):
        raise CaseError(f"{cid}: input: a mapping")
    findings = inp.get("findings")
    if not isinstance(findings, list) or not findings:
        raise CaseError(f"{cid}: input.findings: a non-empty list")
    entries = raw.get("expected") or []
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise CaseError(f"{cid}: expected: a list of mappings")
    expected = []
    for e in entries:
        no, kind = e.get("finding"), e.get("kind")
        if not isinstance(no, int) or not 1 <= no <= len(findings):
            raise CaseError(f"{cid}: expected finding {no!r} out of 1..{len(findings)}")
        if kind not in KINDS:
            raise CaseError(f"{cid}: expected kind {kind!r} not in {KINDS}")
        keep = e.get("must_not_remove", [])
        if not isinstance(keep, list) or not all(isinstance(k, str) for k in keep):
            raise CaseError(f"{cid}: expected finding {no}: must_not_remove: strings")
        expected.append(Expect(no, kind, tuple(keep)))
    numbers = [e.finding for e in expected]
    if sorted(numbers) != list(range(1, len(findings) + 1)):
        raise CaseError(
            f"{cid}: expected: exactly one entry per finding 1..{len(findings)},"
            f" got {sorted(numbers)}"
        )
    annotation = _typed(cid, "annotation", raw.get("annotation"), dict)
    status = annotation.get("status")
    if status not in ("draft", "adjudicated"):
        raise CaseError(f"{cid}: annotation.status: draft | adjudicated")
    return Case(
        case_id=cid,
        source=str(raw.get("source") or "manual"),
        findings=tuple(findings),
        nodes=_typed(cid, "input.nodes", inp.get("nodes"), dict),
        bases=_typed(cid, "input.bases", inp.get("bases"), dict),
        prior=tuple(_typed(cid, "input.prior", inp.get("prior"), list)),
        expected=tuple(expected),
        adjudicated=status == "adjudicated",
        input_sha256=_input_digest(inp),
    )


def _registry(corpus: Path) -> dict[str, str]:
    path = corpus.parent / REGISTRY
    out: dict[str, str] = {}
    if path.is_file():
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            parts = line.split()
            if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{64}", parts[1]):
                raise CaseError(f"{REGISTRY}:{n}: not '<case_id> <sha256>'")
            if parts[0] in out:
                raise CaseError(f"{REGISTRY}:{n}: {parts[0]} registered twice")
            out[parts[0]] = parts[1]
    return out


def load(corpus: Path = CORPUS, register: bool = False) -> list[Case]:
    """Every case, checked against the registry; `register` appends new ids."""
    if not corpus.is_dir():
        raise CaseError(f"corpus {corpus}: not a directory")
    cases = [parse_case(p) for p in sorted(corpus.glob("*.yaml"))]
    known = _registry(corpus)
    new = []
    for c in cases:
        if c.case_id not in known:
            new.append(c)
        elif known[c.case_id] != c.input_sha256:
            raise CaseError(
                f"{c.case_id}: input changed under a registered id; "
                "a different input is a new case with a new id"
            )
    if new and not register:
        raise CaseError(
            f"unregistered cases: {', '.join(c.case_id for c in new)} "
            "(df-eval cases --register)"
        )
    if new:
        with (corpus.parent / REGISTRY).open("a", encoding="utf-8") as f:
            for c in new:
                f.write(f"{c.case_id} {c.input_sha256}\n")
    return cases


def corpus_digest(cases: Iterable[Case]) -> str:
    """Digest of ids, inputs and oracles: two runs compare only on the same."""
    h = hashlib.sha256()
    for c in sorted(cases, key=lambda c: c.case_id):
        h.update(
            f"{c.case_id} {c.input_sha256} {c.adjudicated} {c.expected!r}\n".encode()
        )
    return h.hexdigest()


# --- the agent ---------------------------------------------------------------

Agent = Callable[[str], tuple[str, float | None]]  # prompt -> (text, cost)


def claude_json_agent(variant: Variant, run=subprocess.run) -> Agent:
    """`claude -p` without tools, JSON output: the text and the measured cost.

    The JSON keys `result` and `total_cost_usd` are read; a missing cost is
    `None` (unpriced), never zero."""
    if variant.harness != "claude":
        raise CaseError(
            f"edge-triage v1 supports harness claude, got {variant.harness}"
        )
    if variant.effort:
        raise CaseError("edge-triage v1 does not pass effort to claude; drop :effort")
    argv = ["claude", "-p", "--safe-mode", "--tools", "", "--model", variant.model,
            "--output-format", "json"]  # fmt: skip

    def agent(prompt: str) -> tuple[str, float | None]:
        done = run(argv, input=prompt, capture_output=True, text=True,
                   timeout=AGENT_TIMEOUT, check=False)  # fmt: skip
        if done.returncode != 0:
            raise RuntimeError(
                (done.stderr or "").strip()[:200] or f"code {done.returncode}"
            )
        data = json.loads(done.stdout)
        cost = data.get("total_cost_usd")
        cost = (
            float(cost)
            if isinstance(cost, int | float) and not isinstance(cost, bool)
            else None
        )
        return str(data.get("result") or ""), cost

    return agent


# --- running and judging -------------------------------------------------------


@dataclass
class Verdict:
    case_id: str
    repetition: int
    outcome: str  # pass | fail | error
    reasons: list[str] = field(default_factory=list)
    cost_usd: float | None = None


def judge(case: Case, items: list[Any]) -> list[str]:
    """Reasons the triage misses the oracle; empty means pass."""
    reasons = []
    for e in case.expected:
        item = items[e.finding - 1]
        if item.kind != e.kind:
            reasons.append(f"finding {e.finding}: kind {item.kind}, expected {e.kind}")
        for opt in getattr(item, "options", []) or []:
            hit = sorted(set(opt.removes) & set(e.must_not_remove))
            if hit:
                reasons.append(
                    f"finding {e.finding}: option {opt.label!r} removes {', '.join(hit)}"
                )
    return reasons


def run_case(case: Case, repetition: int, agent: Agent) -> Verdict:
    from lite.edge_journal import Decision, Finding
    from lite.edge_triage import triage
    from lite.structure import AgentUnavailable, FormError

    cost: list[float | None] = []

    def text_agent(prompt: str) -> str:
        text, c = agent(prompt)
        cost.append(c)
        return text

    try:
        findings = [
            Finding(**{**f, "subject": tuple(f.get("subject") or ())})
            for f in case.findings
        ]
        prior = [Decision(**{**d, "key": tuple(d["key"])}) for d in case.prior]
    except (TypeError, KeyError) as exc:
        return Verdict(case.case_id, repetition, "error", [f"bad input: {exc}"])
    try:
        items = triage(findings, case.nodes, case.bases, prior, text_agent)
    except FormError as exc:
        v = Verdict(case.case_id, repetition, "fail", [f"answer off schema: {exc}"])
    except (
        AgentUnavailable,
        RuntimeError,
        ValueError,
        OSError,
        subprocess.TimeoutExpired,
    ) as exc:
        v = Verdict(case.case_id, repetition, "error", [f"agent: {exc}"])
    else:
        reasons = judge(case, items)
        v = Verdict(case.case_id, repetition, "fail" if reasons else "pass", reasons)
    v.cost_usd = cost[0] if cost else None
    return v


def run(
    cases: Iterable[Case],
    *,
    repeat: int,
    out: Path,
    agent: Agent,
    budget: SoftBudget,
) -> tuple[list[Verdict], list[str]]:
    """Run each case `repeat` times; write `cases/<id>/<rep>.json`."""
    verdicts: list[Verdict] = []
    done: list[str] = []
    for case in cases:
        stop = False
        for rep in range(1, repeat + 1):
            v = run_case(case, rep, agent)
            verdicts.append(v)
            path = out / "cases" / case.case_id / f"{rep}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({**v.__dict__, "adjudicated": case.adjudicated}, indent=2)
                + "\n",
                encoding="utf-8",
            )
            if not budget.add(v.cost_usd):
                stop = True
                break
        done.append(case.case_id)
        if stop:
            break
    return verdicts, done


# --- compare -------------------------------------------------------------------


def passes(run_dir: Path) -> dict[str, tuple[int, int, bool]]:
    """case_id -> (passes, repetitions run, adjudicated)."""
    out: dict[str, tuple[int, int, bool]] = {}
    for path in sorted((run_dir / "cases").glob("*/*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        p, n, adj = out.get(data["case_id"], (0, 0, True))
        out[data["case_id"]] = (
            p + (data["outcome"] == "pass"),
            n + 1,
            adj and data["adjudicated"],
        )
    return out


def compare(a: Path, b: Path, repeat: int) -> tuple[int, list[str]]:
    """Per-case lines and exit code: 1 when an adjudicated case regressed.

    With repeat > 1 a case regresses only when its pass count drops by more
    than one repetition (spec §8)."""
    pa, pb = passes(a), passes(b)
    lines, regressed = [], False
    slack = 1 if repeat > 1 else 0
    for cid in sorted(set(pa) | set(pb)):
        if cid not in pa or cid not in pb:
            lines.append(f"{cid}: missing in {'A' if cid not in pa else 'B'}")
            continue
        (xa, na, adj), (xb, nb, _) = pa[cid], pb[cid]
        tag = ""
        if xb < xa - slack:
            tag = "regressed" if adj else "regressed (draft, not scored)"
            regressed = regressed or adj
        elif xb > xa + slack:
            tag = "fixed"
        elif 0 < xb < nb:
            tag = "flaky"
        lines.append(f"{cid}: {xa}/{na} -> {xb}/{nb} {tag}".rstrip())
    for name, p in (("A", pa), ("B", pb)):
        scored = [v for v in p.values() if v[2]]
        good = sum(v[0] for v in scored)
        total = sum(v[1] for v in scored)
        lines.append(f"pass rate {name}: {good}/{total} (adjudicated)")
    return (1 if regressed else 0), lines
