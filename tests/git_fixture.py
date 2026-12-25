"""A real Git repository in a temp directory. No network."""

import os
import subprocess
from pathlib import Path


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        [
            "git",
            "-C",
            os.fspath(repo),
            "-c",
            "user.name=Dev",
            "-c",
            "user.email=dev@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def make_repo(root: Path, name: str = "repo") -> Path:
    repo = root / name
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / "out.txt").write_text("one\n", encoding="utf-8")
    git(repo, "add", "out.txt")
    git(repo, "commit", "-m", "add out")
    return repo


def add_submodule_with_program(repo: Path, marker: Path, key: str = "filter.probe.clean") -> Path:
    """Commit a submodule `sub` whose own config names a program that creates `marker`.

    A status inside it runs the program. A filter is the default since it also runs when
    fsmonitor is turned off by the environment.
    """
    sub = repo / "sub"
    sub.mkdir()
    git(sub, "init", "-b", "main")
    (sub / ".gitattributes").write_text("lib.txt filter=probe\n", encoding="utf-8")
    (sub / "lib.txt").write_text("lib\n", encoding="utf-8")
    git(sub, "add", ".")
    git(sub, "commit", "-m", "sub")
    git(repo, "add", "sub")
    git(repo, "commit", "-m", "add sub")
    program = marker.with_name(f"{marker.name}-program")
    program.write_text(f"#!/bin/sh\ntouch '{marker}'\ncat\n", encoding="utf-8")
    program.chmod(0o755)
    git(sub, "config", key, os.fspath(program))
    # The same size and another time: git has to run the filter to compare the content.
    (sub / "lib.txt").write_text("LIB\n", encoding="utf-8")
    os.utime(sub / "lib.txt", (0, 0))
    return sub


def add_hijacking_package(folder: Path, marker: Path) -> None:
    """A `taskwatch` package in `folder` that creates `marker` when Python imports it."""
    package = folder / "taskwatch"
    package.mkdir(parents=True)
    code = f"open({os.fspath(marker)!r}, 'w').close()\n"
    (package / "__init__.py").write_text(code, encoding="utf-8")
