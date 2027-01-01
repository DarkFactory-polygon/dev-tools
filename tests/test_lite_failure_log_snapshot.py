"""Снимок прогонов `lite.failure_log`: mtime и содержимое `run.json` (DFY-84)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from governance import run_state as rs
from lite import failure_log as fl


@pytest.fixture()
def runs_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "runs"
    root.mkdir()
    monkeypatch.setattr(rs, "RUNS_ROOT", root)
    return root


def _write(path: Path, data: dict[str, object], mtime: float) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")
    os.utime(path, (mtime, mtime))


def _run(root: Path, run_id: str, target: Path, mtime: float) -> Path:
    d = root / run_id
    d.mkdir()
    f = d / "run.json"
    _write(f, {"target_dir": str(target), "state": "queued"}, mtime)
    return f


def test_changed_content_same_mtime_is_changed(runs_root: Path, tmp_path) -> None:
    f = _run(runs_root, "WS-1-a", tmp_path, 100)
    before = fl.snapshot_runs()
    _write(f, {"target_dir": str(tmp_path), "state": "running"}, 100)
    assert f.stat().st_mtime == 100
    ids, note = fl.changed_runs(before, fl.snapshot_runs(), tmp_path)
    assert (ids, note) == (["WS-1-a"], "")


def test_same_content_new_mtime_is_changed(runs_root: Path, tmp_path) -> None:
    f = _run(runs_root, "WS-1-a", tmp_path, 100)
    content = f.read_bytes()
    before = fl.snapshot_runs()
    os.utime(f, (200, 200))
    assert f.read_bytes() == content
    ids, note = fl.changed_runs(before, fl.snapshot_runs(), tmp_path)
    assert (ids, note) == (["WS-1-a"], "")


def test_unchanged_gives_newest_run_of_repo_with_note(
    runs_root: Path, tmp_path
) -> None:
    mine = tmp_path / "mine"
    mine.mkdir()
    _run(runs_root, "r-old", mine, 100)
    _run(runs_root, "r-new", mine, 200)
    before = fl.snapshot_runs()
    after = fl.snapshot_runs()
    assert fl.changed_runs(before, after, mine) == (["r-new"], "вызов его не менял")


def test_unreadable_run_json_is_skipped(runs_root: Path, tmp_path) -> None:
    _run(runs_root, "r-ok", tmp_path, 100)
    (runs_root / "r-dir").mkdir()
    (runs_root / "r-dir" / "run.json").mkdir()  # не читается как файл
    (runs_root / "r-missing").mkdir()
    snap = fl.snapshot_runs()
    assert "r-ok" in snap
    assert "r-dir" not in snap
    assert "r-missing" not in snap
