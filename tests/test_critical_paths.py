"""critical_paths.py: the list, the matcher, the comparison with the forge."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from governance import authority_root
from scripts.forge import critical_paths as cp

TOKEN = "stub-token-not-a-secret"


def run(capsys: pytest.CaptureFixture[str], *argv: str, fetch: cp.Fetch | None = None):
    code = cp.main(list(argv), fetch=fetch)
    out = capsys.readouterr()
    return code, out.out, out.err


def contract(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "paths.toml"
    path.write_text(body)
    return path


def env_file(tmp_path: Path, body: str | None = None) -> Path:
    path = tmp_path / "owner.env"
    path.write_text(
        body
        if body is not None
        else f"ONEDEV_SERVER_URL=http://onedev.test:6610/\nONEDEV_ACCESS_TOKEN={TOKEN}\n"
    )
    return path


def setting(*rules: dict, branches: str = "master", enabled: bool = True) -> dict:
    return {
        "branchProtections": [
            {"enabled": enabled, "branches": branches, "fileProtections": list(rules)}
        ]
    }


def rule(paths: str, reviewers: str = "user(owner)") -> dict:
    return {"paths": paths, "reviewRequirement": reviewers, "jobNames": []}


# --- the shipped list ------------------------------------------------------


def test_shipped_list_names_every_repository_of_the_bell() -> None:
    assert "src/discovery/contract/**" in cp.load_patterns("discovery")
    assert "gate_check.py" in cp.load_patterns("discovery-toolkit")
    assert "profiles/**" in cp.load_patterns("steward")
    assert "prograph/conformance/**" in cp.load_patterns("prograph")
    assert "src/spec_runner/gates.py" in cp.load_patterns("spec-runner")
    assert "bell.py" in cp.load_patterns("devtools")


def test_shipped_list_protects_the_gates_in_every_repository() -> None:
    for repo in (
        "discovery",
        "discovery-toolkit",
        "steward",
        "prograph",
        "spec-runner",
        "devtools",
    ):
        hits = cp.matching(
            [".onedev-buildspec.yml", ".github/workflows/python.yml", "README.md"],
            cp.load_patterns(repo),
        )
        assert hits == [".onedev-buildspec.yml", ".github/workflows/python.yml"]


def test_shipped_list_protects_the_code_that_decides_a_gate_of_steward() -> None:
    gates = [
        "src/steward/gatecheck/checks.py",
        "src/steward/gatecheck/approval.py",
        "src/steward/riskclassify/classify.py",
        "src/steward/verdicts/emitter.py",
        "src/steward/charter.py",
        "src/steward/gatecatalog.py",
        "src/steward/graph.py",
        "src/steward/meta.py",
        "src/steward/compile/decomposition.py",
    ]
    ordinary = ["src/steward/compile/cli.py", "tests/gatecheck/test_cli.py"]
    assert cp.matching([*gates, *ordinary], cp.load_patterns("steward")) == gates


def test_shipped_list_of_prograph_leaves_the_indexer_ordinary() -> None:
    critical = [
        "contracts/intended-graph/v1/schema.json",
        "prograph/conformance/engine.py",
        "prograph-core/src/migrations/v11.sql",
    ]
    ordinary = [
        "prograph/cli.py",
        "prograph-core/src/indexer.rs",
        "tests/test_conformance_engine.py",
    ]
    assert cp.matching([*critical, *ordinary], cp.load_patterns("prograph")) == critical


def test_shipped_list_of_spec_runner_leaves_the_cli_ordinary() -> None:
    critical = [
        "schemas/criteria-closure/v1/request.schema.json",
        "src/spec_runner/state.py",
        "src/spec_runner/sandbox.py",
        "src/spec_runner/gates.py",
    ]
    ordinary = [
        "src/spec_runner/cli.py",
        "src/spec_runner/tdd_status.py",
        "tests/test_gates.py",
    ]
    patterns = cp.load_patterns("spec-runner")
    assert cp.matching([*critical, *ordinary], patterns) == critical


def _tracked() -> list[str]:
    done = subprocess.run(
        [
            "git",
            "-C",
            str(Path(__file__).parent),
            "ls-files",
            "-z",
            "--full-name",
            "..",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.split("\0")[:-1]


def test_shipped_list_of_devtools_covers_the_authority_root() -> None:
    """What the agent merge refuses on GitHub needs the human on OneDev too."""
    protected = authority_root.touched(_tracked())
    critical = set(cp.matching(protected, cp.load_patterns("devtools")))
    assert protected
    assert [path for path in protected if path not in critical] == []


def test_shipped_list_of_devtools_leaves_the_reports_ordinary() -> None:
    critical = [
        "bell.py",
        "scripts/forge/onedev-merge.sh",
        "governance/edge_check/rules.py",
        "packages/plan-fields/src/plan_fields/contract/schema.json",
        "tests/df/test_doctor.py",
        "tests/test_bell_metrics.py",
    ]
    ordinary = [
        "fleet_report.py",
        "lite/dfl.py",
        "selfcheck/run.py",
        "packages/plan-fields/src/plan_fields/parser.py",
        "tests/test_lite_init_repo.py",
        "docs/runbooks/onedev-project-setup.md",
    ]
    patterns = cp.load_patterns("devtools")
    assert cp.matching([*critical, *ordinary], patterns) == critical


# --- matcher ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("a/**", "a/b/c.py", True),
        ("a/**", "a", False),
        ("a/**", "ab/c.py", False),
        ("a/*.py", "a/b.py", True),
        ("a/*.py", "a/b/c.py", False),
        ("a/?.py", "a/b.py", True),
        ("a/?.py", "a/bb.py", False),
        ("tools/check.py", "tools/check.py", True),
        ("tools/check.py", "tools/checkXpy", False),
        ("tools/check.py", "x/tools/check.py", False),
        ("tools/check.py", "tools/check.py.bak", False),
    ],
)
def test_pattern(pattern: str, path: str, expected: bool) -> None:
    assert bool(cp.pattern_regex(pattern).fullmatch(path)) is expected


def test_match_prints_hits_and_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(
        capsys, "match", "discovery", "tests/test_x.py", "src/discovery/approval.py"
    )
    assert (code, out) == (1, "src/discovery/approval.py\n")


def test_match_without_hits_is_silent_and_exits_0(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run(capsys, "match", "discovery", "tests/test_x.py", "uv.lock")[:2] == (
        0,
        "",
    )


def test_match_reads_stdin(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO("README.md\nprofiles/a.toml\n\n"))
    assert run(capsys, "match", "discovery")[:2] == (1, "profiles/a.toml\n")


def test_match_null_reads_raw_names(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`git diff -z` names: not quoted, may hold a newline or bad bytes."""
    import io

    raw = "README.md\0profiles/ф.toml\0profiles/a\nb\0".encode() + b"profiles/\xff\0"
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(raw)))
    code, out, _ = run(capsys, "match", "--null", "discovery")
    assert code == 1
    assert out == "profiles/ф.toml\nprofiles/a\nb\nprofiles/\\xff\n"


def test_git_quoted_name_does_not_match_by_line(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Why the merge script must pass `-z` and `--null`: this is the miss."""
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO('"profiles/\\321\\204.toml"\n'))
    assert run(capsys, "match", "discovery")[0] == 0


def test_unlisted_repository_is_an_error_not_a_clean_answer(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, err = run(capsys, "match", "no-such-repo", "anything.py")
    assert (code, out) == (2, "")
    assert "unknown" in err


def test_broken_contract_is_an_error(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    for body in ("not toml [", '[repo.x]\npaths = ["a b"]\n', "[repo.x]\n"):
        path = contract(tmp_path, body)
        assert run(capsys, "--contract", str(path), "match", "x", "f")[0] == 2


def test_render_is_one_space_separated_line(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "render", "discovery-toolkit")
    assert code == 0
    assert out.strip().split(" ") == cp.load_patterns("discovery-toolkit")
    assert out.count("\n") == 1


# --- comparison with the forge ---------------------------------------------


def check(capsys, tmp_path: Path, answer: object, *extra: str):
    path = contract(tmp_path, '[repo.demo]\npaths = ["a/**", "b.py"]\n')
    seen: list[tuple[str, str]] = []

    def fetch(url: str, token: str) -> object:
        seen.append((url, token))
        return answer

    code, out, err = run(
        capsys,
        "--contract",
        str(path),
        "check",
        "demo",
        "--project-id",
        "7",
        "--env-file",
        str(env_file(tmp_path)),
        *extra,
        fetch=fetch,
    )
    return code, out, err, seen


def test_check_clean(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, out, err, seen = check(capsys, tmp_path, setting(rule("a/** b.py")))
    assert (code, out) == (0, "")
    assert seen == [("http://onedev.test:6610/~api/projects/7/setting", TOKEN)]
    assert TOKEN not in out + err


def test_check_paths_may_be_split_over_rules(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert check(capsys, tmp_path, setting(rule("a/**"), rule("b.py")))[0] == 0


def test_check_reports_a_path_the_forge_does_not_protect(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, out, _, _ = check(capsys, tmp_path, setting(rule("a/**")))
    assert (code, out) == (1, "not protected on the forge: b.py\n")


def test_check_reports_a_path_only_the_forge_has(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, out, _, _ = check(capsys, tmp_path, setting(rule("a/** b.py c/**")))
    assert (code, out) == (1, "protected on the forge, not in the list: c/**\n")


def test_check_reports_a_rule_without_a_named_reviewer(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, out, _, _ = check(
        capsys, tmp_path, setting(rule("a/** b.py", reviewers="group(agents):1"))
    )
    assert (code, out) == (1, "no named reviewer on: a/** b.py\n")


@pytest.mark.parametrize(
    "answer",
    [
        setting(rule("a/** b.py"), branches="main"),
        setting(rule("a/** b.py"), enabled=False),
    ],
)
def test_check_needs_an_enabled_protection_of_the_branch(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, answer: dict
) -> None:
    code, out, _, _ = check(capsys, tmp_path, answer)
    assert (code, out) == (1, "no enabled branch protection names 'master'\n")


def test_check_other_branch(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    answer = setting(rule("a/** b.py"), branches="main release")
    assert check(capsys, tmp_path, answer, "--branch", "main")[0] == 0


def test_check_unexpected_answer_is_an_error(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    for answer in ("Not authorized", {}, {"branchProtections": None}):
        assert check(capsys, tmp_path, answer)[0] == 2


def test_env_file_is_parsed_not_executed(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    path = env_file(
        tmp_path,
        f"touch {marker}\n# note\nONEDEV_SERVER_URL='http://h:1'\n"
        f'ONEDEV_ACCESS_TOKEN="{TOKEN}"\n',
    )
    assert cp.read_env_file(path) == ("http://h:1", TOKEN)
    assert not marker.exists()


@pytest.mark.parametrize(
    "body",
    [
        "ONEDEV_SERVER_URL=http://h\n",
        "ONEDEV_ACCESS_TOKEN=t\n",
        "ONEDEV_SERVER_URL=h\nONEDEV_ACCESS_TOKEN=t\n",
    ],
)
def test_incomplete_env_file_is_an_error(tmp_path: Path, body: str) -> None:
    with pytest.raises(cp.CriticalPathsError):
        cp.read_env_file(env_file(tmp_path, body))
