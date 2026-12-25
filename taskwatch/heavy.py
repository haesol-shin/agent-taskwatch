"""PATH shims for worker commands; only the heavy path loads the job runner."""

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from tempfile import NamedTemporaryFile

AGENT_STAGES = frozenset({"work", "fix", "review"})
SLOT_HELD = "TASKWATCH_SLOT_HELD"
_LAUNCHERS = ("npx", "npm", "poetry")
_VALUE_OPTIONS = {"--prefix", "-p", "--package", "-w", "-C"}
_INFORMATION = {"--help", "-h", "--version", "-V"}
_LOADAVG = Path("/proc/loadavg")
# See docs/configuration.md#heavy-commands.
_WORKERS = 2
_ADMISSION_SECONDS = 1800
_TEMPFAIL = 75


def set_path(env: dict, directory: Path, *, enabled: bool) -> None:
    entry = str(directory)
    if not enabled and "PATH" not in env:
        return
    if enabled and os.pathsep in entry:
        raise ValueError("the heavy command shim directory cannot contain ':'")
    path = os.get_exec_path(env)
    if enabled and path[0] == entry:
        return
    rest = [part for part in path if part != entry]
    env["PATH"] = os.pathsep.join([entry, *rest] if enabled else rest)


def _lookup(name: str, directory: Path, env: dict, cwd: Path) -> str | None:
    path = os.pathsep.join(
        str(cwd / part) for part in os.get_exec_path(env) if part != str(directory)
    )
    return shutil.which(name, path=path)


def write_shims(
    directory: Path,
    cwd: Path,
    env: dict,
    root: Path,
    job: str,
    attempt: int,
    names: tuple[str, ...],
) -> None:
    if os.pathsep in str(directory):
        raise ValueError("the heavy command shim directory cannot contain ':'")
    directory.mkdir(exist_ok=True)
    prefix = [
        sys.executable,
        "-P",  # the shim runs in the worktree, whose own `taskwatch` folder must not load
        "-m",
        "taskwatch.heavy",
        str(root),
        str(directory),
        job,
        str(attempt),
        ",".join(names),
    ]
    wanted = set()
    for name in dict.fromkeys((*names, *_LAUNCHERS)):
        if _lookup(name, directory, env, cwd) is None:
            continue
        wanted.add(name)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as out:
            path = Path(out.name)
            try:
                out.write(f'#!/bin/sh\nexec {shlex.join([*prefix, name, "--"])} "$@"\n')
                out.close()
                path.chmod(0o700)
                os.replace(path, directory / name)
            finally:
                path.unlink(missing_ok=True)
    for path in directory.iterdir():
        if path.name not in wanted:
            path.unlink()


def _positionals(args: list[str]) -> Iterator[int]:
    options = True
    index = 0
    while index < len(args):
        arg = args[index]
        if options and arg == "--":
            options = False
        elif options and arg.startswith("-"):
            index += arg in _VALUE_OPTIONS
        else:
            yield index
        index += 1


def _npm_folder(args: list[str], cwd: Path) -> Path:
    prefix = None
    for index, arg in enumerate(args):
        if arg in ("--prefix", "-C") and index + 1 < len(args):
            prefix = args[index + 1]
        elif arg.startswith("--prefix="):
            prefix = arg.split("=", 1)[1]
    return cwd if prefix is None else cwd / prefix


def _npm_script(folder: Path, script: str) -> str:
    for parent in (folder, *folder.parents):
        try:
            package = json.loads((parent / "package.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            break
        scripts = package.get("scripts") if isinstance(package, dict) else None
        command = scripts.get(script) if isinstance(scripts, dict) else None
        return command if isinstance(command, str) else ""
    return ""


def _npm_target(args: list[str], names: tuple[str, ...], cwd: Path) -> tuple[str, int]:
    positions = _positionals(args)
    sub = next(positions, len(args))
    arg = next(positions, len(args))
    if sub == len(args):
        return "", 0
    if args[sub] == "exec" and arg < len(args):
        return args[arg].split("@", 1)[0], arg + 1
    if args[sub] in {"test", "t"}:
        script, end = "test", sub + 1
    elif args[sub] == "run" and arg < len(args):
        script, end = args[arg], arg + 1
    else:
        return "", 0
    command = _npm_script(_npm_folder(args[:sub], cwd), script)
    priority = ("playwright", *names) if "playwright" in names else names
    for name in priority:
        if re.search(rf"(?<![\w.+-]){re.escape(name)}(?![\w.+-])", command):
            return name, end + (args[end : end + 1] == ["--"])
    return "", 0


def classify(name: str, args: list[str], names: tuple[str, ...], cwd: Path) -> tuple[str, int]:
    """Return the heavy name and where its arguments start, or an empty name."""
    if not _INFORMATION.isdisjoint(args):
        return "", 0
    target, start = name, 0
    if name == "npm":
        target, start = _npm_target(args, names, cwd)
    elif name == "npx":
        index = next(_positionals(args), len(args))
        if index < len(args):
            target, start = args[index].split("@", 1)[0], index + 1
    elif name == "poetry":
        positions = _positionals(args)
        sub = next(positions, len(args))
        index = next(positions, len(args))
        if index < len(args) and args[sub] == "run":
            if args[index] in {"python", "python3"} and args[index + 1 : index + 2] == ["-m"]:
                index += 2
            if index < len(args):
                target, start = args[index], index + 1
    return (target, start) if target in names else (name, 0) if name in names else ("", 0)


def mark_slot(env: dict) -> None:
    env[SLOT_HELD] = "1"
    value = env.get("VITEST_MAX_WORKERS", "")
    if not re.fullmatch(r"0*1", value):
        env["VITEST_MAX_WORKERS"] = str(_WORKERS)


def _cap_playwright(args: list[str], start: int) -> None:
    changed = False
    for index in range(start, len(args)):
        arg = args[index]
        if arg == "--":
            break
        if arg in {"--workers", "-j"} and index + 1 < len(args):
            value_index, prefix = index + 1, ""
        elif arg.startswith("--workers="):
            value_index, prefix = index, "--workers="
        elif arg.startswith("-j"):
            value_index, prefix = index, "-j=" if arg.startswith("-j=") else "-j"
        else:
            continue
        value = args[value_index][len(prefix) :]
        if re.fullmatch(r"[0-9]+", value) and int(value) > _WORKERS:
            args[value_index] = f"{prefix}{_WORKERS}"
            changed = True
    if changed:
        print(f"taskwatch: capped Playwright workers at {_WORKERS}", file=sys.stderr)


def _load1() -> float | None:
    try:
        return float(_LOADAVG.read_text(encoding="ascii").split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _admit(deadline: float, cores: int) -> bool:
    if time.monotonic() >= deadline:
        return True
    load = _load1()
    return load is None or load < cores


def _ancestors() -> Iterator[int]:
    pid = os.getppid()
    while pid > 1:
        yield pid
        try:
            stat = Path(f"/proc/{pid}/stat").read_bytes()
            # The command name can contain spaces and parentheses.
            pid = int(stat.rpartition(b")")[2].split()[1])
        except (OSError, ValueError, IndexError):
            return


def _ancestor_holds_slot(paths: list[Path]) -> bool:
    # Check live kernel ownership, not a PID left behind in a slot file after a crash.
    try:
        files = [path.stat() for path in paths]
        slots = {f"{os.major(s.st_dev):02x}:{os.minor(s.st_dev):02x}:{s.st_ino}" for s in files}
        ancestors = {str(pid) for pid in _ancestors()}
        with Path("/proc/locks").open(encoding="ascii") as locks:
            for line in locks:
                fields = line.split()
                if (
                    len(fields) >= 6
                    and fields[1] == "FLOCK"
                    and fields[4] in ancestors
                    and fields[5] in slots
                ):
                    return True
    except OSError:
        return False
    return False


def _wait_child(
    proc: subprocess.Popen,
    beat: Callable[[], None],
    stale: Callable[[], None],
    every: float,
    poll: float,
) -> int:
    beat_at = time.monotonic() + every
    while True:
        try:
            code = proc.wait(timeout=min(poll, max(0.0, beat_at - time.monotonic())))
            return 128 - code if code < 0 else code
        except subprocess.TimeoutExpired:
            now = time.monotonic()
            if now >= beat_at:
                beat()
                beat_at = now + every
            else:
                stale()


def _child(
    argv: list[str],
    env: dict,
    beat: Callable[[], None],
    stale: Callable[[], None],
    every: float,
    poll: float,
) -> int:
    proc = None
    pending = []

    def forward(sig, _frame):
        if proc is None:
            pending.append(sig)
        else:
            proc.send_signal(sig)

    handlers = {
        sig: signal.signal(sig, forward) for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    }
    try:
        beat()
        proc = subprocess.Popen(argv, env=env)
        for sig in pending:
            proc.send_signal(sig)
        return _wait_child(proc, beat, stale, every, poll)
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


def _record(
    folder: Path, name: str, wait: float, load: float | None, code: int, run: float, borrowed: bool
) -> None:
    entry = {
        "at": time.time(),
        "name": name,
        "wait": round(wait, 3),
        "load1": load,
        "exit_code": code,
        "borrowed_slot": borrowed,
        "run": round(run, 3),
    }
    with (folder / "logs" / "heavy.log").open("a", encoding="utf-8") as log:
        log.write(json.dumps(entry) + "\n")


def _run(ctx, argv: list[str], env: dict, name: str, start: int) -> int:
    from . import job_runner as runner

    def stale() -> None:
        if runner._stale(ctx):
            raise runner.StaleAttempt

    queued_at = time.monotonic()
    deadline = queued_at + _ADMISSION_SECONDS
    cores = os.cpu_count() or 1
    borrowed = False

    def borrow(paths: list[Path]) -> bool:
        return time.monotonic() >= deadline and _ancestor_holds_slot(paths)

    slot = None
    try:
        if env.get(SLOT_HELD) != "1":
            slot = runner._acquire_slot(ctx, lambda: _admit(deadline, cores), borrow=borrow)
            borrowed = slot is None
        started = time.monotonic()
        wait = started - queued_at
        load = _load1()
        if borrowed:
            print("taskwatch: nested command using an ancestor's host slot", file=sys.stderr)
        elif wait >= runner.CHECK_SLOT_POLL:
            gate = "; load gate expired" if started >= deadline else ""
            print(
                f"taskwatch: waited {wait:.1f} s for a slot (load1 {load}, limit {cores}{gate})",
                file=sys.stderr,
            )
        mark_slot(env)
        if name == "playwright":
            _cap_playwright(argv, start + 1)
        beat = runner._setup_beat(ctx.jobs, ctx.job)
        try:
            code = _child(argv, env, beat, stale, ctx.config.stall_seconds / 3, runner.WATCH_EVERY)
        except runner.StaleAttempt:
            _record(ctx.folder, name, wait, load, _TEMPFAIL, time.monotonic() - started, borrowed)
            raise
        except OSError:
            _record(ctx.folder, name, wait, load, 126, time.monotonic() - started, borrowed)
            raise
    finally:
        runner._release_slot(slot)
    _record(ctx.folder, name, wait, load, code, time.monotonic() - started, borrowed)
    return code


def _heavy(
    root: Path, job_id: str, attempt: int, argv: list[str], env: dict, name: str, start: int
) -> int:
    from .job_runner import Ctx, StaleAttempt, _attempt_open
    from .jobs import Jobs, load_job_config

    jobs = Jobs(root)
    job = jobs.load().get(job_id)
    if (
        job is None
        or job.attempt != attempt
        or job.stage not in AGENT_STAGES
        or not _attempt_open(job)
    ):
        return _TEMPFAIL
    config = load_job_config(root)
    if config.check_slots is None:
        raise ValueError("heavy command shims require check_slots")
    ctx = Ctx(jobs, config, job, jobs.folder(job), Path(job.workspace))
    try:
        return _run(ctx, argv, env, name, start)
    except StaleAttempt:
        print("taskwatch: heavy command abandoned with its stale attempt", file=sys.stderr)
        return _TEMPFAIL


def main() -> int:
    root, directory, job, attempt, names, command, _, *args = sys.argv[1:]
    env = dict(os.environ)
    cwd = Path.cwd()
    real = _lookup(command, Path(directory), env, cwd)
    if real is None:
        print(f"taskwatch: {command}: executable not found", file=sys.stderr)
        return 127
    name, start = classify(command, args, tuple(names.split(",")), cwd)
    argv = [real, *args]
    try:
        if not name:
            os.execv(real, argv)
        return _heavy(Path(root), job, int(attempt), argv, env, name, start)
    except (OSError, ValueError) as exc:
        print(f"taskwatch: {exc}", file=sys.stderr)
        return 126


if __name__ == "__main__":
    sys.exit(main())
