"""Standalone job commands. This module does not load the Hermes adapter."""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path

from .activity import activity
from .job_findings import stop_problems
from .job_land import restartable_base_stop
from .jobs import JobConfig, Jobs, JobState, load_job_config, supersede_problem
from .state import RecordError, _create_new, _make_dirs

# Commands after which a scan runs at once: a step ended, or a job became startable.
WAKE_COMMANDS = frozenset({"run", "submit", "approve", "resume", "amend"})


_GROUPS = """commands by use:
  first use           init, submit, show, brief
  attention           needs, cancel, wait, approve, resume, amend
  result and text     check, text
  operator            scan, run

`taskwatch <command> --help` describes one command."""


def _command(commands, name: str, text: str) -> argparse.ArgumentParser:
    return commands.add_parser(name, help=text, description=text)


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(
        prog="taskwatch", epilog=_GROUPS, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    cli.add_argument(
        "--root", type=Path, default=None, help="State root (default HERMES_HOME, then ~/.hermes)"
    )
    commands = cli.add_subparsers(dest="command", required=True)
    init = _command(commands, "init", "Write config and timer units without activating them")
    init.add_argument("--unit-dir", type=Path, help="Empty folder to stage the scan units in")
    submit = _command(commands, "submit", "Durably store an approved job JSON document")
    submit.add_argument("file", type=Path, help="The job JSON document")
    _command(commands, "scan", "Schedule job steps once (operator; the timer runs it)")
    run = _command(commands, "run", "Run one reserved job step (operator; scan starts it)")
    run.add_argument("job")
    run.add_argument("--attempt", type=int, required=True, help="The attempt scan reserved")
    show = _command(commands, "show", "Print the record of a job, or of every job")
    show.add_argument("job", nargs="?")
    needs = _command(commands, "needs", "List what needs the owner; read only, no lock")
    needs.add_argument(
        "--from", dest="cursor", type=_seconds(0), help="Cursor from an earlier list"
    )
    needs.add_argument("--wait", action="store_true", help="Block until something new needs you")
    needs.add_argument(
        "--include-done", action="store_true", help="With --wait, wake on every new completion"
    )
    needs.add_argument("--timeout", type=_seconds(1), default=82800, help="Seconds (default 82800)")
    needs.add_argument("--interval", type=_seconds(5), default=30, help="Poll seconds (min 5)")
    brief = _command(commands, "brief", "Print the decision brief of a job, composed on read")
    brief.add_argument("job")
    check = _command(
        commands,
        "check",
        "Print what the runner's shape checks reject now; read only for the result",
    )
    check.add_argument("job")
    check.add_argument(
        "--run-command", action="store_true", help="Also run the job's check command"
    )
    text = _command(commands, "text", "Write the reviewed publication texts")
    text.add_argument("job")
    text.add_argument("--pr", help="Unit id; optional when the job has one unit")
    text.add_argument(
        "--out", type=Path, required=True, help="Folder for title.txt, body.md and commit.txt"
    )
    amend = _command(commands, "amend", "Change the plan of an approved job in place")
    amend.add_argument("job")
    amend.add_argument(
        "file", type=Path, help="JSON with spec, intent, prompt, inputs, predecessors"
    )
    amend.add_argument("--reason", required=True, help="Recorded with the amendment")
    actions = {
        "cancel": "End a job",
        "wait": "Park an unfinished job until the owner approves",
        "approve": "Open a job that waits for approval",
        "resume": "Restore a job that waits for user judgment",
    }
    for name, summary in actions.items():
        action = _command(commands, name, summary)
        action.add_argument("job")
        action.add_argument("--reason", required=True, help="Recorded with the decision")
        if name == "approve":
            action.add_argument("--scope", help="Replace the approved scope with this exact text")
        if name == "cancel":
            link = action.add_mutually_exclusive_group()
            link.add_argument(
                "--superseded-by",
                metavar="JOB",
                help="A job of the same target that replaces this one; successors follow it",
            )
            link.add_argument(
                "--landed-as",
                metavar="SHA",
                type=_commit,
                help="A commit of origin's default branch that landed this job by hand",
            )
    return cli


def _commit(text: str) -> str:
    if re.fullmatch(r"[0-9a-fA-F]{7,40}", text) is None:
        raise argparse.ArgumentTypeError("must be 7 to 40 hexadecimal digits")
    return text.lower()


def _seconds(minimum: int):
    def parse(text: str) -> int:
        value = int(text)
        if value < minimum:
            raise argparse.ArgumentTypeError(f"must be at least {minimum}")
        return value

    return parse


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    root = (
        args.root or Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
    ).resolve()
    if args.command == "text":
        return _text(args, root)
    if args.command == "brief":
        return _brief(args, root)
    if args.command == "needs":
        return _needs(args, root)
    if args.command == "check":
        return _check(args, root)
    try:
        result = _dispatch(args, root)
    except (ValueError, OSError, RecordError, KeyError) as exc:
        print(f"taskwatch: {exc}", file=sys.stderr)
        return 1
    if args.command in WAKE_COMMANDS:
        _wake(root)
    if result is not None:
        print(json.dumps(result, sort_keys=True))
    return 0


def _wake(root: Path) -> None:
    """A failed wake only costs the wait for the timer, so it never changes the exit code."""
    from .job_scan import Systemd

    try:
        Systemd(root).wake()
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"taskwatch: warning: wake failed: {exc}", file=sys.stderr)


def _needs(args: argparse.Namespace, root: Path) -> int:
    """0 listed, 3 time limit, 2 usage error, 1 other error. Nothing is written."""
    from .job_watch import needs

    if args.wait and args.cursor is None:
        print("taskwatch: needs --wait needs --from <cursor>", file=sys.stderr)
        return 2
    if args.include_done and not args.wait:
        print("taskwatch: needs --include-done needs --wait", file=sys.stderr)
        return 2
    try:
        code, report = needs(
            root,
            cursor=args.cursor,
            wait=args.wait,
            include_done=args.include_done,
            timeout=args.timeout,
            interval=args.interval,
        )
    except (ValueError, OSError, RecordError) as exc:
        print(f"taskwatch: {exc}", file=sys.stderr)
        return 1
    print(report)
    return code


def _check(args: argparse.Namespace, root: Path) -> int:
    """0 no problem, 1 problems printed, 2 unknown job or nothing to check."""
    from .job_runner import shape_problems

    try:
        jobs = Jobs(root)
        job = jobs.load().get(args.job)
        if job is None:
            print(f"taskwatch: unknown job {args.job}", file=sys.stderr)
            return 2
        problems = shape_problems(jobs, load_job_config(root), job, args.run_command)
    except (ValueError, OSError, RecordError) as exc:
        print(f"taskwatch: {exc}", file=sys.stderr)
        return 2
    if problems:
        print("\n".join(f"- {problem}" for problem in problems))
        return 1
    print("no problems")
    return 0


def _brief(args: argparse.Namespace, root: Path) -> int:
    """0 printed the brief, 2 unknown job. Read only; the brief is composed on every call."""
    from .brief import cap, compose, reply_template, trailer

    try:
        jobs = Jobs(root)
        job = jobs.load().get(args.job)
        if job is None:
            print(f"taskwatch: unknown job {args.job}", file=sys.stderr)
            return 2
        lines = compose(jobs, load_job_config(root), job)
    except (ValueError, OSError, RecordError) as exc:
        print(f"taskwatch: {exc}", file=sys.stderr)
        return 1
    tail = (*trailer(jobs, job), f"Worker brief: {jobs.folder(job) / 'brief.md'}")
    if template := reply_template(job):
        tail += (template,)
    # The full brief retains every open bot finding and durable follow-up reference.
    bot = job.land_state.get("bot", {})
    active = bot.get("followup", {}).get("findings") or any(
        thread.get("status") == "open" for thread in bot.get("threads", {}).values()
    )
    print("\n".join([*lines, *tail] if active else cap(lines, tail)))
    return 0


def _text(args: argparse.Namespace, root: Path) -> int:
    """0 wrote the copy, 2 the text or snapshot changed since review, 3 no review passed."""
    from .job_env import job_environment
    from .job_text import reviewed_copy

    try:
        jobs = Jobs(root)
        job = jobs.load()[args.job]
        env = job_environment(load_job_config(root).env)
        code, lines = reviewed_copy(job, env, jobs.folder(job), args.pr, args.out)
    except (ValueError, OSError, RecordError, KeyError) as exc:
        print(f"taskwatch: {exc}", file=sys.stderr)
        return 1
    print("\n".join(lines), file=sys.stderr if code else sys.stdout)
    return code


def _dispatch(args: argparse.Namespace, root: Path):
    jobs = Jobs(root)
    if args.command == "init":
        return _init(root, args.unit_dir)
    if args.command == "submit":
        return jobs.submit(json.loads(args.file.read_text(encoding="utf-8"))).to_json()
    if args.command == "amend":
        document = json.loads(args.file.read_text(encoding="utf-8"))
        return jobs.amend(args.job, document, args.reason).to_json()
    if args.command == "show":
        now = time.time()
        records = jobs.load()
        if args.job:
            job = records[args.job]
            return {**job.to_json(), "activity": activity(job, jobs.folder(job), now)}
        return [
            {**job.to_json(), "activity": activity(job, jobs.folder(job), now)}
            for job in records.values()
        ]
    if args.command == "scan":
        from .job_scan import scan_jobs

        return scan_jobs(jobs, load_job_config(root))
    if args.command == "run":
        from .job_runner import run_job

        code = run_job(jobs, load_job_config(root), args.job, args.attempt)
        if code:
            raise ValueError(f"job step failed with exit code {code}")
        return None
    return _action(jobs, root, args)


def _landed_link(jobs: Jobs, root: Path, args: argparse.Namespace) -> dict:
    """The `--landed-as` link, checked against origin before the state lock is taken: the
    fetch can be slow, and a scan must not wait for it."""
    from .job_env import job_environment
    from .job_workspace import WorkspaceError, landed_commit

    job = jobs.load()[args.job]
    try:
        sha = landed_commit(job.target, args.landed_as, job_environment(load_job_config(root).env))
    except WorkspaceError as exc:
        raise ValueError(str(exc)) from None
    return {"landed_as": sha}


def _cancel_link(job: JobState, records: dict[str, JobState], args: argparse.Namespace) -> dict:
    """The link a cancel records; a refused `--superseded-by` leaves the record unchanged."""
    if args.superseded_by is None:
        return {}
    if problem := supersede_problem(job, args.superseded_by, records):
        raise ValueError(problem)
    return {"superseded_by": args.superseded_by}


def _resume_base_fix(job: JobState) -> dict:
    if not restartable_base_stop(job, job.wait_reason):
        return {}
    if job.resume_stage != "fix" and not job.land_state.get("base_update_enabled"):
        # Older records without an active base update still retry the saved land stage.
        return {}
    return {
        "resume_stage": "fix",
        "land_state": {**job.land_state, "restart_after_fix": True},
    }


def _action(jobs: Jobs, root: Path, args: argparse.Namespace) -> dict:
    now = time.time()
    landed = _landed_link(jobs, root, args) if getattr(args, "landed_as", None) else {}
    with jobs.state.lock():
        records = jobs.load()
        job = records[args.job]
        command = args.command
        link: dict = {}
        if command == "cancel":
            link = landed or _cancel_link(job, records, args)
            job = replace(job, stage="cancelled", wait_reason=args.reason, retry_not_before=0.0)
        elif command == "wait":
            if job.stage not in {"work", "check", "review", "fix", "land", "queued"}:
                raise ValueError("only an unfinished job can wait for approval")
            resume = job.resume_stage if job.stage == "queued" else job.stage
            job = replace(job, resume_stage=resume, stage="approval_wait", wait_reason=args.reason)
        elif command == "approve":
            if job.stage != "approval_wait":
                raise ValueError("job is not waiting for approval")
            job = replace(
                job,
                approval_required=False,
                approval_source=f"{job.approval_source}\nGate {_date(now)}: {args.reason}",
                approval_scope=args.scope if args.scope is not None else job.approval_scope,
                stage="queued",
                wait_reason="",
            )
        elif command == "resume":
            if job.stage != "user_wait":
                raise ValueError("job needs user judgment")
            _check_root_cause(jobs, job)
            base_fix = _resume_base_fix(job)
            # A resume opens a new review cycle at the saved stage and keeps every record. It
            # never skips a rate-limit deadline: the scanner still waits for `retry_not_before`.
            landing = job.resume_stage == "land" and not base_fix
            job = replace(
                job,
                stage="deliver_pending" if job.resume_stage == "deliver_pending" else "queued",
                wait_reason="",
                error="",
                recoveries=0,
                # Landing neither spends nor renews review budget; its stops are not review stops.
                reviews_used=job.reviews_used if landing else 0,
                review_cycle_start=job.review_cycle_start if landing else len(job.reviews),
                review_inflight=job.review_inflight if landing else 0,
                # A new cycle opens a new check budget too; landing keeps the one it has.
                check_cycle_start=job.check_cycle_start if landing else len(job.checks),
                **base_fix,
            )
        entry = sum(e.get("type") in {"resume", "approve"} for e in job.events) + 1
        event = {"type": command, "at": now, "reason": args.reason, **link}
        if command in {"resume", "approve"}:
            # A monotonic owner entry is distinct even when two commands share a timestamp.
            event["entry"] = entry
        job = replace(job, events=(*job.events, event))
        jobs.save(job, now)
        return job.to_json()


def _check_root_cause(jobs: Jobs, job: JobState) -> None:
    """After a root-cause stop, a resume needs a note changed since the stop and complete for
    every rule that triggered it."""
    if job.wait_reason != "root_cause_required":
        return
    stops = [
        event
        for event in job.events
        if event.get("type") == "user_wait" and event.get("reason") == "root_cause_required"
    ]
    problems = stop_problems(jobs.folder(job), stops[-1]) if stops else []
    if problems:
        raise ValueError("resume needs the root-cause analysis: " + "; ".join(problems))


def _date(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(now))


def _init(root: Path, unit_dir: Path | None) -> dict:
    directory = root / "taskwatch"
    _make_dirs(directory)
    config = directory / "jobs-config.json"
    data = {"version": 1, **asdict(JobConfig())}
    data.pop("review_command")
    data.pop("print_review_command")
    data.pop("env")
    data.pop("bullet_one_line")
    data.pop("language")
    data.pop("review_mode")
    data.pop("install_command")
    data.pop("install_commands")
    data.pop("worktree_setup_commands")
    data.pop("review_bots")
    data.pop("review_bot_wait")
    data.pop("land_base_update")
    data.pop("worker_mode")
    data.pop("worker_command")
    data.pop("worker_roles")
    data.pop("private_tmp")
    data.pop("check_slots")
    data.pop("heavy_commands")
    data.pop("land_concurrent_ci")
    data.pop("land_conflict_fix")
    data.pop("ci_rerun")
    data.pop("short_review")
    data.pop("cleanup_days")
    if not config.exists():
        _create_new(config, (json.dumps(data, indent=2) + "\n").encode(), 0o600)
    load_job_config(root)
    if unit_dir is not None:
        from .units import timer_text

        _make_dirs(unit_dir)
        command = " ".join(
            _unit_arg(item)
            for item in (sys.executable, "-m", "taskwatch.job_cli", "--root", str(root), "scan")
        )
        service = (
            "[Unit]\nDescription=Scan the taskwatch job board once\n\n"
            "[Service]\nType=oneshot\n" + f"ExecStart={command}\n"
        )
        for name, text in (
            ("agent-taskwatch-scan.service", service),
            ("agent-taskwatch-scan.timer", timer_text()),
        ):
            path = unit_dir / name
            if path.exists():
                raise ValueError("unit exists; inspect it before replacing the timer entry point")
            _create_new(path, text.encode(), 0o644)
    return {"config": str(config), "units_written": unit_dir is not None, "activated": False}


def _unit_arg(value: str) -> str:
    if any(char in value for char in "\n\r\x00"):
        raise ValueError("unit arguments cannot contain control characters")
    return (
        '"'
        + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
        + '"'
    )


if __name__ == "__main__":
    raise SystemExit(main())
