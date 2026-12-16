"""doorbell: one trigger per event, and the existing scripts keep the rules."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "doorbell.py"
HEAD = "a" * 40


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("doorbell", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["doorbell"] = module
    spec.loader.exec_module(module)
    return module


db = _load()


class FakeRun:
    """Records commands; answers `gh` with pulls and scripts with exit codes."""

    def __init__(self, pulls: Any, codes: list[int] | None = None) -> None:
        self.pulls = pulls
        self.codes = list(codes or [])
        self.calls: list[list[str]] = []

    def __call__(
        self, argv: list[str], timeout: int
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        if argv[0] == "gh":
            out = self.pulls if isinstance(self.pulls, str) else json.dumps(self.pulls)
            return subprocess.CompletedProcess(argv, 0, out)
        return subprocess.CompletedProcess(argv, self.codes.pop(0), "")

    @property
    def scripts(self) -> list[list[str]]:
        return [call for call in self.calls if call[0] != "gh"]


def _settings(tmp_path: Path, dry_run: bool = False) -> Any:
    return db.Settings(
        root=tmp_path,
        repos=[db.Repo(git_dir="devtools", slug="org/dev-tools")],
        reviewer="bot",
        state_file=tmp_path / "state.json",
        dry_run=dry_run,
    )


def _pull(number: int = 7, draft: bool = False) -> dict[str, Any]:
    return {"number": number, "headRefOid": HEAD, "isDraft": draft}


def _card(title: str, ident: str = "DFY-1") -> dict[str, Any]:
    return {"identifier": ident, "title": title}


def test_review_runs_the_two_step_flow_once(tmp_path: Path) -> None:
    run = FakeRun([_pull()], codes=[0, 0])
    report, failed = db.tick(_settings(tmp_path), run, None)
    first, second = run.scripts
    assert first[:4] == ["sh", str(db.HERE / "review-pr.sh"), "devtools", "7"]
    assert first[4:6] == ["--dry-run", "--write-verdict"]
    assert second[4] == "--use-verdict" and second[5] == first[6]
    assert not failed and "approve published" in report[0]

    again = FakeRun([_pull()])
    assert db.tick(_settings(tmp_path), again, None) == ([], False)
    assert again.scripts == []


def test_review_request_names_the_reviewer_account(tmp_path: Path) -> None:
    run = FakeRun([])
    db.tick(_settings(tmp_path), run, None)
    assert "review-requested:bot" in run.calls[0]
    assert run.calls[0][run.calls[0].index("-R") + 1] == "org/dev-tools"


def test_draft_is_not_reviewed(tmp_path: Path) -> None:
    run = FakeRun([_pull(draft=True)])
    assert db.tick(_settings(tmp_path), run, None) == ([], False)
    assert run.scripts == []


@pytest.mark.parametrize("code", [2, 3, 6])
def test_failed_dry_run_publishes_nothing_and_is_not_retried(
    tmp_path: Path, code: int
) -> None:
    run = FakeRun([_pull()], codes=[code])
    report, _ = db.tick(_settings(tmp_path), run, None)
    assert len(run.scripts) == 1
    assert f"exit {code}" in report[0]
    again = FakeRun([_pull()])
    db.tick(_settings(tmp_path), again, None)
    assert again.scripts == []


def test_budget_barrier_is_named_as_an_owner_decision(tmp_path: Path) -> None:
    run = FakeRun([_pull()], codes=[6])
    report, _ = db.tick(_settings(tmp_path), run, None)
    assert "owner decision needed" in report[0]


def test_moved_head_is_retried(tmp_path: Path) -> None:
    run = FakeRun([_pull()], codes=[0, 4])
    report, _ = db.tick(_settings(tmp_path), run, None)
    assert "will retry" in report[0]
    again = FakeRun([_pull()], codes=[0, 0])
    db.tick(_settings(tmp_path), again, None)
    assert len(again.scripts) == 2


def test_new_head_is_a_new_event(tmp_path: Path) -> None:
    db.tick(_settings(tmp_path), FakeRun([_pull()], codes=[1, 1]), None)
    moved = {**_pull(), "headRefOid": "b" * 40}
    run = FakeRun([moved], codes=[0, 0])
    db.tick(_settings(tmp_path), run, None)
    assert len(run.scripts) == 2


def test_dry_run_calls_no_script_and_keeps_no_state(tmp_path: Path) -> None:
    run = FakeRun([_pull()])
    cards = lambda: [_card("[todo://devtools/some-item] x")]  # noqa: E731
    report, _ = db.tick(_settings(tmp_path, dry_run=True), run, cards)
    assert run.scripts == []
    assert [line.split()[0] for line in report] == ["would", "would"]
    assert not (tmp_path / "state.json").exists()


def test_unreadable_forge_answer_fails_the_tick_but_not_the_cards(
    tmp_path: Path,
) -> None:
    run = FakeRun("not json", codes=[0])
    cards = lambda: [_card("[todo://devtools/some-item] x")]  # noqa: E731
    report, failed = db.tick(_settings(tmp_path), run, cards)
    assert failed and report[0].startswith("error:")
    assert len(run.scripts) == 1


def test_card_runs_the_worker_in_execute_mode_once(tmp_path: Path) -> None:
    run = FakeRun([], codes=[0])
    cards = lambda: [_card("[todo://devtools/some-item] title")]  # noqa: E731
    report, _ = db.tick(_settings(tmp_path), run, cards)
    (call,) = run.scripts
    assert str(db.HERE / "todo_worker.py") in call
    assert call[call.index("--uri") + 1] == "todo://devtools/some-item"
    assert call[call.index("--mode") + 1] == "execute"
    assert "wait for a person" in report[0]

    again = FakeRun([])
    db.tick(_settings(tmp_path), again, cards)
    assert again.scripts == []


def test_gate_refusal_is_reported_and_not_retried(tmp_path: Path) -> None:
    cards = lambda: [_card("[todo://devtools/some-item] title")]  # noqa: E731
    report, _ = db.tick(_settings(tmp_path), FakeRun([], codes=[4]), cards)
    assert "context gate refused" in report[0]
    again = FakeRun([])
    db.tick(_settings(tmp_path), again, cards)
    assert again.scripts == []


@pytest.mark.parametrize(
    "title",
    [
        "no uri here",
        "todo://devtools/some-item without brackets",
        "[todo://devtools/../etc] traversal",
        "[todo://devtools/some-item --mode plan] option",
        "[todo://DevTools/Item] upper case",
        "[todo://devtools/a/b] extra segment",
    ],
)
def test_title_outside_the_grammar_runs_nothing(tmp_path: Path, title: str) -> None:
    run = FakeRun([])
    db.tick(_settings(tmp_path), run, lambda: [_card(title)])
    assert run.scripts == []


def test_card_of_an_unknown_repository_is_skipped(tmp_path: Path) -> None:
    run = FakeRun([])
    cards = lambda: [_card("[todo://elsewhere/some-item] x")]  # noqa: E731
    report, _ = db.tick(_settings(tmp_path), run, cards)
    assert run.scripts == [] and "not a manifest repository" in report[0]


def test_tracker_error_fails_the_tick(tmp_path: Path) -> None:
    def cards() -> list[dict[str, Any]]:
        raise db.DoorbellError("tracker did not answer in time")

    report, failed = db.tick(_settings(tmp_path), FakeRun([]), cards)
    assert failed and "tracker did not answer" in report[0]


def test_manifest_repos_reads_github_entries_only(tmp_path: Path) -> None:
    manifest = tmp_path / "m.toml"
    manifest.write_text(
        '[cores.a]\nrepo_url = "git@github.com:org/a-repo.git"\ngit_dir = "a"\n'
        '[tools.b]\nrepo_url = "https://github.com/org/b"\ngit_dir = "b"\n'
        '[apps.c]\nrepo_url = "http://lan:6610/c"\ngit_dir = "c"\n',
        encoding="utf-8",
    )
    assert db.manifest_repos(manifest) == [
        db.Repo(git_dir="a", slug="org/a-repo"),
        db.Repo(git_dir="b", slug="org/b"),
    ]


def test_real_manifest_has_repositories() -> None:
    repos = db.manifest_repos(db.HERE / "release-manifest.toml")
    assert "devtools" in {repo.git_dir for repo in repos}


def test_mcp_call_returns_the_tool_result(tmp_path: Path) -> None:
    server = tmp_path / "server.py"
    server.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    m = json.loads(line)\n"
        "    if m.get('id') == 1:\n"
        "        print(json.dumps({'id': 1, 'result': {}}), flush=True)\n"
        "    if m.get('id') == 2:\n"
        "        print('noise')\n"
        "        r = {'structuredContent': {'result': [m['params']]}}\n"
        "        print(json.dumps({'id': 2, 'result': r}), flush=True)\n",
        encoding="utf-8",
    )
    result = db.mcp_call([sys.executable, str(server)], "list_issues", {"a": 1})
    assert result["structuredContent"]["result"] == [
        {"name": "list_issues", "arguments": {"a": 1}}
    ]


def test_mcp_call_without_an_answer_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(db.DoorbellError):
        db.mcp_call([sys.executable, "-c", "pass"], "list_issues", {})


def test_stop_file_stops_before_anything_is_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stop = tmp_path / "STOP"
    stop.touch()
    code = db.main(
        ["tick", "--root", str(tmp_path), "--reviewer", "bot", "--stop-file", str(stop),
         "--manifest", str(tmp_path / "absent.toml"), "--state", str(tmp_path / "s")]
    )  # fmt: skip
    assert code == 0 and "nothing done" in capsys.readouterr().out
    assert not (tmp_path / "s").exists()


def test_second_instance_does_not_get_the_lock(tmp_path: Path) -> None:
    with db.single_instance(tmp_path) as first:
        with db.single_instance(tmp_path) as second:
            assert first and not second


class OneDevRun(FakeRun):
    """Also answers `onedev-pending.sh` with the given lines."""

    def __init__(self, pending: str, codes: list[int] | None = None) -> None:
        super().__init__([], codes)
        self.pending = pending
        self.pending_code = 0

    def __call__(
        self, argv: list[str], timeout: int
    ) -> subprocess.CompletedProcess[str]:
        if argv[-2].endswith("onedev-pending.sh"):
            self.calls.append(argv)
            return subprocess.CompletedProcess(argv, self.pending_code, self.pending)
        return super().__call__(argv, timeout)

    @property
    def reviews(self) -> list[list[str]]:
        return [call for call in self.scripts if "review-pr.sh" in " ".join(call)]


def _onedev_settings(tmp_path: Path, dry_run: bool = False) -> Any:
    fleet = tmp_path / "onedev-fleet"
    (fleet / "devtools" / ".git").mkdir(parents=True, exist_ok=True)
    return db.Settings(
        root=tmp_path,
        repos=[
            db.Repo(git_dir="devtools", slug="org/dev-tools"),
            db.Repo(git_dir="absent", slug="org/absent"),
        ],
        reviewer="bot",
        state_file=tmp_path / "state.json",
        dry_run=dry_run,
        onedev_root=fleet,
        onedev_env=tmp_path / "agent-profile",
    )


def test_onedev_review_runs_against_the_onedev_clone(tmp_path: Path) -> None:
    run = OneDevRun(f"8 {HEAD}\n", codes=[0, 0])
    settings = _onedev_settings(tmp_path)
    report, failed = db.tick(settings, run, None)
    env = [
        "env",
        f"FLEET_ROOT={settings.onedev_root}",
        f"REVIEW_ONEDEV_ENV={settings.onedev_env}",
    ]
    listing = [c for c in run.calls if c[-2].endswith("onedev-pending.sh")]
    assert [c[-1] for c in listing] == ["devtools"]  # no clone, no question
    assert listing[0][:3] == env
    first, second = run.reviews
    assert first[:7] == [*env, "sh", str(db.HERE / "review-pr.sh"), "devtools", "8"]
    assert first[7:9] == ["--dry-run", "--write-verdict"]
    assert second[7] == "--use-verdict" and second[8] == first[9]
    assert not failed and "onedev devtools#8" in report[0]

    again = OneDevRun(f"8 {HEAD}\n")
    assert db.tick(settings, again, None) == ([], False)
    assert again.reviews == []


def test_onedev_head_is_part_of_the_key(tmp_path: Path) -> None:
    settings = _onedev_settings(tmp_path)
    db.tick(settings, OneDevRun(f"8 {HEAD}\n", codes=[0, 0]), None)
    moved = OneDevRun(f"8 {'b' * 40}\n", codes=[1, 1])
    report, _ = db.tick(settings, moved, None)
    assert len(moved.reviews) == 2 and "request-changes published" in report[0]


def test_onedev_dry_run_reviews_nothing(tmp_path: Path) -> None:
    run = OneDevRun(f"8 {HEAD}\n")
    report, failed = db.tick(_onedev_settings(tmp_path, dry_run=True), run, None)
    assert run.reviews == [] and not failed
    assert report == [f"would review onedev devtools#8 at {HEAD[:12]}"]
    assert not (tmp_path / "state.json").exists()


@pytest.mark.parametrize(
    "answer", ["8\n", f"x {HEAD}\n", f"8 {HEAD} extra\n", f"8 {HEAD[:-1]}\n"]
)
def test_unreadable_onedev_answer_reviews_nothing(tmp_path: Path, answer: str) -> None:
    """A line of the forge never reaches a command line unparsed."""
    run = OneDevRun(answer)
    report, failed = db.tick(_onedev_settings(tmp_path), run, None)
    assert failed and "unreadable" in report[0]
    assert run.reviews == []


def test_failed_onedev_listing_is_an_error_not_silence(tmp_path: Path) -> None:
    run = OneDevRun("")
    run.pending_code = 4
    report, failed = db.tick(_onedev_settings(tmp_path), run, None)
    assert failed and "onedev-pending.sh failed for devtools" in report[0]


def test_without_onedev_flags_the_forge_is_not_asked(tmp_path: Path) -> None:
    run = OneDevRun(f"8 {HEAD}\n")
    db.tick(_settings(tmp_path), run, None)
    assert all("onedev-pending.sh" not in " ".join(c) for c in run.calls)


def test_onedev_flags_go_together(tmp_path: Path) -> None:
    code = db.main(
        [
            "tick", "--root", str(tmp_path), "--reviewer", "bot",
            "--onedev-root", str(tmp_path), "--stop-file", str(tmp_path / "none"),
        ]
    )  # fmt: skip
    assert code == 2
