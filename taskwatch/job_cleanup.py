"""Remove rebuildable files of a finished job: a step's private /tmp and tool folders.

The review text, snapshots, `review.md`, outputs and the job records stay. Right at the end of
a job only the named tool folders directly under `reviews/*/` go; after the retention age
`remove_build_folders` also takes the build folders at any depth. Worktree cleanup stays in
`job_workspace`.
"""

import os
import shutil
from pathlib import Path

# The folder a step sees as /tmp (see `job_scan.Systemd.start`).
PRIVATE_TMP = "private-tmp"
# Tool folders a reviewer may create in its review root. Everything else there is kept.
REVIEW_TOOL_CACHES = frozenset(
    {"uv-cache", "ruff-cache", "venv", ".venv", "pytest-tmp", "node_modules"}
)
# Build and cache folders removed at any depth once a job is old enough. A symbolic link of
# such a name is left alone.
BUILD_FOLDERS = frozenset(
    {
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "uv-cache",
        "pytest-tmp",
    }
)


def remove_private_tmp(folder: Path) -> None:
    """Delete the step's private /tmp, read-only tool folders included."""
    remove_tree(folder / PRIVATE_TMP)


def remove_review_tool_caches(folder: Path) -> None:
    """Delete tool caches of every review round; a failure is retried by the next scan."""
    try:
        roots = list((folder / "reviews").iterdir())
    except OSError:
        return
    for root in roots:
        if root.is_symlink() or not root.is_dir():
            continue
        for name in REVIEW_TOOL_CACHES:
            remove_tree(root / name)


def remove_build_folders(folder: Path) -> int:
    """Delete the build folders and `reviews/*/worktree` copies of a job; return the bytes freed.

    Symbolic links are never followed and never removed. A failure leaves the folder for the
    next scan.
    """
    freed = 0
    for base, dirs, _ in os.walk(folder):
        for name in list(dirs):
            path = Path(base) / name
            if name in BUILD_FOLDERS or _is_review_worktree(folder, path):
                dirs.remove(name)
                freed += remove_tree(path)
    return freed


def _is_review_worktree(folder: Path, path: Path) -> bool:
    return path.name == "worktree" and path.parent.parent == folder / "reviews"


def tree_size(path: Path) -> int:
    """The bytes of the files under path, links not followed."""
    total = 0
    for base, _, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(Path(base) / name).st_size
            except OSError:
                continue
    return total


def remove_tree(path: Path) -> int:
    """Delete a folder and return the bytes freed. A tool can leave read-only folders, so each
    is made writable first. What cannot be deleted stays and is retried at the next scan.
    Symbolic links are never followed."""
    if path.is_symlink() or not path.is_dir():
        return 0
    size = tree_size(path)
    try:
        os.chmod(path, 0o700)
        for base, dirs, _ in os.walk(path):
            for name in dirs:
                child = Path(base) / name
                if not child.is_symlink():
                    os.chmod(child, 0o700)
    except OSError:
        pass
    shutil.rmtree(path, ignore_errors=True)
    return 0 if path.exists() else size
