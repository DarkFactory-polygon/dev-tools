"""bell-metrics: the sample, the limits and the three verdicts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import bell_metrics as m

AT = "2026-12-23T10:00:00Z"


def _claim(ident: str, attempt: int = 1) -> dict[str, Any]:
    return {"at": AT, "card": ident, "repo": "kit", "attempt": attempt, "step": "claim"}


def _step(
    ident: str, step: str, state: str, code: int | None = 0, why: str = "", pr: int = 0
) -> dict[str, Any]:
    return {"at": "2026-12-23T11:30:00Z", "card": ident, "repo": "kit", "attempt": 1,
            "step": step, "state": state, "exit": code, "why": why, "pr": pr}  # fmt: skip


def _merged(ident: str, pr: int = 1) -> list[dict[str, Any]]:
    return [
        _claim(ident),
        _step(ident, "author", "authored", pr=pr),
        _step(ident, "review", "reviewed", pr=pr),
        _step(ident, "merge", "merged", pr=pr),
    ]


def _cards(events: list[dict[str, Any]], *broker: dict[str, Any]) -> list[m.Card]:
    return m.build_cards(events, broker)


def _ten(**changes: Any) -> list[m.Card]:
    cards = [
        m.Card(f"DFY-{n}", "kit", AT, AT, state="merged", approvals=1,
               labels=frozenset({"evaluated"}))
        for n in range(40, 50)
    ]  # fmt: skip
    for name, value in changes.items():
        setattr(cards[0], name, value)
    return cards


def test_ten_good_evaluated_cards_allow_a_pilot() -> None:
    verdict = m.judge(_ten())
    assert verdict.status == "READY FOR PILOT"
    assert "a human merges" in verdict.reasons[0]


def test_a_card_without_evaluation_is_not_a_correct_approval() -> None:
    verdict = m.judge(_ten(labels=frozenset()))
    assert verdict == m.Verdict("INSUFFICIENT DATA", ["not `evaluated` yet: DFY-40"])


def test_nine_cards_are_not_enough() -> None:
    assert m.judge(_ten()[1:]).status == "INSUFFICIENT DATA"
    assert m.judge([]).status == "INSUFFICIENT DATA"


@pytest.mark.parametrize(
    "changes",
    [{"labels": frozenset({"evaluated", "false-approve"})}, {"infra": 2}],
)
def test_a_broken_limit_is_not_ready_even_in_a_short_sample(
    changes: dict[str, Any],
) -> None:
    assert m.judge(_ten(**changes)).status == "NOT READY"
    assert m.judge(_ten(**changes)[:1]).status == "NOT READY"


@pytest.mark.parametrize(("bad", "status"), [(2, "READY FOR PILOT"), (3, "NOT READY")])
def test_false_block_limit(bad: int, status: str) -> None:
    cards = _ten()
    for card in cards[:bad]:
        card.labels |= {"false-block"}
    assert m.judge(cards).status == status


@pytest.mark.parametrize(("bad", "status"), [(3, "READY FOR PILOT"), (4, "NOT READY")])
def test_unplanned_human_limit(bad: int, status: str) -> None:
    cards = _ten()
    for card in cards[:bad]:
        card.state, card.why = "owner", "changes-requested"
    assert m.judge(cards).status == status


@pytest.mark.parametrize("why", ["human-merge", "after-fix", "no-merge-grant"])
def test_a_planned_human_is_counted_apart(why: str) -> None:
    (card,) = _cards([_claim("DFY-40"), _step("DFY-40", "merge", "owner", 3, why)])
    assert (card.autonomous, card.human) == (True, "planned")


def test_a_red_build_is_an_unplanned_human_not_an_outage() -> None:
    step = _step("DFY-40", "merge", "owner", 6, "build-failed")
    (card,) = _cards([_claim("DFY-40"), step])
    assert (card.autonomous, card.human, card.infra) == (False, "unplanned", 0)


def test_a_retry_keeps_the_history_of_the_card() -> None:
    events = [
        _claim("DFY-40"),
        _step("DFY-40", "author", "authored", pr=1),
        _step("DFY-40", "review", "failed", 2, pr=1),
        *_merged("DFY-40", pr=2),
    ]
    events[3]["attempt"] = 2
    broker = [
        {"at": AT, "task": "a", "step": "admitted", "title": "DFY-40: x"},
        {"at": AT, "task": "a", "step": "agent", "total_cost_usd": 1.0},
        {"at": AT, "task": "b", "step": "admitted", "title": "DFY-40: x"},
        {"at": AT, "task": "b", "step": "agent", "total_cost_usd": 0.5},
        {"at": AT, "task": "c", "step": "rework-admitted", "repo": "kit", "pr": 2},
        {"at": AT, "task": "c", "step": "agent", "total_cost_usd": 0.25},
        {"at": AT, "task": "d", "step": "review-admitted", "repo": "other", "pr": 2},
        {"at": AT, "task": "d", "step": "model-half", "code": 0},
    ]
    (card,) = _cards(events, *broker)
    assert (card.attempts, card.infra, card.cost) == (2, 1, 1.75)
    assert (card.state, card.human) == ("merged", "unplanned")
    assert not card.model_review  # the same number in another repository


def test_one_outage_over_many_ticks_is_one_failure() -> None:
    down = _step("DFY-40", "review", "authored", None, "bell-error")
    (card,) = _cards([_claim("DFY-40"), down, down, down, *_merged("DFY-40")[2:]])
    assert card.infra == 1


def test_waiting_for_the_build_is_no_failure_until_it_expires() -> None:
    wait = _step("DFY-40", "merge", "reviewed", 2)
    (card,) = _cards([_claim("DFY-40"), wait, wait])
    assert (card.infra, card.state) == (0, "active")
    (card,) = _cards([_claim("DFY-40"), wait, _step("DFY-40", "merge", "failed", 2)])
    assert card.infra == 1


def test_an_agent_without_a_result_is_no_infrastructure_failure() -> None:
    (card,) = _cards([_claim("DFY-40"), _step("DFY-40", "author", "failed", 3)])
    assert (card.infra, card.human) == (0, "unplanned")


def test_only_prose_cards_leave_the_sample() -> None:
    review = {"at": AT, "step": "review-admitted", "repo": "kit"}
    cards = _cards(
        [*_merged("DFY-40", 1), *_merged("DFY-41", 2), _claim("DFY-42"),
         _step("DFY-42", "author", "failed", 4), _claim("DFY-43")],
        {**review, "task": "a", "pr": 1}, {"at": AT, "task": "a", "step": "model-half"},
        {**review, "task": "b", "pr": 2},
        {"at": AT, "task": "b", "step": "scope-attested"},
    )  # fmt: skip
    # DFY-42 never got a review: a failure must not vanish from the sample.
    assert [c.ident for c in m.sample(cards)] == ["DFY-40", "DFY-42"]


def test_the_sample_is_the_last_ten() -> None:
    cards = [*_ten(labels=frozenset({"false-approve"})), *_ten()[:1]]
    assert len(m.sample(cards)) == m.WINDOW
    assert m.judge(m.sample(cards)).status == "READY FOR PILOT"


def test_history_before_the_journal_is_left_out() -> None:
    old = {"at": "2026-12-19T00:00:00Z", "task": "a", "step": "admitted",
           "title": "DFY-40: x"}  # fmt: skip
    paid = {**old, "step": "agent", "total_cost_usd": 9.0}
    cards = _cards([_step("DFY-38", "merge", "merged"), *_merged("DFY-40")], old, paid)
    assert [(c.ident, c.cost) for c in cards] == [("DFY-40", None)]


def test_unknown_cost_is_not_zero(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    events.write_text("".join(json.dumps(e) + "\n" for e in _merged("DFY-40")))
    text = m.report(events, tmp_path / "none", "", lambda _: frozenset())
    (row,) = [x for x in text.splitlines() if x.startswith("| DFY-40")]
    assert row.endswith("| 90 | N/A | N/A |")
    assert "INSUFFICIENT DATA" in text


def test_since_restarts_the_sample(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    rows = [*_merged("DFY-40"), *_merged("DFY-41")]
    events.write_text("".join(json.dumps(e) + "\n" for e in rows))
    text = m.report(events, tmp_path / "none", "DFY-41", lambda _: frozenset())
    assert "DFY-40" not in text
    with pytest.raises(m.DoorbellError):
        m.report(events, tmp_path / "none", "DFY-99", lambda _: frozenset())


def test_bound_of_the_false_approve_rate() -> None:
    assert m.false_approve_bound(10) == pytest.approx(0.2589, abs=1e-4)
    assert m.false_approve_bound(5) > m.false_approve_bound(10)
    assert "26%" in m._bound_line(_ten())
    assert "No bound" in m._bound_line([])


def test_empty_journal_prints_a_report(tmp_path: Path) -> None:
    text = m.report(tmp_path / "no", tmp_path / "none", "", lambda _: frozenset())
    assert "**INSUFFICIENT DATA**: 0 of 10 ended code cards" in text
