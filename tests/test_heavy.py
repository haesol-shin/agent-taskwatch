import fcntl
import json
import os
import shlex
import signal
import subprocess
import sys
import time

import pytest

from taskwatch import heavy, job_runner
from taskwatch.jobs import load_job_config
from tests.git_fixture import add_hijacking_package
from tests.test_job_runner import Env, _hold_slot, _kill
from tests.test_jobs import host_config

NAMES = ("vitest", "playwright", "pytest")


@pytest.mark.parametrize(
    ("name", "args", "expected"),
    [
        ("pytest", ["-q"], ("pytest", 0)),
        ("pytest", ["--help"], ("", 0)),
        ("npx", ["--prefix", "ui", "vitest@1", "run"], ("vitest", 3)),
        ("npx", ["-p", "pkg", "--", "playwright"], ("playwright", 4)),
        ("npx", ["vitest", "-V"], ("", 0)),
        ("npx", ["eslint"], ("", 0)),
        ("npm", ["exec", "--package=example", "--", "vitest"], ("vitest", 4)),
        ("npm", ["test"], ("vitest", 1)),
        ("npm", ["t"], ("vitest", 1)),
        ("npm", ["run", "lint"], ("", 0)),
        ("npm", ["--prefix", "ui", "test"], ("playwright", 3)),
        ("npm", ["-C", "ui", "run", "test", "--", "-j3"], ("playwright", 5)),
        ("npm", ["--prefix=ui", "test"], ("playwright", 2)),
        ("npm", ["install"], ("", 0)),
        ("poetry", ["run", "pytest", "-q"], ("pytest", 2)),
        ("poetry", ["run", "python", "-m", "pytest"], ("pytest", 4)),
        ("poetry", ["run", "python", "-m"], ("", 0)),
        ("poetry", ["install"], ("", 0)),
        ("python", ["-m", "pytest"], ("", 0)),
    ],
)
def test_classify_worker_commands(tmp_path, name, args, expected):
    ui = tmp_path / "ui"
    ui.mkdir()
    (tmp_path / "package.json").write_text(
        '{"scripts":{"test":"vitest run","lint":"pytest-linter"}}'
    )
    (ui / "package.json").write_text('{"scripts":{"test":"playwright test"}}')
    assert heavy.classify(name, args, NAMES, tmp_path) == expected


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["--workers=3"], ["--workers=2"]),
        (["--workers", "3"], ["--workers", "2"]),
        (["-j3"], ["-j2"]),
        (["-j=3"], ["-j=2"]),
        (["-j", "1"], ["-j", "1"]),
        (["--workers=50%"], ["--workers=50%"]),
        ([], []),
        (["--", "--workers=3"], ["--", "--workers=3"]),
    ],
)
def test_cap_only_explicit_numeric_playwright_workers(args, expected):
    argv = ["npx", "-j3", "playwright", *args]
    heavy._cap_playwright(argv, 3)
    assert argv == ["npx", "-j3", "playwright", *expected]


def test_load_gate_is_strict_and_expires(monkeypatch, tmp_path):
    load = tmp_path / "loadavg"
    monkeypatch.setattr(heavy, "_LOADAVG", load)
    monkeypatch.setattr(heavy.time, "monotonic", lambda: 10)
    load.write_text("4.00 0.00 0.00 1/2 3\n")
    assert not heavy._admit(11, 4)
    assert heavy._admit(10, 4)
    load.write_text("3.99 0.00 0.00 1/2 3\n")
    assert heavy._admit(11, 4)
    load.unlink()
    assert heavy._admit(11, 4)


@pytest.fixture
def slot_job(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    env.seed({})
    workspace = env.folder() / "work"
    (env.folder() / "logs").mkdir()
    job = env.put("work", workspace=str(workspace))
    host_config(env.jobs.state.root, check_slots=1, heavy_commands=list(NAMES), stall_seconds=3)
    config = load_job_config(env.jobs.state.root)
    ctx = job_runner.Ctx(env.jobs, config, job, env.folder(), workspace)
    tools = tmp_path / "real tools"
    tools.mkdir()
    command = tools / "vitest"
    command.write_text(
        '#!/bin/sh\nprintf "%s %s\\n" "$TASKWATCH_SLOT_HELD" "$VITEST_MAX_WORKERS"\nexit 7\n'
    )
    command.chmod(0o700)
    monkeypatch.delenv(heavy.SLOT_HELD, raising=False)
    monkeypatch.setenv("VITEST_MAX_WORKERS", "5")
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    shims = ctx.folder / "shims"
    heavy.write_shims(
        shims, workspace, dict(os.environ), env.jobs.state.root, job.id, job.attempt, NAMES
    )
    return env, ctx, command


def _wrapper_argv(ctx, limit, *args):
    # Simulate gate expiry without depending on ambient host load.
    code = (
        "from pathlib import Path; from taskwatch import heavy; "
        f"heavy._LOADAVG = Path('absent-loadavg'); heavy._ADMISSION_SECONDS = {limit}; "
        "raise SystemExit(heavy.main())"
    )
    return [
        sys.executable,
        "-c",
        code,
        str(ctx.jobs.state.root),
        str(ctx.folder / "shims"),
        ctx.job.id,
        str(ctx.job.attempt),
        ",".join(NAMES),
        "vitest",
        "--",
        *args,
    ]


def _launch(ctx, *args, limit=60):
    return subprocess.Popen(
        _wrapper_argv(ctx, limit, *args),
        cwd=ctx.workspace,
        env=ctx.env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )


def _until(predicate):
    deadline = time.monotonic() + 15
    while not predicate():
        assert time.monotonic() < deadline, "wrapper did not reach expected state"
        time.sleep(0.05)


@pytest.mark.parametrize("limit", [0, 60], ids=["gate-expired", "before-expiry"])
def test_ordinary_wrapper_waits_for_the_slot_even_after_gate_expiry(slot_job, limit):
    env, ctx, _ = slot_job
    holder = _hold_slot(ctx)
    with _launch(ctx, limit=limit) as proc:
        try:
            _until(lambda: env.get().evidence_at > ctx.job.evidence_at)
            assert proc.poll() is None
            _kill(holder)
            stdout, stderr = proc.communicate(timeout=15)
            assert proc.returncode == 7 and stdout == "1 2\n"
            assert "waited" in stderr
            assert ("load gate expired" in stderr) == (limit == 0)
            row = json.loads((ctx.folder / "logs/heavy.log").read_text())
            assert row["name"] == "vitest" and row["wait"] > 0 and row["exit_code"] == 7
            assert row["borrowed_slot"] is False
        finally:
            _kill(holder)
            if proc.poll() is None:
                proc.kill()


def test_marked_shim_runs_while_the_only_slot_is_held(slot_job, monkeypatch):
    _, ctx, _ = slot_job
    monkeypatch.setenv(heavy.SLOT_HELD, "1")
    monkeypatch.setenv("VITEST_MAX_WORKERS", "1")
    holder = _hold_slot(ctx)
    try:
        proc = subprocess.run(
            ["vitest"], cwd=ctx.workspace, env=ctx.env, capture_output=True, text=True, timeout=15
        )
    finally:
        _kill(holder)
    assert proc.returncode == 7 and proc.stdout == "1 1\n"
    assert json.loads((ctx.folder / "logs/heavy.log").read_text())["exit_code"] == 7


def test_stale_shim_refuses_a_run_but_help_passes_through(slot_job):
    env, ctx, command = slot_job
    command.write_text('#!/bin/sh\nprintf "<%s>\\n" "$@"\n')
    env.put("work")
    options = dict(cwd=ctx.workspace, env=ctx.env, capture_output=True, text=True, timeout=15)
    stale = subprocess.run(["vitest", "some test"], **options)
    assert stale.returncode == 75 and stale.stdout == ""
    help_run = subprocess.run(["vitest", "--help", "some test"], **options)
    assert help_run.returncode == 0 and help_run.stdout == "<--help>\n<some test>\n"
    assert not (ctx.folder / "logs/heavy.log").exists()


def test_only_a_nested_wrapper_can_borrow_an_ancestors_slot_after_gate_expiry(slot_job):
    _, ctx, command = slot_job
    script = (
        "import os, subprocess, sys\n"
        "if sys.argv[1:]:\n"
        "    env = dict(os.environ)\n"
        "    del env['TASKWATCH_SLOT_HELD']\n"
        f"    sys.exit(subprocess.call({_wrapper_argv(ctx, 0)!r}, env=env))\n"
        "print(os.environ['TASKWATCH_SLOT_HELD'], os.environ['VITEST_MAX_WORKERS'])\n"
        "sys.exit(7)\n"
    )
    command.write_text(f'#!/bin/sh\nexec {shlex.join([sys.executable, "-c", script])} "$@"\n')
    with _launch(ctx, "nested") as proc:
        try:
            stdout, stderr = proc.communicate(timeout=15)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
    assert proc.returncode == 7 and stdout == "1 2\n"
    assert "nested command using an ancestor's host slot" in stderr
    log = ctx.folder / "logs/heavy.log"
    nested, outer = (json.loads(row) for row in log.read_text().splitlines())
    assert nested["borrowed_slot"] is True and nested["exit_code"] == 7
    assert outer["borrowed_slot"] is False and outer["exit_code"] == 7


def test_shim_uses_its_generated_directory_for_passthrough(slot_job, tmp_path):
    _, ctx, command = slot_job
    directory = tmp_path / "other shims"
    env = ctx.env
    heavy.write_shims(
        directory, ctx.workspace, env, ctx.jobs.state.root, ctx.job.id, ctx.job.attempt, NAMES
    )
    heavy.set_path(env, directory, enabled=True)
    heavy.set_path(env, ctx.folder / "shims", enabled=False)
    command.write_text('#!/bin/sh\nprintf "<%s>\\n" "$@"\n')
    proc = subprocess.run(
        ["vitest", "--help"], cwd=ctx.workspace, env=env, capture_output=True, text=True, timeout=15
    )
    assert proc.returncode == 0 and proc.stdout == "<--help>\n"


@pytest.mark.parametrize("stop", ["replace", "signal"])
def test_running_wrapper_refreshes_evidence_and_stops_the_child(slot_job, stop):
    env, ctx, command = slot_job
    script = "import os, time; open('child.pid', 'w').write(str(os.getpid())); time.sleep(60)"
    command.write_text(f"#!/bin/sh\nexec {shlex.join([sys.executable, '-c', script])}\n")
    pid_file = ctx.workspace / "child.pid"
    with _launch(ctx) as proc:
        try:
            _until(lambda: pid_file.is_file() and pid_file.stat().st_size > 0)
            pid = int(pid_file.read_text())
            initial = env.get().evidence_at
            _until(lambda: env.get().evidence_at > initial)
            if stop == "replace":
                env.put("work")
                expected = 75
            else:
                proc.send_signal(signal.SIGTERM)
                expected = 128 + signal.SIGTERM
            proc.communicate(timeout=15)
            assert proc.returncode == expected
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
            if stop == "signal":
                with job_runner._slot_paths(ctx)[0].open("rb") as slot:
                    fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            if proc.poll() is None:
                proc.kill()
                if pid_file.exists() and pid_file.stat().st_size > 0:
                    try:
                        os.kill(int(pid_file.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        pass


def test_a_shim_does_not_import_the_package_of_the_worktree(slot_job, tmp_path):
    _, ctx, _ = slot_job
    marker = tmp_path / "marker"
    add_hijacking_package(tmp_path / "hijack", marker)
    # A version query needs no slot, so host load cannot delay it.
    proc = subprocess.run(
        [ctx.folder / "shims" / "vitest", "--version"],
        cwd=tmp_path / "hijack",
        env=ctx.env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert not marker.exists()
    assert proc.returncode == 7, proc.stderr
