#!/usr/bin/env python3
"""bell-metrics — is the bell ready for a pilot in one more repository?

`make bell-metrics` reads and prints; it writes nothing. Sources:

* the bell's journal `events.jsonl`: claims, steps, exit codes, outcomes. It
  starts with the version that has this report, so the cards before it
  (DFY-34..38) are history and never part of the sample;
* the broker log: model or prose review, author cost, the suite's result;
* the tracker: the owner's labels `evaluated`, `false-approve`, `false-block`.

The sample is the last `WINDOW` ended code cards in order of their first claim.
A retry stays on its card: costs, failures and fix rounds of all attempts add
up. The verdict is one of

* `NOT READY`: a limit is already broken in the sample;
* `INSUFFICIENT DATA`: fewer cards than `WINDOW`, or some not `evaluated`;
* `READY FOR PILOT`: a pilot where a human merges. Merging without a human
  needs a decision of its own, whatever this report says.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from bell import BROKER_LOG, EVENTS, PLANNED, STATE_DIR, TRACKER_CMD
from doorbell import DoorbellError, mcp_call

WINDOW = 10
MIN_AUTONOMOUS = 7
MAX_FALSE_APPROVE = 0
MAX_FALSE_BLOCK = 2
MAX_INFRA = 1
CONFIDENCE = 0.95

EVALUATED, FALSE_APPROVE, FALSE_BLOCK = "evaluated", "false-approve", "false-block"
ENDED = ("merged", "owner", "failed")
# Exit codes that are the agent's or the reviewer's answer, not a broken tool.
ANSWERS = {"author": (0, 3), "rework": (0, 3), "review": (0, 1, 6), "merge": (0, 3, 6)}
CARD_TITLE = re.compile(r"^([A-Z][A-Z0-9]*-[0-9]+): ")

Record = dict[str, Any]
Labels = Callable[[str], frozenset[str]]


@dataclass
class Card:
    """All attempts of one card."""

    ident: str
    repo: str
    first: str
    last: str = ""
    attempts: int = 1
    state: str = "active"
    why: str = ""
    rework: int = 0
    infra: int = 0
    approvals: int = 0
    prs: set[int] = field(default_factory=set)
    model_review: bool = False
    prose_review: bool = False
    cost: float | None = None
    suite: str = "N/A"
    labels: frozenset[str] = frozenset()

    @property
    def is_code(self) -> bool:
        """Prose only when every review was prose; a card without one counts."""
        return self.model_review or not self.prose_review

    @property
    def autonomous(self) -> bool:
        """No unplanned human: one attempt that merged or ended as planned."""
        planned = self.state == "owner" and self.why in PLANNED
        return self.attempts == 1 and (self.state == "merged" or planned)

    @property
    def human(self) -> str:
        """The part a human had in the card."""
        if not self.autonomous:
            return "unplanned"
        return "planned" if self.state == "owner" else "none"


@dataclass(frozen=True)
class Verdict:
    """The answer and the reasons for it."""

    status: str
    reasons: list[str]


def read_records(path: Path) -> list[Record]:
    """The JSON objects of a log; a missing file is an empty one."""
    if not path.exists():
        return []
    records = []
    for number, line in enumerate(path.read_text().splitlines(), 1):
        try:
            record = json.loads(line)
        except ValueError:
            print(f"bell-metrics: {path}:{number}: not JSON", file=sys.stderr)
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def build_cards(events: Iterable[Record], broker: Iterable[Record]) -> list[Card]:
    """Join the journal and the broker log; cards in order of first claim."""
    cards: dict[str, Card] = {}
    broken = ""  # the step whose failure is already counted
    for event in events:
        ident, step = str(event["card"]), str(event["step"])
        if step == "claim":
            card = cards.setdefault(
                ident, Card(ident, str(event["repo"]), str(event["at"]))
            )
            card.attempts, card.state = int(event["attempt"]), "active"
            card.why, broken = "", ""
            continue
        card = cards.get(ident)
        if card is None:
            continue  # claimed before the journal: history
        broken = _add_step(card, step, event, broken)
    _add_broker(cards, broker)
    return list(cards.values())


def _add_step(card: Card, step: str, event: Record, broken: str) -> str:
    """Fold one step record in; returns the step that is failing now, if any."""
    card.last, card.why = str(event["at"]), str(event.get("why", ""))
    state, code = str(event["state"]), event.get("exit")
    card.state = state if state in ENDED else "active"
    if event.get("pr"):
        card.prs.add(int(event["pr"]))
    card.rework += step == "rework"
    card.approvals += step == "review" and code == 0
    # Exit 2 of the guard means "build still running": broken only at the end.
    waits = step == "merge" and code == 2 and state != "failed"
    answered = code is None or code in ANSWERS[step]
    if card.why != "bell-error" and (answered or waits):
        return ""
    # The bell retries a step every tick: one outage is one failure.
    card.infra += broken != step
    return step


def _add_broker(cards: dict[str, Card], broker: Iterable[Record]) -> None:
    """Cost, kind of review and suite result, by title or pull request."""
    by_pr = {(c.repo, pr): c for c in cards.values() for pr in c.prs}
    tasks: dict[str, Card] = {}
    for record in broker:
        task, step = str(record.get("task", "")), record.get("step")
        if step == "admitted":
            title = CARD_TITLE.match(str(record.get("title", "")))
            card = cards.get(title[1]) if title else None
        elif step in ("review-admitted", "rework-admitted"):
            card = by_pr.get((str(record.get("repo")), int(record.get("pr") or 0)))
        else:
            card = tasks.get(task)
        if card is None or str(record.get("at", "")) < card.first:
            continue
        tasks[task] = card
        if step == "agent" and record.get("total_cost_usd") is not None:
            card.cost = (card.cost or 0.0) + float(record["total_cost_usd"])
        elif step == "model-half":
            card.model_review = True
        elif step == "scope-attested":
            card.prose_review = True
        elif step == "tests" and "code" in record:
            broken = not record.get("sandbox_ok", True)
            card.suite = "N/A" if broken else "red" if record["code"] else "green"


def sample(cards: list[Card]) -> list[Card]:
    """The last `WINDOW` ended code cards."""
    return [c for c in cards if c.is_code and c.state in ENDED][-WINDOW:]


def judge(chosen: list[Card]) -> Verdict:
    """Compare the sample with the limits the owner set on 2026-12-22."""
    counts = {
        "false approve": (_labelled(chosen, FALSE_APPROVE), MAX_FALSE_APPROVE),
        "false block": (_labelled(chosen, FALSE_BLOCK), MAX_FALSE_BLOCK),
        "infrastructure failures": (sum(c.infra for c in chosen), MAX_INFRA),
        "cards with an unplanned human": (
            sum(not c.autonomous for c in chosen), WINDOW - MIN_AUTONOMOUS,
        ),
    }  # fmt: skip
    broken = [f"{k}: {n}, limit {top}" for k, (n, top) in counts.items() if n > top]
    if broken:
        return Verdict("NOT READY", broken)
    missing = []
    if len(chosen) < WINDOW:
        missing.append(f"{len(chosen)} of {WINDOW} ended code cards")
    if waiting := [c.ident for c in chosen if EVALUATED not in c.labels]:
        missing.append(f"not `{EVALUATED}` yet: {', '.join(waiting)}")
    if missing:
        return Verdict("INSUFFICIENT DATA", missing)
    return Verdict(
        "READY FOR PILOT", ["every limit holds; a human merges in the pilot"]
    )


def _labelled(cards: list[Card], label: str) -> int:
    return sum(label in c.labels for c in cards)


def false_approve_bound(approved: int) -> float:
    """One-sided upper bound of the rate after `approved` approvals, none false."""
    return 1 - (1 - CONFIDENCE) ** (1 / approved)


def render(cards: list[Card], chosen: list[Card], verdict: Verdict) -> str:
    """The report as markdown."""
    lines = [
        "# bell metrics", "",
        f"**{verdict.status}**: {'; '.join(verdict.reasons)}", "",
        ("| Card | Sample | Outcome | Human | Attempts | Fix rounds | Infra |"
        " Suite | Owner's labels | Minutes | Author $ | Review $ |"),
        "|---|---|---|---|--:|--:|--:|---|---|--:|--:|--:|",
        *(_row(card, card in chosen) for card in cards), "",
        "| Limit | Now | Allowed |", "|---|--:|--:|",
        f"| Ended code cards | {len(chosen)} | {WINDOW} |",
        (f"| False approve | {_labelled(chosen, FALSE_APPROVE)} |"
        f" {MAX_FALSE_APPROVE} |"),
        (f"| Without an unplanned human | {sum(c.autonomous for c in chosen)} |"
        f" at least {MIN_AUTONOMOUS} |"),
        (f"| False block | {_labelled(chosen, FALSE_BLOCK)} |"
        f" at most {MAX_FALSE_BLOCK} |"),
        (f"| Infrastructure failures | {sum(c.infra for c in chosen)} |"
        f" at most {MAX_INFRA} |"),
        f"| Evaluated by the owner | {_labelled(chosen, EVALUATED)} | {WINDOW} |", "",
        _bound_line(chosen),
        "Review cost is not recorded by the broker, so it is N/A, not zero.",
    ]  # fmt: skip
    return "\n".join(lines) + "\n"


def _row(card: Card, in_sample: bool) -> str:
    kind = "yes" if in_sample else "no" if card.is_code else "no, prose"
    outcome = f"{card.state} ({card.why})" if card.why else card.state
    ended = card.state in ENDED
    cells = [
        card.ident, kind, outcome, card.human if ended else "", card.attempts,
        card.rework, card.infra, card.suite, ", ".join(sorted(card.labels)),
        _minutes(card) if ended else "",
        "N/A" if card.cost is None else f"{card.cost:.2f}", "N/A",
    ]  # fmt: skip
    return "| " + " | ".join(str(c) for c in cells) + " |"


def _minutes(card: Card) -> str:
    begun, ended = (datetime.fromisoformat(t) for t in (card.first, card.last))
    return f"{(ended - begun).total_seconds() / 60:.0f}"


def _bound_line(chosen: list[Card]) -> str:
    approved = [c for c in chosen if c.approvals and EVALUATED in c.labels]
    if not approved or _labelled(chosen, FALSE_APPROVE):
        return "No bound on the false approve rate from this sample."
    return (
        f"{len(approved)} evaluated approvals, none false: the false approve rate"
        f" can still be up to {false_approve_bound(len(approved)):.0%} (one-sided"
        f" {CONFIDENCE:.0%}, independent approvals)."
    )


def tracker_labels(command: Path) -> Labels:
    """The labels of a card in the tracker, over its MCP launcher."""

    def labels(ident: str) -> frozenset[str]:
        args = {"project": ident.rsplit("-", 1)[0], "identifier": ident}
        result = mcp_call([str(command)], "get_issue", args)
        if not isinstance(result, dict) or result.get("isError"):
            raise DoorbellError(f"tracker get_issue {ident} failed")
        issue = (result.get("structuredContent") or {}).get("result")
        if not isinstance(issue, dict):
            raise DoorbellError(f"tracker returned no card {ident}")
        ours = (EVALUATED, FALSE_APPROVE, FALSE_BLOCK)
        titles = {str(x.get("title", "")).lower() for x in issue.get("labels") or []}
        return frozenset(titles.intersection(ours))

    return labels


def report(events: Path, broker_log: Path, since: str, labels: Labels) -> str:
    """Read the sources and render the report."""
    cards = build_cards(read_records(events), read_records(broker_log))
    if since:
        starts = [n for n, card in enumerate(cards) if card.ident == since]
        if not starts:
            raise DoorbellError(f"{since} is not in {events}")
        cards = cards[starts[0]:]  # fmt: skip
    for card in cards:
        card.labels = labels(card.ident)
    chosen = sample(cards)
    return render(cards, chosen, judge(chosen))


def main(argv: list[str] | None = None) -> int:
    """Entry point; 0 a report was printed, 1 a source failed."""
    parser = argparse.ArgumentParser(prog="bell-metrics", description=__doc__)
    parser.add_argument("--events", type=Path, default=STATE_DIR / EVENTS)
    parser.add_argument("--broker-log", type=Path, default=BROKER_LOG)
    parser.add_argument("--tracker-cmd", type=Path, default=TRACKER_CMD)
    parser.add_argument("--since", default="", help="first card of the sample")
    args = parser.parse_args(argv)
    try:
        labels = tracker_labels(args.tracker_cmd.expanduser())
        text = report(
            args.events.expanduser(), args.broker_log.expanduser(), args.since, labels
        )
    except (DoorbellError, OSError) as err:
        print(f"bell-metrics: {err}", file=sys.stderr)
        return 1
    print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
