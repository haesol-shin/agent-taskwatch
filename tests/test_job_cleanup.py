"""Rebuildable files of a finished job: review tool caches go, the review text stays."""

from dataclasses import replace
from pathlib import Path

import pytest

from taskwatch.job_cleanup import REVIEW_TOOL_CACHES
from tests.test_job_scan import Board


@pytest.fixture
def board(tmp_path: Path) -> Board:
    return Board(tmp_path)


def make_review(folder: Path) -> Path:
    root = folder / "reviews" / "review-0-1"
    for cache in REVIEW_TOOL_CACHES:
        (root / cache).mkdir(parents=True)
        (root / cache / "file").write_text("cache\n", encoding="utf-8")
    (root / "review.md").write_text("verdict\n", encoding="utf-8")
    (root / "snapshot").mkdir()
    (root / "snapshot" / "result.txt").write_text("text\n", encoding="utf-8")
    return root


def test_review_tool_caches_are_removed_for_a_finished_job(board: Board) -> None:
    job_id = board.add()
    root = make_review(board.jobs.folder(board.get(job_id)))
    board.finish_step(job_id, "done")
    board.scan()
    assert not any((root / cache).exists() for cache in REVIEW_TOOL_CACHES)
    assert (root / "review.md").is_file()
    assert (root / "snapshot" / "result.txt").is_file()


def test_a_running_job_keeps_its_review_tool_caches(board: Board) -> None:
    job_id = board.add()
    board.scan()
    root = make_review(board.jobs.folder(board.get(job_id)))
    board.scan()
    assert (root / "uv-cache" / "file").is_file()


DAY = 86400.0


def make_job_tree(folder: Path, outside: Path) -> dict[str, Path]:
    """Build folders at several depths, a linked one, and files that must always stay."""
    build = {
        "top": folder / "work" / "app" / "node_modules" / "pkg" / "index.js",
        "nested": folder / "work" / "app" / "sub" / "deep" / "__pycache__" / "a.pyc",
        "venv": folder / "work" / "tool" / ".venv" / "bin" / "python",
        "cache": folder / "reviews" / "review-0-1" / "sub" / ".pytest_cache" / "v",
        "copy": folder / "reviews" / "review-0-1" / "worktree" / "src.py",
    }
    keep = {
        "source": folder / "work" / "app" / "src.py",
        "review": folder / "reviews" / "review-0-1" / "review.md",
        "snapshot": folder / "reviews" / "review-0-1" / "snapshot" / "result.txt",
        "output": folder / "outputs" / "result.txt",
        "log": folder / "logs" / "step.log",
        "worktree-named": folder / "work" / "worktree" / "kept.txt",
    }
    for path in (*build.values(), *keep.values()):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("data\n", encoding="utf-8")
    (outside / "node_modules").mkdir()
    (outside / "node_modules" / "file").write_text("outside\n", encoding="utf-8")
    link = folder / "work" / "app-now" / "frontend" / "node_modules"
    link.parent.mkdir(parents=True)
    link.symlink_to(outside / "node_modules", target_is_directory=True)
    keep["link"] = link
    keep["linked file"] = outside / "node_modules" / "file"
    return {**{f"build {k}": v for k, v in build.items()}, **keep}


def test_build_folders_stay_until_the_job_is_older_than_the_retention_age(
    board: Board, tmp_path: Path
) -> None:
    job_id = board.add()
    paths = make_job_tree(board.jobs.folder(board.get(job_id)), tmp_path)
    board.finish_step(job_id, "done")
    board.scan(13 * DAY)
    assert all(path.exists() for path in paths.values())
    assert board.get(job_id).deep_cleanup == ""


def test_an_old_job_loses_build_folders_at_any_depth_and_keeps_everything_else(
    board: Board, tmp_path: Path
) -> None:
    job_id = board.add()
    paths = make_job_tree(board.jobs.folder(board.get(job_id)), tmp_path)
    board.finish_step(job_id, "done")
    board.scan(15 * DAY)
    for name, path in paths.items():
        assert path.exists() != name.startswith("build "), name
    assert paths["link"].is_symlink()  # a link of such a name is left alone, with its target
    assert board.get(job_id).deep_cleanup.endswith(" bytes")
    assert "freed" in board.get(job_id).deep_cleanup
    assert board.get(job_id).stage == "done"


def test_deep_cleanup_runs_once(board: Board, tmp_path: Path) -> None:
    job_id = board.add()
    folder = board.jobs.folder(board.get(job_id))
    board.finish_step(job_id, "done")
    board.scan(15 * DAY)
    marker = board.get(job_id).deep_cleanup
    assert marker
    rebuilt = folder / "work" / "node_modules" / "file"
    rebuilt.parent.mkdir(parents=True)
    rebuilt.write_text("again\n", encoding="utf-8")
    board.scan(DAY)
    assert rebuilt.exists() and board.get(job_id).deep_cleanup == marker


def test_a_running_job_keeps_its_build_folders_whatever_its_age(
    board: Board, tmp_path: Path
) -> None:
    job_id = board.add()
    board.scan()
    paths = make_job_tree(board.jobs.folder(board.get(job_id)), tmp_path)
    board.scan(30 * DAY)
    assert all(path.exists() for path in paths.values())


def test_the_retention_age_is_the_host_setting(board: Board, tmp_path: Path) -> None:
    board.config = replace(board.config, cleanup_days=2)
    job_id = board.add()
    paths = make_job_tree(board.jobs.folder(board.get(job_id)), tmp_path)
    board.finish_step(job_id, "done")
    board.scan(3 * DAY)
    assert not paths["build top"].exists() and paths["source"].exists()


def test_a_job_without_an_end_time_is_never_old(board: Board, tmp_path: Path) -> None:
    job_id = board.add()
    paths = make_job_tree(board.jobs.folder(board.get(job_id)), tmp_path)
    board.finish_step(job_id, "done")
    board.set(job_id, ended_at=0.0, events=())
    board.scan(30 * DAY)
    assert paths["build top"].exists()
