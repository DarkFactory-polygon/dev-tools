"""scripts/forge/onedev-pending.sh: who waits for a review on OneDev."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tests.test_review_pr_onedev import AUTHOR_ID, REVIEWER, TOKEN, OneDevFleet

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "forge" / "onedev-pending.sh"


def pending(fleet: OneDevFleet, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(SCRIPT), *(args or ("demo",))],
        env=fleet.env(),
        capture_output=True,
        text=True,
        check=False,
    )


def review(user: int, status: str) -> dict:
    return {"requestId": 31, "userId": user, "updateId": 50, "status": status}


@pytest.fixture
def fleet(tmp_path: Path) -> OneDevFleet:
    return OneDevFleet(tmp_path)


def test_pending_review_of_the_account_is_listed(fleet: OneDevFleet) -> None:
    fleet.write_state(reviews=[review(REVIEWER["id"], "PENDING")])
    res = pending(fleet)
    assert res.returncode == 0, res.stderr
    assert res.stdout == f"7 {fleet.head_sha}\n"


@pytest.mark.parametrize(
    "reviews",
    [
        [],
        [review(AUTHOR_ID, "PENDING")],
        [review(REVIEWER["id"], "APPROVED")],
        [review(REVIEWER["id"], "REQUESTED_FOR_CHANGES")],
    ],
)
def test_nothing_waits_for_the_account(fleet: OneDevFleet, reviews: list) -> None:
    fleet.write_state(reviews=reviews)
    res = pending(fleet)
    assert res.returncode == 0, res.stderr
    assert res.stdout == ""


def test_closed_pull_request_is_not_listed(fleet: OneDevFleet) -> None:
    pr = dict(fleet.state()["pr"], status="MERGED")
    fleet.write_state(pr=pr, reviews=[review(REVIEWER["id"], "PENDING")])
    res = pending(fleet)
    assert res.returncode == 0 and res.stdout == ""


def test_it_only_reads(fleet: OneDevFleet) -> None:
    fleet.write_state(reviews=[review(REVIEWER["id"], "PENDING")])
    before = fleet.state()
    res = pending(fleet)
    assert res.returncode == 0
    after = fleet.state()
    after.pop("updates_reads")  # the fake server's own counter
    assert after == before
    log = fleet.curl_log.read_text()
    assert "POST" not in log and "DELETE" not in log
    assert TOKEN not in log and TOKEN not in res.stdout + res.stderr


def test_unanswering_forge_is_an_error_not_an_empty_list(fleet: OneDevFleet) -> None:
    fleet.write_state(token="another")
    res = pending(fleet)
    assert res.returncode == 4 and res.stdout == ""


@pytest.mark.parametrize("args", [("demo", "7"), ("../demo",), ("nope",)])
def test_bad_arguments(fleet: OneDevFleet, args: tuple[str, ...]) -> None:
    res = subprocess.run(
        ["sh", str(SCRIPT), *args],
        env=fleet.env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 2 and res.stdout == ""
