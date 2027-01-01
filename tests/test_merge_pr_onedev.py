"""scripts/forge/onedev-merge.sh: the agent merge of a OneDev pull request.

Same fake server as test_review_pr_onedev.py. The pull request of the
synthetic fleet changes `a.py`; the list of critical paths is a file of the
test, so each case decides whether that change is critical.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tests.test_review_pr import _git
from tests.test_review_pr_onedev import AUTHOR_ID, PROJECT, REVIEWER, TOKEN, OneDevFleet

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "forge" / "onedev-merge.sh"
LABEL = "human-merge-required"
LABEL_SPEC = {"id": 3, "name": LABEL}
GREEN = [{"id": 10, "jobName": "test", "status": "SUCCESSFUL"}]


class MergeFleet(OneDevFleet):
    """An approved, green, non-critical pull request, ready to merge."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.contract = tmp_path / "critical.toml"
        self.write_contract("contracts/**")
        self.ready()

    def write_contract(self, *paths: str, repo: str = "demo") -> None:
        listed = ", ".join(f'"{p}"' for p in paths)
        self.contract.write_text(
            f'label = "{LABEL}"\n\n[repo.{repo}]\npaths = [{listed}]\n'
        )

    def approval(self, user: int = REVIEWER["id"], update: int = 50) -> dict:
        return {
            "requestId": 31,
            "userId": user,
            "updateId": update,
            "status": "APPROVED",
        }

    def ready(self, **changes: object) -> None:
        state: dict[str, object] = {
            "pr": {
                "id": 31,
                "number": 7,
                "status": "OPEN",
                "targetBranch": "master",
                "submitterId": AUTHOR_ID,
                "mergeStrategy": "SQUASH_SOURCE_BRANCH_COMMITS",
                "title": "docs: a change",
            },
            "reviews": [self.approval()],
            "comments": [self.verdict_comment("APPROVED", self.head_sha)],
            "builds": list(GREEN),
            "labels": [],
            "label_specs": [LABEL_SPEC],
        }
        state.update(changes)
        self.write_state(**state)

    def merge(self, *args: str, **env_extra: str) -> subprocess.CompletedProcess[str]:
        env = self.env(CRITICAL_PATHS=str(self.contract), **env_extra)
        for key in ("MERGE_APP_ID", "MERGE_APP_KEY", "AGENT_LOGIN", "MERGE_ONEDEV_ENV"):
            if key not in env_extra:
                env.pop(key, None)
        return subprocess.run(
            ["sh", str(SCRIPT), "demo", "7", *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def curl_calls(self) -> str:
        return self.curl_log.read_text() if self.curl_log.exists() else ""


@pytest.fixture
def mf(tmp_path: Path) -> MergeFleet:
    return MergeFleet(tmp_path)


def assert_not_merged(mf: MergeFleet) -> None:
    assert mf.state()["pr"]["status"] == "OPEN"
    assert "merged_by" not in mf.state()
    assert "/31/merge" not in mf.curl_calls()


def test_ready_pull_request_is_merged(mf: MergeFleet) -> None:
    res = mf.merge()
    assert res.returncode == 0, res.stderr
    state = mf.state()
    assert state["pr"]["status"] == "MERGED"
    assert state["merged_by"] == REVIEWER["id"]
    assert f"merged: {PROJECT}#7 at {mf.head_sha} as reviewer-bot" in res.stdout
    assert "branch_deleted" not in state
    assert mf.gh_calls() == ""


def test_merge_carries_a_commit_message(mf: MergeFleet) -> None:
    """Measured on the first real merge: no body, an empty commit message."""
    assert mf.merge().returncode == 0
    assert mf.state()["merge_message"] == "docs: a change (#7)\n"


def test_pull_request_without_a_title_is_not_merged(mf: MergeFleet) -> None:
    pr = dict(mf.state()["pr"], title="")
    mf.ready(pr=pr)
    res = mf.merge()
    assert res.returncode == 2
    assert "no title" in res.stderr
    assert_not_merged(mf)


def test_token_never_on_a_command_line_or_in_output(mf: MergeFleet) -> None:
    res = mf.merge()
    assert res.returncode == 0, res.stderr
    assert TOKEN not in mf.curl_calls()
    assert TOKEN not in res.stdout + res.stderr


def test_author_account_may_merge_after_another_agents_approval(mf: MergeFleet) -> None:
    """Owner decision 2026-12-15, question 1."""
    mf.write_profile(login="author-bot")
    mf.ready(me={"id": AUTHOR_ID, "name": "author-bot"})
    res = mf.merge()
    assert res.returncode == 0, res.stderr
    assert mf.state()["merged_by"] == AUTHOR_ID


def test_dry_run_checks_everything_and_merges_nothing(mf: MergeFleet) -> None:
    res = mf.merge("--dry-run")
    assert res.returncode == 0, res.stderr
    assert "dry-run: POST" in res.stdout
    assert_not_merged(mf)


def test_delete_branch_is_a_separate_call(mf: MergeFleet) -> None:
    assert mf.merge("--delete-branch").returncode == 0
    assert mf.state()["branch_deleted"] is True


def test_failed_branch_deletion_does_not_fail_the_merge(mf: MergeFleet) -> None:
    mf.ready(fail_delete_branch=True)
    res = mf.merge("--delete-branch")
    assert res.returncode == 0
    assert "not deleted" in res.stderr
    assert mf.state()["pr"]["status"] == "MERGED"


# --- profile and call ------------------------------------------------------


def test_without_env_file_nothing_is_called(mf: MergeFleet) -> None:
    res = mf.merge(REVIEW_ONEDEV_ENV="")
    assert res.returncode == 2
    assert "no agent profile" in res.stderr
    assert mf.curl_calls() == ""


def test_merge_pr_sh_still_refuses_a_onedev_origin(mf: MergeFleet) -> None:
    """The GitHub harness is untouched: it does not route to this script."""
    res = subprocess.run(
        ["sh", str(ROOT / "merge-pr.sh"), "demo", "7"],
        env=mf.env(CRITICAL_PATHS=str(mf.contract)),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 2
    assert "does not look like GitHub" in res.stderr
    assert mf.curl_calls() == ""


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("demo",),
        ("demo", "x"),
        ("demo", "7", "--admin"),
        ("demo", "7", "--squash", "--merge"),
    ],
)
def test_bad_arguments_are_2(mf: MergeFleet, args: tuple[str, ...]) -> None:
    res = subprocess.run(
        ["sh", str(SCRIPT), *args],
        env=mf.env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 2
    assert mf.curl_calls() == ""


def test_merge_env_file_wins_over_the_review_one(
    mf: MergeFleet, tmp_path: Path
) -> None:
    other = tmp_path / "other.env"
    other.write_text("ONEDEV_SERVER_URL=http://elsewhere.test\n")
    res = mf.merge(MERGE_ONEDEV_ENV=str(other))
    assert res.returncode == 2
    assert "has no ONEDEV_ACCESS_TOKEN" in res.stderr


def test_wrong_account_is_refused_before_any_fact(mf: MergeFleet) -> None:
    mf.ready(me={"id": 5, "name": "someone-else"})
    res = mf.merge()
    assert res.returncode == 2
    assert "wrong account" in res.stderr
    assert_not_merged(mf)


def test_agent_login_must_agree_with_the_profile(mf: MergeFleet) -> None:
    res = mf.merge(AGENT_LOGIN="another-bot")
    assert res.returncode == 2
    assert "wrong account" in res.stderr


def test_app_mode_is_not_offered(mf: MergeFleet) -> None:
    res = mf.merge(MERGE_APP_ID="1", MERGE_APP_KEY="/x")
    assert res.returncode == 2
    assert "App mode is not offered on OneDev" in res.stderr
    assert mf.curl_calls() == ""


def test_closed_pull_request(mf: MergeFleet) -> None:
    pr = dict(mf.state()["pr"], status="MERGED")
    mf.ready(pr=pr)
    res = mf.merge()
    assert res.returncode == 2
    assert "is not open" in res.stderr
    # The bell reads this line (bell.ALREADY_MERGED).
    assert res.stdout == f"already merged: {PROJECT}#7 head {mf.head_sha}\n"
    assert "/31/merge" not in mf.curl_calls()


def test_discarded_pull_request_is_not_called_merged(mf: MergeFleet) -> None:
    mf.ready(pr=dict(mf.state()["pr"], status="DISCARDED"))
    res = mf.merge()
    assert res.returncode == 2
    assert "is not open" in res.stderr
    assert "already merged" not in res.stdout


def test_strategy_must_match_the_pull_request(mf: MergeFleet) -> None:
    res = mf.merge("--merge")
    assert res.returncode == 2
    assert "merge strategy on the forge" in res.stderr
    assert_not_merged(mf)


def test_matching_other_strategy_merges(mf: MergeFleet) -> None:
    pr = dict(mf.state()["pr"], mergeStrategy="CREATE_MERGE_COMMIT")
    mf.ready(pr=pr)
    assert mf.merge("--merge").returncode == 0


# --- pins ------------------------------------------------------------------


def test_expect_head_mismatch_is_5(mf: MergeFleet) -> None:
    res = mf.merge("--expect-head", "0" * 40)
    assert res.returncode == 5
    assert_not_merged(mf)


def test_expect_head_match_merges(mf: MergeFleet) -> None:
    assert mf.merge("--expect-head", mf.head_sha).returncode == 0


def test_expect_base_mismatch_is_5(mf: MergeFleet) -> None:
    res = mf.merge("--expect-base", "0" * 40)
    assert res.returncode == 5
    assert "base moved" in res.stderr
    assert_not_merged(mf)


def test_missing_base_pin_is_said_out_loud(mf: MergeFleet) -> None:
    res = mf.merge()
    assert "the base is NOT pinned" in res.stderr


def test_head_moved_between_checks_and_merge_is_4(mf: MergeFleet) -> None:
    mf.ready(move_head_at=3)
    res = mf.merge()
    assert res.returncode == 4, res.stderr
    assert "head moved" in res.stderr
    assert_not_merged(mf)


def test_forge_refusal_is_4(mf: MergeFleet) -> None:
    mf.ready(fail_merge=True)
    res = mf.merge()
    assert res.returncode == 4
    assert "rejected" in res.stderr
    assert mf.state()["pr"]["status"] == "OPEN"


def test_accepted_call_without_a_merged_status_is_4(mf: MergeFleet) -> None:
    mf.ready(merge_is_a_no_op=True)
    res = mf.merge()
    assert res.returncode == 4
    assert "the status is 'OPEN'" in res.stderr


def test_label_added_after_the_checks_is_3(mf: MergeFleet) -> None:
    mf.ready(late={"label": {"id": 201, "requestId": 31, "specId": 3}})
    res = mf.merge()
    assert res.returncode == 3, res.stderr
    assert "appeared after the checks" in res.stderr
    assert_not_merged(mf)


def test_strategy_changed_after_the_checks_is_4(mf: MergeFleet) -> None:
    mf.ready(late={"strategy": "CREATE_MERGE_COMMIT"})
    res = mf.merge()
    assert res.returncode == 4, res.stderr
    assert "changed after the checks" in res.stderr
    assert_not_merged(mf)


def test_base_moved_after_the_checks_is_4(mf: MergeFleet) -> None:
    mf.ready(late={"base": {"origin": str(mf.origin), "sha": mf.head_sha}})
    res = mf.merge()
    assert res.returncode == 4, res.stderr
    assert "moved to" in res.stderr
    assert_not_merged(mf)


# --- label and critical paths ----------------------------------------------


def test_label_leaves_the_merge_to_a_human(mf: MergeFleet) -> None:
    mf.ready(labels=[{"id": 201, "requestId": 31, "specId": 3}])
    res = mf.merge()
    assert res.returncode == 3
    assert f"label '{LABEL}'" in res.stderr
    assert_not_merged(mf)


def test_another_label_does_not_stop_the_merge(mf: MergeFleet) -> None:
    mf.ready(
        labels=[{"id": 201, "requestId": 31, "specId": 4}],
        label_specs=[LABEL_SPEC, {"id": 4, "name": "human-merge-required-not"}],
    )
    assert mf.merge().returncode == 0


def test_critical_path_refuses_and_adds_the_label(mf: MergeFleet) -> None:
    mf.write_contract("a.py")
    res = mf.merge()
    assert res.returncode == 3
    assert "touches critical path(s)" in res.stderr
    assert "a.py" in res.stderr
    assert mf.state()["labels"] == [{"requestId": 31, "specId": 3, "id": 201}]
    assert_not_merged(mf)


def test_critical_path_dry_run_refuses_and_writes_nothing(mf: MergeFleet) -> None:
    mf.write_contract("a.py")
    res = mf.merge("--dry-run")
    assert res.returncode == 3
    assert mf.state()["labels"] == []


def test_critical_path_with_the_label_already_there(mf: MergeFleet) -> None:
    mf.write_contract("a.py")
    mf.ready(labels=[{"id": 201, "requestId": 31, "specId": 3}])
    res = mf.merge()
    assert res.returncode == 3
    assert len(mf.state()["labels"]) == 1


def test_critical_path_without_a_label_definition_still_refuses(mf: MergeFleet) -> None:
    mf.write_contract("a.py")
    mf.ready(label_specs=[])
    res = mf.merge()
    assert res.returncode == 3
    assert "could not be added" in res.stderr


@pytest.mark.parametrize(
    "name", ["contracts/ф.py", 'contracts/a"b.py', "contracts/a\tb.py"]
)
def test_critical_path_with_a_name_git_would_quote(mf: MergeFleet, name: str) -> None:
    """git prints such a name in C quotes unless asked for raw names; the
    quoted form matches no pattern and the pull request would be merged."""
    seed = mf.tmp / "seed"
    (seed / "contracts").mkdir()
    (seed / name).write_text("x\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "odd name", cwd=seed)
    head = _git("rev-parse", "HEAD", cwd=seed)
    _git("push", "-q", "origin", "HEAD:refs/pulls/7/head", cwd=seed)
    mf.ready(
        updates=[{"id": 50, "headCommitHash": head, "requestId": 31}],
        comments=[mf.verdict_comment("APPROVED", head)],
    )
    res = mf.merge()
    assert res.returncode == 3, res.stderr
    assert "touches critical path(s)" in res.stderr
    assert_not_merged(mf)


def test_repository_missing_from_the_list_is_refused(mf: MergeFleet) -> None:
    mf.write_contract("a.py", repo="other")
    res = mf.merge()
    assert res.returncode == 2
    assert "unknown" in res.stderr
    assert_not_merged(mf)


def test_list_without_a_label_name_is_refused(mf: MergeFleet) -> None:
    mf.contract.write_text('[repo.demo]\npaths = ["x"]\n')
    res = mf.merge()
    assert res.returncode == 2
    assert "no label named" in res.stderr


# --- the verdict -----------------------------------------------------------


def test_no_review_at_all(mf: MergeFleet) -> None:
    mf.ready(reviews=[], comments=[])
    res = mf.merge()
    assert res.returncode == 3
    assert "no approving verdict" in res.stderr
    assert_not_merged(mf)


def test_approval_without_our_verdict_comment_is_not_enough(mf: MergeFleet) -> None:
    """A click on Approve in the UI is not a review-pr.sh verdict."""
    mf.ready(comments=[])
    assert mf.merge().returncode == 3
    assert_not_merged(mf)


def test_verdict_comment_of_another_account_does_not_pair(mf: MergeFleet) -> None:
    comment = dict(mf.verdict_comment("APPROVED", mf.head_sha), userId=5)
    mf.ready(comments=[comment])
    assert mf.merge().returncode == 3


def test_comment_that_said_changes_requested_does_not_pair(mf: MergeFleet) -> None:
    """The record says APPROVED, the body published with it says otherwise."""
    mf.ready(comments=[mf.verdict_comment("CHANGES_REQUESTED", mf.head_sha)])
    assert mf.merge().returncode == 3
    assert_not_merged(mf)


def test_later_changes_requested_comment_overrides_an_approving_one(
    mf: MergeFleet,
) -> None:
    mf.ready(
        comments=[
            mf.verdict_comment("APPROVED", mf.head_sha, comment_id=90),
            mf.verdict_comment("CHANGES_REQUESTED", mf.head_sha, comment_id=91),
        ]
    )
    assert mf.merge().returncode == 3
    assert_not_merged(mf)


def test_comment_with_two_verdict_lines_is_not_a_verdict(mf: MergeFleet) -> None:
    comment = mf.verdict_comment("APPROVED", mf.head_sha)
    comment["content"] += "\n" + comment["content"].splitlines()[-1]
    mf.ready(comments=[comment])
    assert mf.merge().returncode == 3
    assert_not_merged(mf)


def test_earlier_unrelated_comments_do_not_hide_the_verdict(mf: MergeFleet) -> None:
    chatter = {"id": 95, "userId": 6, "requestId": 31, "content": "thanks"}
    mf.ready(comments=[mf.verdict_comment("APPROVED", mf.head_sha), chatter])
    assert mf.merge().returncode == 0


def _attestation(mf: MergeFleet, head: str, kind: str = "prose-only") -> dict:
    """What review-pr.sh published on a docs-only pull request (live, 2026-12-15)."""
    comment = mf.verdict_comment("APPROVED", head)
    scope = f"<!-- ai-prosto-scope-review version=1 kind={kind} head={head} -->"
    line = comment["content"].splitlines()[-1]
    comment["content"] = f"## Automated scope attestation\n\n{scope}\n\n\n{line}"
    return comment


@pytest.mark.parametrize("kind", ["prose-only", "kit-filtered"])
def test_scope_attestation_counts_as_a_verdict(mf: MergeFleet, kind: str) -> None:
    mf.ready(comments=[_attestation(mf, mf.head_sha, kind)])
    assert mf.merge().returncode == 0


def test_scope_attestation_for_another_head_does_not_count(mf: MergeFleet) -> None:
    comment = _attestation(mf, "1" * 40)
    line = f"<!-- onedev-review-verdict state=APPROVED head={mf.head_sha} -->"
    comment["content"] = comment["content"].rsplit("\n", 1)[0] + "\n" + line
    mf.ready(comments=[comment])
    assert mf.merge().returncode == 3
    assert_not_merged(mf)


def test_bare_verdict_line_without_a_driver_marker_does_not_count(
    mf: MergeFleet,
) -> None:
    line = f"<!-- onedev-review-verdict state=APPROVED head={mf.head_sha} -->"
    mf.ready(comments=[{"id": 90, "userId": 6, "requestId": 31, "content": line}])
    assert mf.merge().returncode == 3
    assert_not_merged(mf)


def test_verdict_for_an_older_head_is_not_enough(mf: MergeFleet) -> None:
    mf.ready(comments=[mf.verdict_comment("APPROVED", "1" * 40)])
    assert mf.merge().returncode == 3
    assert_not_merged(mf)


def test_approval_on_an_older_update_is_not_enough(mf: MergeFleet) -> None:
    """Measured 2026-12-15: a hand-added reviewer keeps APPROVED after a push."""
    mf.ready(
        updates=[
            {"id": 49, "headCommitHash": "1" * 40, "requestId": 31},
            {"id": 50, "headCommitHash": mf.head_sha, "requestId": 31},
        ],
        reviews=[mf.approval(update=49)],
    )
    assert mf.merge().returncode == 3
    assert_not_merged(mf)


def test_authors_own_approval_does_not_count(mf: MergeFleet) -> None:
    comment = dict(mf.verdict_comment("APPROVED", mf.head_sha), userId=AUTHOR_ID)
    mf.ready(reviews=[mf.approval(user=AUTHOR_ID)], comments=[comment])
    assert mf.merge().returncode == 3
    assert_not_merged(mf)


def test_changes_requested_by_anyone_is_3(mf: MergeFleet) -> None:
    other = {
        "requestId": 31,
        "userId": 2,
        "updateId": 50,
        "status": "REQUESTED_FOR_CHANGES",
    }
    mf.ready(reviews=[mf.approval(), other])
    res = mf.merge()
    assert res.returncode == 3
    assert "requested changes" in res.stderr


def test_pending_reviewer_is_2(mf: MergeFleet) -> None:
    other = {"requestId": 31, "userId": 2, "updateId": None, "status": "PENDING"}
    mf.ready(reviews=[mf.approval(), other])
    res = mf.merge()
    assert res.returncode == 2
    assert "have not answered yet" in res.stderr
    assert_not_merged(mf)


def test_excluded_reviewer_does_not_block(mf: MergeFleet) -> None:
    other = {"requestId": 31, "userId": 2, "updateId": None, "status": "EXCLUDED"}
    mf.ready(reviews=[mf.approval(), other])
    assert mf.merge().returncode == 0


# --- the build -------------------------------------------------------------


@pytest.mark.parametrize(
    ("builds", "code"),
    [
        ([], 2),
        ([{"id": 10, "jobName": "test", "status": "RUNNING"}], 2),
        ([{"id": 10, "jobName": "test", "status": "FAILED"}], 6),
        ([{"id": 10, "jobName": "test", "status": "CANCELLED"}], 6),
        ([{"id": 10, "jobName": "test", "status": "TIMED_OUT"}], 6),
        ([{"id": 10, "jobName": "lint", "status": "SUCCESSFUL"}], 2),
        (
            [
                {"id": 10, "jobName": "test", "status": "SUCCESSFUL"},
                {"id": 11, "jobName": "test", "status": "FAILED"},
            ],
            6,
        ),
    ],
)
def test_build_must_be_green(mf: MergeFleet, builds: list, code: int) -> None:
    mf.ready(builds=builds)
    res = mf.merge()
    assert res.returncode == code, res.stderr
    assert "build 'test'" in res.stderr
    assert_not_merged(mf)


def test_required_job_name_is_configurable(mf: MergeFleet) -> None:
    mf.ready(builds=[{"id": 10, "jobName": "ci", "status": "SUCCESSFUL"}])
    assert mf.merge(MERGE_ONEDEV_JOB="ci").returncode == 0
