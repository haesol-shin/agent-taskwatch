"""The runner against a fake omp RPC process: real subprocess, real files, no model."""

import base64
import hashlib
import json
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from taskwatch import job_runner, review_docs
from taskwatch.fingerprint import files_fingerprint, head_sha
from taskwatch.job_cli import main as cli_main
from taskwatch.job_rpc import FrameDecoder, RpcClient, RpcError
from taskwatch.job_runner import run_job
from taskwatch.job_scan import scan_jobs
from taskwatch.jobs import JobConfig, Jobs, JobState
from taskwatch.rate_limit import RateLimit
from tests.git_fixture import add_hijacking_package, make_repo
from tests.spec_fixture import VALID_SPEC
from tests.test_jobs import host_config
from tests.verdicts import CODE_PASS
from tests.warp_clock import WarpedTime

FAKE = Path(__file__).with_name("fake_omp.py")
PASS = (
    '{"verdict": "PASS", "blocking": false, "reviewer": "reviewer.invalid",'
    ' "checked": "the diff", "not_checked": "runtime"}'
)
FAIL = (
    '{"verdict": "FAIL", "blocking": true, "reviewer": "reviewer.invalid",'
    ' "checked": "the diff", "not_checked": "runtime"}'
)
BRIEF = """## Why
Synthetic job.

## What changed and why
- Wrote the result file. See out.txt:1

## Choices made
| choice | picked | reason | source | who |
|---|---|---|---|---|
| format | text | synthetic | none | agent |

## Decisions needed
none

## Where to look
out.txt:1

## Card
Synthetic job done; nothing for you to decide.
- The helper now exists.
"""
CHOICES = (
    '{"picks": [], "decided": [], "existing_tools": [{"need": "x", "searched": ["a", "b", "c"],'
    ' "found": []}]}'
)
GOOD_FILES = {
    "out.txt": "ok\n",
    "PROGRESS.md": "done\n",
    "checklist.json": '{"items": [{"id": "a", "passes": true}]}',
    "brief.md": BRIEF,
}
RECORDS = {"PROGRESS.md", "checklist.json", "brief.md"}
CHECK = [
    sys.executable,
    "-c",
    "import sys; print('to-stdout', flush=True); print('to-stderr', file=sys.stderr);"
    " sys.exit(0 if open('out.txt').read().strip() == 'ok' else 1)",
]
GIT = [
    "git",
    "-c",
    "user.name=Dev",
    "-c",
    "user.email=dev@example.invalid",
    "-c",
    "commit.gpgsign=false",
]


class Env:
    def __init__(self, tmp_path: Path, monkeypatch, review: str = "source", target=None, **extra):
        self.tmp = tmp_path
        self.jobs = Jobs(tmp_path / "root")
        self.config = JobConfig(omp_command=(sys.executable, str(FAKE)), rpc_timeout=5)
        self.state = tmp_path / "fake-state"
        monkeypatch.setenv("FAKE_OMP_SCENARIO", str(tmp_path / "scenario.json"))
        monkeypatch.setenv("FAKE_OMP_STATE", str(self.state))
        monkeypatch.setattr(job_runner, "SETTLE_POLL", 0.1)
        (tmp_path / "intent.md").write_text("intent text\n", encoding="utf-8")
        (tmp_path / "spec.md").write_text(VALID_SPEC, encoding="utf-8")
        (tmp_path / "w.txt").write_text("work only\n", encoding="utf-8")
        (tmp_path / "r.txt").write_text("review only\n", encoding="utf-8")
        if target is None:
            target = tmp_path / "target"
            target.mkdir()
        self.job = self.jobs.submit(
            {
                "receipt_key": "k1",
                "approval_source": "msg-1",
                "approval_scope": "task-1",
                "prompt": "ORIGINAL PROMPT TEXT\nline two",
                "review": review,
                "target": str(target),
                "intent": str(tmp_path / "intent.md"),
                "spec": str(tmp_path / "spec.md"),
                "outputs": ["out.txt", "choices.json"] if review == "design" else ["out.txt"],
                "check_command": CHECK,
                "checklist": "checklist.json",
                "progress": "PROGRESS.md",
                "inputs": {"work": [str(tmp_path / "w.txt")], "review": [str(tmp_path / "r.txt")]},
                **extra,
            },
            1000.0,
        )
        self.attempt = 0
        self.scenario([])

    def scenario(self, turns: list, **extra) -> None:
        # Each scenario starts at its first turn; the counter is shared across fake processes.
        (self.state / "turn.txt").unlink(missing_ok=True)
        (self.tmp / "scenario.json").write_text(
            json.dumps({"turns": turns, **extra}), encoding="utf-8"
        )

    def folder(self) -> Path:
        return self.jobs.folder(self.job)

    def get(self) -> JobState:
        return self.jobs.load()[self.job.id]

    def put(self, stage: str, **changes) -> JobState:
        """A launch as the scanner makes it: a review reserves one attempt before it starts."""
        self.attempt += 1
        with self.jobs.state.lock():
            job = self.get()
            if stage == "review":
                changes.setdefault("reviews_used", job.reviews_used + 1)
                changes.setdefault("review_inflight", self.attempt)
            job = replace(job, stage=stage, attempt=self.attempt, unit="u", ended_at=0.0, **changes)
            self.jobs.save(job, 2000.0 + self.attempt)
        return job

    def run(self, stage: str, **changes) -> int:
        self.put(stage, **changes)
        return run_job(self.jobs, self.config, self.job.id, self.attempt)

    def seed(self, files: dict) -> None:
        """Result files go to the workspace; the job records to the job folder."""
        work = self.folder() / "work"
        work.mkdir(parents=True, exist_ok=True)
        for name, text in files.items():
            base = self.folder() if name in RECORDS else work
            (base / name).write_text(text, encoding="utf-8")

    def log(self) -> list[dict]:
        return [json.loads(x) for x in (self.state / "log.jsonl").read_text().splitlines()]

    def prompts(self) -> list[str]:
        return [x["message"] for x in self.log() if x.get("type") == "prompt"]

    def to_review(self) -> None:
        self.seed(GOOD_FILES)
        assert self.run("check") == 0
        assert self.get().stage == "review"


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def work_turn(**extra) -> dict:
    # The workspace and the job folder are siblings of the records, so `..` reaches them.
    writes = {("../" + k if k in RECORDS else k): v for k, v in GOOD_FILES.items()}
    return {"writes": writes, **extra}


# --- protocol -------------------------------------------------------------------------------


def chunk(chunk_id: str, index: int, count: int, length: int, data: bytes) -> dict:
    return {
        "type": "rpc_chunk",
        "chunkId": chunk_id,
        "index": index,
        "count": count,
        "byteLength": length,
        "data": base64.b64encode(data).decode(),
    }


def test_decoder_reassembles_and_rejects_bad_sequences():
    body = json.dumps({"type": "response", "id": "a"}).encode()
    half = len(body) // 2
    decoder = FrameDecoder()
    assert decoder.push(chunk("c", 0, 2, len(body), body[:half])) is None
    assert decoder.push(chunk("c", 1, 2, len(body), body[half:]))["id"] == "a"
    decoder = FrameDecoder()
    decoder.push(chunk("c", 0, 2, len(body), body[:half]))
    with pytest.raises(RpcError):
        decoder.push({"type": "agent_start"})
    decoder = FrameDecoder()
    decoder.push(chunk("c", 0, 2, len(body), body[:half]))
    with pytest.raises(RpcError):
        decoder.push(chunk("other", 1, 2, len(body), body[half:]))
    decoder = FrameDecoder()
    decoder.push(chunk("c", 0, 2, len(body), body[:half]))
    with pytest.raises(RpcError):
        decoder.push(chunk("c", 1, 2, len(body) + 3, body[half:]))
    with pytest.raises(RpcError):
        FrameDecoder(max_bytes=10).push(chunk("c", 0, 2, 11, b"x"))
    with pytest.raises(RpcError):
        FrameDecoder().push({**chunk("c", 0, 2, 4, b"abcd"), "data": "not base64!"})


# --- work and check -------------------------------------------------------------------------


def test_pipeline_from_work_to_deliver_pending(env):
    env.scenario([work_turn(), {"reply": f"{PASS}\nNo findings."}])
    assert env.run("work") == 0
    job = env.get()
    assert (job.stage, job.resume_stage) == ("check", "check")
    assert job.ended_at > 0 and job.workspace == str(env.folder() / "work")
    assert job.session_path.endswith("s1.jsonl")
    assert job.session_dir == str(env.folder() / "sessions" / "work")
    types = [e["type"] for e in job.events]
    assert {"agent_start", "prompt_result", "session_settled", "step_exit"} <= set(types)
    log = env.log()
    assert {"type": "negotiate_protocol", "id": log[1]["id"], "protocolVersion": 2} == log[1]
    assert log[0]["argv"] == ["--mode", "rpc", "--no-ui"]
    assert log[0]["cwd"] == str(env.folder() / "work")
    assert env.prompts()[0].startswith("ORIGINAL PROMPT TEXT\nline two")
    assert "msg-1" in env.prompts()[0] and "task-1" in env.prompts()[0]
    assert (env.folder() / "WORKFLOW.md").is_file()
    assert (env.folder() / "review-docs" / "agent-taskwatch" / "review" / "source.md").is_file()

    assert env.run("check") == 0
    job = env.get()
    assert job.stage == "review" and job.recoveries == 0
    record = job.checks[-1]
    assert record["ok"] and record["exit_code"] == 0
    assert Path(record["log"]).read_text().split() == ["to-stdout", "to-stderr"]
    assert job.fingerprint == files_fingerprint(env.folder() / "work", ["out.txt"])
    assert job.basis

    assert env.run("review") == 0
    job = env.get()
    assert job.stage == "deliver_pending"
    review = job.reviews[-1]
    assert review["ok"] and review["fingerprint"] == job.fingerprint
    assert "No findings." in review["body"]
    work_prompt, review_prompt = env.prompts()
    assert "work-0.txt" in work_prompt and "review-0.txt" not in work_prompt
    assert "review-0.txt" in review_prompt and "work-0.txt" not in review_prompt


def granted_paths(text: str) -> set[Path]:
    return {Path(p).resolve() for p in re.findall(r"^- `([^`]+)`$", text, re.MULTILINE)}


@pytest.mark.parametrize("public_text", [False, True])
def test_worker_file_grants_match_in_work_fix_and_resume(tmp_path, monkeypatch, public_text):
    repo = make_repo(tmp_path, "repo")
    env = Env(
        tmp_path,
        monkeypatch,
        review="code",
        target=repo,
        progress="records/progress.md",
        checklist="records/checklist.json",
        **({"public_text": [{"id": "change", "base": "main"}]} if public_text else {}),
    )
    expected = {
        env.folder() / name
        for name in (
            "records/progress.md",
            "records/checklist.json",
            "brief.md",
            "findings.json",
            "root-cause.md",
        )
    }
    if public_text:
        expected |= {
            env.folder() / "pr/change" / name for name in ("title.txt", "body.md", "commit.txt")
        }
    env.scenario([{"die_after_content": True}, {}, {}])
    assert env.run("work") == 1
    assert env.run("work", session_dir=env.get().session_dir) == 0
    assert env.run("fix") == 0
    workflow = (env.folder() / "WORKFLOW.md").read_text()
    for text in [workflow, *env.prompts()]:
        assert granted_paths(text) == expected
        assert granted_paths(text.split("## Approval", 1)[1]) == expected
    assert all(text.startswith(env.job.prompt) for text in env.prompts())


def test_review_only_approval_has_no_worker_file_grants(tmp_path, monkeypatch):
    from tests.test_review_only import Review

    review = Review(tmp_path, monkeypatch)
    review.scenario([{"reply": f"{PASS}\nNo findings."}])
    assert review.run() == 0
    assert review.get().stage == "deliver_pending"
    (message,) = review.prompts()
    assert granted_paths(message) == set()


def test_stale_attempt_runs_nothing(env):
    env.put("work")
    assert run_job(env.jobs, env.config, env.job.id, env.attempt - 1) == 2
    assert not (env.state / "log.jsonl").exists()
    assert run_job(env.jobs, env.config, "0" * 32, 1) == 2


def test_check_failures_route_to_fix_then_user_wait(env):
    env.seed({**GOOD_FILES, "out.txt": "bad\n"})
    assert env.run("check") == 0
    job = env.get()
    assert (job.stage, job.recoveries, job.ended_at > 0) == ("fix", 1, True)
    assert "exited 1" in job.error and "to-stderr" in Path(job.checks[-1]["log"]).read_text()
    assert job.fingerprint == job.checks[-1]["fingerprint"]
    assert env.run("check", recoveries=3) == 0
    job = env.get()
    assert (job.stage, job.wait_reason) == ("user_wait", "check_failed")


def _counting_check(env, counter: Path) -> None:
    script = (
        f"open({str(counter)!r}, 'a').write('x')\n"
        "import sys\nsys.exit(0 if open('out.txt').read().strip() == 'ok' else 1)\n"
    )
    with env.jobs.state.lock():
        env.jobs.save(replace(env.get(), check_command=(sys.executable, "-c", script)), 1500.0)


def test_check_reuses_a_passing_command_run_for_the_same_result(env, tmp_path):
    counter = tmp_path / "runs.txt"
    _counting_check(env, counter)
    env.seed({k: v for k, v in GOOD_FILES.items() if k != "PROGRESS.md"})
    assert env.run("check") == 0
    first = env.get().checks[-1]
    assert counter.read_text() == "x" and first["exit_code"] == 0 and not first["ok"]
    assert any("PROGRESS.md" in p for p in first["problems"])
    # Only a record outside the result was missing: the command is not run again.
    (env.folder() / "PROGRESS.md").write_text("done\n", encoding="utf-8")
    assert env.run("check") == 0
    job = env.get()
    second = job.checks[-1]
    assert counter.read_text() == "x"
    assert second["ok"] and second["reused_check"] == first["seq"]
    assert (second["log"], second["log_sha256"]) == (first["log"], first["log_sha256"])
    assert job.stage == "review"
    # Later reuse points at the run that happened, not at the reuse.
    assert env.run("check") == 0
    assert env.get().checks[-1]["reused_check"] == first["seq"]
    # Reused checks still run the file checks.
    (env.folder() / "PROGRESS.md").unlink()
    assert env.run("check") == 0
    assert any("PROGRESS.md" in p for p in env.get().checks[-1]["problems"])


def test_check_runs_the_command_when_the_result_or_basis_changed(env, tmp_path):
    counter = tmp_path / "runs.txt"
    _counting_check(env, counter)
    env.seed(GOOD_FILES)
    assert env.run("check") == 0
    assert counter.read_text() == "x"
    (env.folder() / "work" / "out.txt").write_text("ok\nmore\n", encoding="utf-8")
    assert env.run("check") == 0
    assert counter.read_text() == "xx" and "reused_check" not in env.get().checks[-1]
    (tmp_path / "spec.md").write_text(VALID_SPEC + "\nchanged\n", encoding="utf-8")
    assert env.run("check") == 0
    assert counter.read_text() == "xxx" and "reused_check" not in env.get().checks[-1]


def test_check_does_not_reuse_a_failed_command_run(env, tmp_path):
    counter = tmp_path / "runs.txt"
    _counting_check(env, counter)
    env.seed({**GOOD_FILES, "out.txt": "bad\n"})
    assert env.run("check") == 0
    assert env.run("check") == 0
    assert counter.read_text() == "xx"


def test_check_requires_files_checklist_and_progress(env):
    env.seed({"out.txt": "ok\n", "checklist.json": '{"items": [{"id": "a", "passes": false}]}'})
    assert env.run("check") == 0
    problems = env.get().checks[-1]["problems"]
    assert any("PROGRESS.md" in p for p in problems)
    assert any("do not pass: a" in p for p in problems)


HOLDER = (
    "import fcntl, os, sys, time\n"
    "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o644)\n"
    "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
    "print('held', flush=True)\n"
    "time.sleep(60)\n"
)


def _slot_ctx(env, check_slots, command=None, **config) -> job_runner.Ctx:
    job = env.get() if command is None else replace(env.get(), check_command=tuple(command))
    loaded = replace(env.config, check_slots=check_slots, **config)
    return job_runner.Ctx(env.jobs, loaded, job, env.folder(), env.folder() / "work")


def _hold_slot(ctx) -> subprocess.Popen:
    slot = job_runner._slot_paths(ctx)[0]
    slot.parent.mkdir(parents=True, exist_ok=True)
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(slot)], stdout=subprocess.PIPE, text=True
    )
    assert holder.stdout.readline().strip() == "held"
    return holder


def _kill(holder: subprocess.Popen) -> None:
    if holder.poll() is None:
        holder.kill()
    holder.wait(timeout=10)
    holder.stdout.close()


def test_check_slots_run_commands_one_after_another(env, tmp_path):
    env.seed({})
    marker = tmp_path / "order.txt"
    command = [
        sys.executable,
        "-c",
        f"import time\n"
        f"open({str(marker)!r}, 'a').write('start\\n')\n"
        "time.sleep(0.3)\n"
        f"open({str(marker)!r}, 'a').write('end\\n')\n",
    ]
    ctx = _slot_ctx(env, 1, command)
    runs = []
    threads = [
        threading.Thread(
            target=lambda index=index: runs.append(
                job_runner._run_command(ctx, tmp_path / f"check-{index}.log")
            )
        )
        for index in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert len(runs) == 2
    assert [problem for _, problems in runs for problem in problems] == []
    assert marker.read_text().split() == ["start", "end", "start", "end"]


def test_a_killed_slot_holder_frees_its_slot(env):
    env.seed({})
    ctx = _slot_ctx(env, 1)
    acquired = threading.Event()
    fds = []

    def take() -> None:
        fds.append(job_runner._acquire_slot(ctx))
        acquired.set()

    holder = _hold_slot(ctx)
    thread = threading.Thread(target=take)
    try:
        thread.start()
        # The lock is on a file, so the cap holds across processes.
        assert not acquired.wait(0.5)
        holder.kill()
        assert acquired.wait(5)
    finally:
        _kill(holder)
        thread.join(5)
        for fd in fds:
            job_runner._release_slot(fd)
    assert len(fds) == 1 and fds[0] is not None


def test_waiting_for_a_slot_is_outside_the_check_timeout(env, tmp_path, monkeypatch):
    env.seed({})
    ctx = _slot_ctx(env, 1, [sys.executable, "-c", "print('ok')"], rpc_timeout=60)
    holder = _hold_slot(ctx)
    timer = threading.Timer(0.5, holder.kill)
    clock = WarpedTime()
    monkeypatch.setattr(job_runner, "time", clock)
    acquire = job_runner._acquire_slot

    def acquire_after_an_hour(ctx):
        # A deadline taken before the slot wait has now expired; a slow command start has not.
        slot = acquire(ctx)
        clock.sleep(3600)
        return slot

    monkeypatch.setattr(job_runner, "_acquire_slot", acquire_after_an_hour)
    try:
        timer.start()
        record, problems = job_runner._run_command(ctx, tmp_path / "check.log")
    finally:
        timer.cancel()
        _kill(holder)
    assert problems == [] and record["exit_code"] == 0


@pytest.mark.parametrize("inherited", [False, True])
def test_a_check_marks_its_slot_without_retaking_an_inherited_slot(env, monkeypatch, inherited):
    env.seed({})
    env.put("work")
    monkeypatch.delenv("TASKWATCH_SLOT_HELD", raising=False)
    monkeypatch.setenv("VITEST_MAX_WORKERS", "5")
    probe = "import os; print(os.getenv('TASKWATCH_SLOT_HELD'), os.getenv('VITEST_MAX_WORKERS'))"
    command = [sys.executable, "-c", probe]
    log = env.tmp / "check.log"
    off = _slot_ctx(env, 1, command)
    assert job_runner._run_command(off, log)[1] == []
    assert log.read_text() == "None 5\n"
    ctx = _slot_ctx(env, 1, command, heavy_commands=("vitest",))
    holder = None
    if inherited:
        monkeypatch.setenv("TASKWATCH_SLOT_HELD", "1")
        holder = _hold_slot(ctx)

        # Fail rather than hanging the test if the nested check tries to re-acquire.
        def unexpected(ctx):
            pytest.fail("nested check attempted to acquire a second slot")

        monkeypatch.setattr(job_runner, "_acquire_slot", unexpected)
    try:
        assert job_runner._run_command(ctx, log)[1] == []
        assert log.read_text() == "1 2\n"
    finally:
        if holder is not None:
            _kill(holder)


def test_a_slot_wait_longer_than_the_stall_limit_is_not_a_stall(env):
    env.seed({})
    env.put("work")
    ctx = _slot_ctx(env, 1, stall_seconds=3)
    before = ctx.job.evidence_at
    fd = []
    holder = _hold_slot(ctx)
    thread = threading.Thread(target=lambda: fd.append(job_runner._acquire_slot(ctx)))
    try:
        thread.start()
        beats = []
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and len(beats) < 2:
            seen = env.get().evidence_at
            if seen != before and (not beats or seen != beats[-1]):
                beats.append(seen)
            time.sleep(0.05)
        assert len(beats) >= 2, "the wait refreshed the evidence at most once"
        service = _ActiveUnit()
        scan_jobs(
            env.jobs,
            replace(env.config, check_slots=1, stall_seconds=3),
            now=time.time() + 2.5,
            boot_id="boot-a",
            service=service,
        )
        assert env.get().stall_suspected is False and service.stopped == []
    finally:
        _kill(holder)
        thread.join(10)
        for handle in fd:
            job_runner._release_slot(handle)
    assert len(fd) == 1 and fd[0] is not None


@pytest.mark.parametrize(
    "change", [{"stage": "cancelled"}, {"attempt": 2}], ids=["cancelled", "replaced"]
)
def test_a_stale_wait_never_runs_the_check(env, tmp_path, change):
    env.seed({})
    env.put("work")
    marker = tmp_path / "ran.txt"
    command = [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ran')"]
    # A long stall limit means no beat can notice this: the slot frees and the old wait must
    # still refuse to run the command it queued.
    ctx = _slot_ctx(env, 1, command, stall_seconds=600)
    outcome = []

    def run() -> None:
        try:
            outcome.append(job_runner._run_command(ctx, tmp_path / "check.log"))
        except job_runner.StaleAttempt as exc:
            outcome.append(exc)

    holder = _hold_slot(ctx)
    thread = threading.Thread(target=run)
    try:
        thread.start()
        env.jobs.save(replace(env.get(), **change), 3000.0)
        _kill(holder)
        thread.join(10)
    finally:
        _kill(holder)
        thread.join(10)
    assert len(outcome) == 1 and isinstance(outcome[0], job_runner.StaleAttempt)
    assert not marker.exists()


class _ActiveUnit:
    """The service of a running unit. Stopping it is a stall, which this test rules out."""

    def __init__(self) -> None:
        self.stopped: list[str] = []

    def status(self, unit: str) -> str:
        return "active"

    def stop(self, unit: str) -> bool:
        self.stopped.append(unit)
        return True


def test_no_check_slots_leaves_the_host_unlimited(env):
    assert job_runner._acquire_slot(_slot_ctx(env, None)) is None
    assert not (env.jobs.state.dir / "check-slots").exists()


def short_prompt_wait(monkeypatch) -> None:
    """Expire only the prompt wait: a short rpc_timeout would also time the peer's start."""
    prompt = RpcClient.prompt_and_wait
    monkeypatch.setattr(
        RpcClient, "prompt_and_wait", lambda client, message, _: prompt(client, message, 1)
    )


def test_prompt_result_alone_is_not_acceptance(env, monkeypatch):
    env.config = replace(env.config, rpc_timeout=60)
    short_prompt_wait(monkeypatch)
    env.scenario([work_turn(no_settle=True)])
    assert env.run("work") == 1
    job = env.get()
    assert job.stage == "work" and "timed out" in job.error and job.ended_at == 0
    assert len(env.prompts()) == 1
    env.scenario([work_turn(no_agent_start=True)])
    assert env.run("work") == 1
    assert "agent_start" in env.get().error


def test_dead_process_leaves_stage_and_resume_opens_same_session(env):
    env.scenario([{"die_after_content": True}, work_turn()])
    assert env.run("work") == 1
    job = env.get()
    assert job.stage == "work" and "exited" in job.error and job.session_path
    assert env.run("work", session_dir=job.session_dir) == 0
    assert env.get().stage == "check"
    opens = [x for x in env.log() if x.get("type") == "open_session"]
    assert opens[0]["sessionDir"] == opens[1]["sessionDir"]
    assert "interrupted" in env.prompts()[1] and "interrupted" not in env.prompts()[0]
    assert len(Path(job.session_path).read_text().splitlines()) == 2
    assert [x["resumed"] for x in env.get().events if x["type"] == "session_open"] == [
        False,
        True,
    ]


def test_empty_session_is_not_resumed(env):
    env.scenario([{"die": True}, work_turn()])
    assert env.run("work") == 1
    job = env.get()
    assert Path(job.session_path).stat().st_size == 0
    assert env.run("work", session_dir=job.session_dir) == 0
    assert [x["resumed"] for x in env.get().events if x["type"] == "session_open"] == [
        False,
        False,
    ]
    assert all("interrupted" not in p for p in env.prompts())


def test_cancelled_attempt_exits_promptly_and_writes_nothing(env, monkeypatch):
    monkeypatch.setattr(job_runner, "WATCH_EVERY", 0.1)
    env.config = JobConfig(omp_command=env.config.omp_command, rpc_timeout=30)
    env.scenario([work_turn(sleep=6)])
    env.put("work")
    result = []
    started = time.monotonic()
    thread = threading.Thread(
        target=lambda: result.append(run_job(env.jobs, env.config, env.job.id, env.attempt))
    )
    thread.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not (env.state / "log.jsonl").exists():
        time.sleep(0.05)
    time.sleep(0.5)
    with env.jobs.state.lock():
        env.jobs.save(replace(env.get(), stage="cancelled"), 3000.0)
    thread.join(5)
    assert result == [2] and time.monotonic() - started < 5
    job = env.get()
    assert job.stage == "cancelled" and "step_exit" not in [e["type"] for e in job.events]


# --- review ---------------------------------------------------------------------------------


@pytest.mark.parametrize("separate_review", [False, True])
def test_review_command_keeps_work_and_fix_on_the_work_command(env, separate_review):
    work_command = (*env.config.omp_command, "--executor", "worker")
    review_command = (*env.config.omp_command, "--executor", "reviewer")
    env.config = replace(
        env.config,
        omp_command=work_command,
        review_command=review_command if separate_review else None,
    )
    env.scenario([work_turn(), {"reply": f"{FAIL}\nP1: revise"}, work_turn()])
    assert env.run("work") == 0
    assert env.run("check") == 0
    assert env.run("review") == 0
    assert env.get().stage == "fix"
    assert env.run("fix") == 0
    assert env.get().stage == "check"
    argv = [entry["argv"] for entry in env.log() if "argv" in entry]
    worker = ["--executor", "worker", "--mode", "rpc", "--no-ui"]
    reviewer = ["--executor", "reviewer", "--mode", "rpc", "--no-ui"]
    assert argv == [worker, reviewer if separate_review else worker, worker]


def test_a_failed_review_routes_to_fix_and_a_failed_fix_is_not_a_review(env):
    env.scenario([{"reply": f"{FAIL}\nP1: wrong"}, {"die": True}])
    env.to_review()
    assert env.run("review") == 0
    job = env.get()
    assert (job.stage, job.reviews_used, job.review_inflight) == ("fix", 1, 0)
    assert job.ended_at > 0
    assert not job.reviews[-1]["ok"] and "P1: wrong" in job.reviews[-1]["body"]
    assert env.run("fix") == 1
    job = env.get()
    assert (job.stage, job.reviews_used, job.recoveries) == ("fix", 1, 0)
    assert "P1: wrong" in env.prompts()[-1]


@pytest.mark.parametrize("completed_fix", [False, True])
def test_fix_prompt_keeps_only_review_findings_not_followed_by_a_fix(env, completed_fix):
    finding = "The output must retain the original heading."
    reply = (
        f"{FAIL}\n\n### F1\n"
        '{"finding":"F1","severity":"P1","category":"behavior","rule":"other",'
        f'"location":"out.txt:1","summary":"{finding}"}}\n'
    )
    env.scenario([{"reply": reply}, *([work_turn()] if completed_fix else []), work_turn()])
    env.to_review()
    assert env.run("review") == 0
    assert env.get().stage == "fix" and env.get().reviews[-1]["findings"]
    if completed_fix:
        assert env.run("fix") == 0
        assert finding in env.prompts()[-1]
    env.seed({"out.txt": "invalid\n"})
    assert env.run("check") == 0 and env.get().stage == "fix"
    assert env.run("fix") == 0
    prompt = env.prompts()[-1]
    check_log = env.get().checks[-1]["log"]
    assert "The deterministic check failed." in prompt and f"Full output: {check_log}" in prompt
    if completed_fix:
        assert finding not in prompt
    else:
        assert prompt.index(finding) < prompt.index("The deterministic check failed.")


def test_fix_prompt_keeps_newer_failed_review_without_structured_findings(env):
    first_problem = "Keep the original heading."
    second_problem = "Retain the footer as well."
    first_reply = (
        f"{FAIL}\n{first_problem}\n\n### F1\n"
        '{"finding":"F1","severity":"P1","category":"behavior","rule":"other",'
        '"location":"out.txt:1"}\n'
    )
    env.scenario(
        [{"reply": first_reply}, work_turn(), {"reply": f"{FAIL}\n{second_problem}"}, work_turn()]
    )
    env.to_review()
    assert env.run("review") == 0 and env.get().stage == "fix"
    assert env.run("fix") == 0 and first_problem in env.prompts()[-1]
    (env.folder() / "findings.json").write_text(
        '[{"id":"r1.F1","status":"not_fixed","reason":"Revisit during review."}]\n',
        encoding="utf-8",
    )
    assert env.run("check") == 0 and env.get().stage == "review"
    assert env.run("review") == 0 and env.get().stage == "fix"
    assert env.run("fix") == 0
    prompt = env.prompts()[-1]
    assert second_problem in prompt
    assert first_problem not in prompt


def test_fix_without_open_failure_uses_the_existing_fallback(env):
    env.to_review()  # A passing check is not a failure.
    env.scenario([work_turn()])
    assert env.run("fix") == 0
    assert "No failure is recorded. Re-verify the result against the spec." in env.prompts()[-1]


@pytest.mark.parametrize("completed_fix", [False, True])
def test_amend_keeps_only_ci_failures_not_followed_by_a_fix(env, completed_fix):
    failure = "Required context failed: unit tests"
    events = [{"type": "ci_fix", "at": 1000.0, "message": failure}]
    if completed_fix:
        events.append({"type": "step_exit", "stage": "fix", "at": 1100.0, "code": 0})
    env.put("fix", events=tuple(events))
    job = env.jobs.amend(env.job.id, amend_files(env.tmp), "adjust the plan", 3000.0)
    ctx = job_runner.Ctx(env.jobs, env.config, job, env.folder(), env.tmp / "ws")
    prompt = job_runner._agent_message(ctx, False)
    note = "The approved plan was amended (listed above)"
    assert note in prompt
    if completed_fix:
        assert failure not in prompt
    else:
        assert prompt.index(note) < prompt.index(failure)


def test_amend_keeps_the_open_review_failure(env):
    env.scenario([{"reply": f"{FAIL}\nKeep the original heading."}, work_turn()])
    env.to_review()
    assert env.run("review") == 0
    env.jobs.amend(env.job.id, amend_files(env.tmp), "adjust the plan")
    assert env.run("fix") == 0
    prompt = env.prompts()[-1]
    assert prompt.index("The approved plan was amended (listed above)") < prompt.index(
        "Keep the original heading."
    )


@pytest.mark.parametrize("cap", [1, 2, 3])
def test_the_last_permitted_failed_review_starts_no_fix(env, cap):
    env.scenario([{"reply": f"{FAIL}\nstill wrong"}])
    env.to_review()
    assert env.run("review", reviews_used=cap, max_reviews=cap) == 0
    job = env.get()
    assert (job.stage, job.wait_reason, job.resume_stage) == (
        "user_wait",
        "review_exhausted",
        "fix",
    )
    assert job.reviews_used == cap
    assert len(env.prompts()) == 1


def test_incomplete_review_output_cannot_pass_and_retries_the_review_not_a_fix(env):
    env.scenario([{"reply": "looks fine to me"}] * 2)
    env.to_review()
    assert env.run("review") == 0
    job = env.get()
    assert (job.stage, job.resume_stage, job.reviews_used) == ("review", "review", 1)
    assert "exactly one verdict line" in job.error
    assert len(env.prompts()) == 2  # the review prompt and one follow-up, then the round fails


def test_a_malformed_verdict_is_fixed_in_the_same_session(env):
    env.scenario([{"reply": "looks fine to me"}, {"reply": f"{PASS}\nNo findings."}])
    env.to_review()
    assert env.run("review") == 0
    job = env.get()
    assert (job.stage, job.reviews_used, len(job.reviews)) == ("deliver_pending", 1, 1)
    assert job.reviews[-1]["ok"] and "No findings." in job.reviews[-1]["body"]
    first, follow_up = env.prompts()
    assert "independent reviewer" in first
    assert "exactly one verdict line" in follow_up and '"verdict": "PASS" or "FAIL"' in follow_up


def test_a_reply_without_reviewer_is_accepted_and_the_runner_names_it(env):
    reply = json.dumps({"verdict": "PASS", "blocking": False, "checked": "x", "not_checked": "y"})
    env.scenario([{"reply": reply}])
    env.to_review()
    assert env.run("review") == 0
    record = env.get().reviews[-1]
    assert record["ok"] and record["reviewer"] == Path(sys.executable).name
    assert len(env.prompts()) == 1


def test_the_reviewer_name_is_the_module_when_python_skips_the_current_folder(env):
    env.config = replace(
        env.config, review_command=("python3", "-P", "-m", "taskwatch.reviewer_launch")
    )
    env.put("review")
    assert job_runner._reviewer_name(_slot_ctx(env, 1)) == "taskwatch.reviewer_launch"


def test_a_guided_command_does_not_import_the_package_of_the_worktree(env, tmp_path):
    marker = tmp_path / "marker"
    add_hijacking_package(tmp_path / "hijack", marker)
    command = job_runner._cli_command(_slot_ctx(env, 1), "show")
    proc = subprocess.run(
        shlex.split(command), cwd=tmp_path / "hijack", capture_output=True, text=True, check=False
    )
    assert not marker.exists()
    assert proc.returncode == 0, proc.stderr


def test_result_changed_during_review_rejects_pass_and_returns_through_check(env):
    env.scenario([{"writes": {"out.txt": "ok\nchanged\n"}, "reply": PASS}])
    env.to_review()
    assert env.run("review") == 0
    job = env.get()
    assert (job.stage, job.reviews_used, job.review_inflight) == ("check", 1, 0)
    assert not job.reviews[-1]["ok"] and job.reviews[-1]["stale"]
    assert "changed during the review" in job.error


@pytest.mark.parametrize("case", ["log", "checklist", "review_input"])
def test_review_pass_needs_its_evidence_to_still_hold(env, case):
    env.to_review()
    job = env.get()
    writes = {}
    if case == "log":
        Path(job.checks[-1]["log"]).write_text("MODEL CLAIM: PASS\n", encoding="utf-8")
    elif case == "checklist":
        (env.folder() / "checklist.json").unlink()
    else:
        writes[job.inputs["review"][0]] = "CHANGED REVIEW CRITERIA"
    env.scenario([{"reply": PASS, "writes": writes}])
    assert env.run("review") == (1 if case == "review_input" else 0)
    current = env.get()
    assert current.reviews == ()
    if case == "review_input":
        assert (current.stage, current.wait_reason) == ("user_wait", "inputs_invalid")
    else:
        assert current.stage == "check" and current.fingerprint == ""
        assert "review_stale" in [e["type"] for e in current.events]


def test_result_changed_before_review_goes_back_to_check(env):
    env.to_review()
    (env.folder() / "work" / "out.txt").write_text("ok\nlater\n", encoding="utf-8")
    assert env.run("review") == 0
    job = env.get()
    assert (job.stage, job.fingerprint) == ("check", "")
    assert not (env.state / "log.jsonl").exists()


# --- settlement and transport ---------------------------------------------------------------


def test_nonzero_exit_or_persistence_notice_fails_a_settled_step(env):
    env.scenario([work_turn()], exit_code=1)
    assert env.run("work") == 1
    job = env.get()
    assert job.stage == "work" and "exited with code 1" in job.error
    env.scenario([work_turn(notice=True)])
    assert env.run("work") == 1
    assert "session-persistence" in env.get().error


def test_startup_tool_diagnostic_is_recorded_without_rate_wait(env):
    peer = (
        "import sys; "
        "print('Unknown tool: ast_grep. Valid tools: read, task', file=sys.stderr); "
        "sys.exit(7)"
    )
    env.config = replace(env.config, omp_command=(sys.executable, "-c", peer))
    assert env.run("work") == 1
    job = env.get()
    assert "ast_grep" in job.error and "read, task" in job.error
    assert "7" in job.error and job.retry_not_before == 0
    assert job.stage == "work" and not job.wait_reason


def test_oversize_frame_is_rejected(env):
    env.scenario([work_turn(oversize=True)])
    assert env.run("work") == 1
    assert "frame limit" in env.get().error


def test_check_judges_files_after_the_command_and_kills_strays(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    stray = env.folder() / "work" / "stray.txt"
    script = (
        "import os, subprocess, sys\n"
        f"os.remove({str(env.folder() / 'checklist.json')!r})\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(1.5);"
        ' open("stray.txt", "w").write("x")\'])\n'
    )
    env.seed(GOOD_FILES)
    with env.jobs.state.lock():
        env.jobs.save(replace(env.get(), check_command=(sys.executable, "-c", script)), 1500.0)
    assert env.run("check") == 0
    job = env.get()
    assert job.stage == "fix" and "checklist is missing" in job.error
    time.sleep(2.2)
    assert not stray.exists()


def test_pending_async_work_is_not_accepted(env, monkeypatch):
    env.config = replace(env.config, rpc_timeout=60)
    short_prompt_wait(monkeypatch)
    env.scenario([work_turn(pending_async=True)])
    assert env.run("work") == 1
    job = env.get()
    assert job.stage == "work" and "timed out" in job.error
    assert len(env.prompts()) == 1


def test_pending_async_review_is_not_accepted(env, monkeypatch):
    env.scenario([{"reply": PASS, "pending_async": True}])
    env.to_review()
    env.config = replace(env.config, rpc_timeout=60)
    short_prompt_wait(monkeypatch)
    assert env.run("review") == 1
    job = env.get()
    assert job.stage == "review" and job.reviews == () and "timed out" in job.error
    assert len(env.prompts()) == 1


@pytest.mark.parametrize(
    "notes", [(), ("Keep the existing output.\nIts format is public.", "Defer the rename.")]
)
def test_rereview_sees_prior_findings_original_request_and_owner_notes(env, notes):
    env.scenario(
        [
            {"reply": f"{FAIL}\nP1: old finding"},
            work_turn(),
            {"reply": f"{PASS}\nok"},
        ]
    )
    env.to_review()
    assert env.run("review") == 0 and env.get().stage == "fix"
    for note in notes:
        env.put("user_wait", resume_stage="fix")
        args = ["--root", str(env.tmp / "root"), "resume", env.job.id, "--reason", note]
        assert cli_main(args) == 0
    assert env.run("fix") == 0 and env.run("check") == 0
    assert env.run("review") == 0
    prompt = env.prompts()[-1]
    assert "re-review round 2" in prompt and "P1: old finding" in prompt
    assert "ORIGINAL PROMPT TEXT" in prompt and env.get().stage == "deliver_pending"
    heading = "Owner notes (resume messages, in order)"
    expected = (
        f"{heading}\n- Keep the existing output.\n  Its format is public.\n- Defer the rename."
    )
    for message in env.prompts()[1:]:
        if notes:
            assert expected in message
        else:
            assert heading not in message


def test_owner_notes_budget_keeps_newest_text_first(env):
    reason = "Keep the rename." + " " * 1484 + " Only if compatibility tests pass."
    reasons = ("older excluded", "a" * 1600, "é" * 1500, "c" * 1500, "d" * 1400, reason)
    events = tuple({"type": "resume", "reason": reason} for reason in reasons)
    job = replace(env.job, events=(*events, {"type": "approve", "reason": "not a resume"}))
    verify = (
        "- [Truncated: verify the original resume reason in the job's saved events "
        "before applying this as an owner decision.] "
    )
    assert job_runner._owner_notes(job)[2:] == [
        verify + "a" * 100,
        "- " + "é" * 1500,
        "- " + "c" * 1500,
        "- " + "d" * 1400,
        verify + "Keep the rename.",
    ]


def test_async_followup_failure_after_prompt_result_fails_the_step(env):
    env.scenario([work_turn(followup_error="error")])
    assert env.run("work") == 1
    job = env.get()
    assert job.stage == "work" and "stopReason error" in job.error


def test_failed_check_after_review_uses_recoveries_not_reviews(env):
    env.seed({**GOOD_FILES, "out.txt": "bad\n"})
    assert env.run("check", reviews_used=1) == 0
    job = env.get()
    assert (job.stage, job.reviews_used, job.recoveries) == ("fix", 1, 1)
    assert env.run("check", recoveries=3) == 0
    job = env.get()
    assert (job.stage, job.wait_reason, job.reviews_used) == ("user_wait", "check_failed", 1)


def test_a_passing_check_resets_recoveries_and_leaves_the_review_cycle(env):
    env.seed(GOOD_FILES)
    assert env.run("check", reviews_used=2, review_cycle_start=0, recoveries=2) == 0
    job = env.get()
    assert (job.stage, job.recoveries, job.reviews_used, job.review_cycle_start) == (
        "review",
        0,
        2,
        0,
    )


def test_the_check_budget_counts_passes_and_stops_a_failing_run(env):
    with env.jobs.state.lock():
        env.jobs.save(replace(env.get(), max_checks=2), 1500.0)
    env.seed(GOOD_FILES)
    assert env.run("check") == 0  # a pass does not reset the budget
    assert env.get().stage == "review"
    (env.folder() / "work" / "out.txt").write_text("bad\n", encoding="utf-8")
    assert env.run("check") == 0
    job = env.get()
    assert (job.stage, job.wait_reason) == ("user_wait", "check_budget_exhausted")
    assert job.resume_stage == "fix" and len(job.checks) == 2
    assert "exited 1" in job.error and "2 of 2 checks used in this cycle" in job.error


def test_a_check_budget_stop_on_a_pass_resumes_to_review_with_a_new_budget(env):
    with env.jobs.state.lock():
        env.jobs.save(replace(env.get(), max_checks=2), 1500.0)
    env.seed({**GOOD_FILES, "out.txt": "bad\n"})
    assert env.run("check") == 0
    assert env.get().stage == "fix"
    (env.folder() / "work" / "out.txt").write_text("ok\n", encoding="utf-8")
    assert env.run("check") == 0
    job = env.get()
    assert (job.stage, job.wait_reason) == ("user_wait", "check_budget_exhausted")
    assert job.resume_stage == "review" and "2 of 2 checks used" in job.error
    assert cli_main(["--root", str(env.tmp / "root"), "resume", job.id, "--reason", "owner"]) == 0
    resumed = env.get()
    assert (resumed.stage, resumed.check_cycle_start, resumed.recoveries, resumed.error) == (
        "queued",
        len(job.checks),
        0,
        "",
    )
    assert env.run("check") == 0
    assert env.get().stage == "review"


def test_whole_review_text_survives_chunked_frames(env):
    body = f"{PASS}\n" + "finding line\n" * 100
    env.scenario([{"reply": body}], chunk_at=500)
    env.to_review()
    assert env.run("review") == 0
    review = env.get().reviews[-1]
    assert review["ok"] and review["body"] == body


# --- code jobs ------------------------------------------------------------------------------


def test_code_job_uses_worktree_and_committed_fingerprint(tmp_path, monkeypatch):
    repo = make_repo(tmp_path, "repo")
    env = Env(tmp_path, monkeypatch, review="code", target=repo)
    env.scenario([work_turn(run=[["git", "add", "-A"], [*GIT, "commit", "-m", "work"]])])
    assert env.run("work") == 0
    worktree = env.folder() / "worktree"
    assert env.get().workspace == str(worktree) and (worktree / ".git").exists()
    assert env.run("check") == 0
    job = env.get()
    assert job.stage == "review" and job.fingerprint == head_sha(worktree)
    assert (env.folder() / "review-docs" / "agent-taskwatch" / "review" / "code.md").is_file()
    (worktree / "out.txt").write_text("ok\nmore\n", encoding="utf-8")
    assert env.run("check") == 0
    job = env.get()
    assert job.stage == "fix" and "uncommitted" in job.error
    subprocess.run(["git", "-C", str(repo), "worktree", "list"], check=True, capture_output=True)


def test_code_job_check_reuses_the_agents_run_on_the_committed_result(tmp_path, monkeypatch):
    repo = make_repo(tmp_path, "repo")
    env = Env(tmp_path, monkeypatch, review="code", target=repo)
    counter = tmp_path / "runs.txt"
    _counting_check(env, counter)
    env.scenario([work_turn(run=[["git", "add", "-A"], [*GIT, "commit", "-m", "work"]])])
    assert env.run("work") == 0
    problems = job_runner.shape_problems(env.jobs, env.config, env.get(), run_command=True)
    assert problems == [] and counter.read_text() == "x"
    assert env.run("check") == 0
    job = env.get()
    assert job.stage == "review" and counter.read_text() == "x"
    assert job.checks[-1]["reused_precheck"] is True


def test_code_review_message_states_the_check_that_ran(tmp_path, monkeypatch):
    repo = make_repo(tmp_path, "repo")
    env = Env(tmp_path, monkeypatch, review="code", target=repo)
    env.scenario(
        [
            work_turn(run=[["git", "add", "-A"], [*GIT, "commit", "-m", "work"]]),
            {"reply": f"{CODE_PASS}\nNo findings."},
        ]
    )
    assert env.run("work") == 0
    assert env.run("check") == 0
    assert env.run("review") == 0
    message = env.prompts()[1]
    record = env.get().checks[-1]
    assert f"Check command: {shlex.join(env.get().check_command)}" in message
    assert f"Check record: exit status {record['exit_code']}, log {record['log']}" in message
    assert "check older than that fingerprint is not evidence" in message
    assert "Rule K-11 says when" in message
    assert "full suite" not in message


def test_review_message_for_a_true_check_names_that_command(env):
    job = replace(
        env.get(),
        review="code",
        check_command=("true",),
        fingerprint="a" * 40,
        checks=({"seq": 1, "exit_code": 0, "log": "/evidence/check-1.log"},),
    )
    ctx = job_runner.Ctx(env.jobs, env.config, job, env.folder(), env.folder() / "work")
    message = "\n".join(job_runner._subject_lines(ctx))
    assert "Check command: true" in message
    assert "Check record: exit status 0, log /evidence/check-1.log" in message
    assert "full suite" not in message


def test_stale_attempt_cannot_create_worktree_before_base_intent_is_saved(tmp_path, monkeypatch):
    repo = make_repo(tmp_path, "repo")
    env = Env(tmp_path, monkeypatch, review="code", target=repo)
    stale = replace(env.get(), stage="work", attempt=1)
    current = replace(stale, attempt=2)
    env.jobs.save(current, 2000)
    with pytest.raises(job_runner.StaleAttempt):
        job_runner._workspace(
            stale, env.jobs.folder(stale), env.config, job_runner.job_environment({}), env.jobs
        )
    assert not (env.jobs.folder(stale) / "worktree").exists()
    assert env.get().base == ""
    assert env.get().workspace_state == ""


def test_missing_input_hash_match_stops_job(env):
    Path(next(iter(env.get().input_hashes))).write_text("tampered", encoding="utf-8")
    assert env.run("work") == 1
    job = env.get()
    assert (job.stage, job.wait_reason) == ("user_wait", "inputs_invalid")
    assert not (env.state / "log.jsonl").exists()


def test_changed_review_profile_stops_job(env):
    env.scenario([work_turn()])
    assert env.run("work") == 0
    profile = env.folder() / "review-docs" / "agent-taskwatch" / "review" / "common.md"
    profile.write_text(profile.read_text() + "\nedited\n", encoding="utf-8")
    assert env.run("check") == 1
    job = env.get()
    assert (job.stage, job.wait_reason) == ("user_wait", "inputs_invalid")


def test_a_guide_link_without_a_target_stops_before_the_review(env):
    env.scenario([work_turn()])
    assert env.run("work") == 0
    guide = env.folder() / "review-docs" / "agent-taskwatch" / "review" / "common.md"
    broken = guide.read_text(encoding="utf-8") + "\n[gone](../gone.md)\n"
    guide.write_text(broken, encoding="utf-8")
    assert env.run("check") == 1
    job = env.get()
    assert (job.stage, job.wait_reason) == ("user_wait", "inputs_invalid")
    assert "../gone.md" in job.error


def test_a_broken_copy_does_not_spend_its_review(env):
    env.scenario([work_turn()])
    env.to_review()
    guide = env.folder() / "review-docs" / "agent-taskwatch" / "review" / "common.md"
    broken = guide.read_text(encoding="utf-8") + "\n[gone](../gone.md)\n"
    guide.write_text(broken, encoding="utf-8")
    assert env.run("review") == 1
    job = env.get()
    assert (job.stage, job.wait_reason) == ("user_wait", "inputs_invalid")
    assert (job.reviews_used, job.review_inflight) == (0, 0)


def test_the_copied_documents_are_in_the_recorded_hashes(env):
    env.scenario([work_turn()])
    assert env.run("work") == 0
    hashes = env.get().guideline_hashes
    assert any(path.endswith("agent-taskwatch/checks.md") for path in hashes)
    assert len(hashes) > len(review_docs.profile_names("source"))


def test_the_basis_covers_the_copied_documents(env):
    env.scenario([work_turn()])
    assert env.run("work") == 0
    job = env.get()
    before = job_runner._basis(job, env.folder())
    linked = env.folder() / "review-docs" / "agent-taskwatch" / "checks.md"
    linked.write_text(linked.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    assert job_runner._basis(job, env.folder()) != before


def test_a_changed_copied_document_stops_before_the_review(env):
    env.scenario([work_turn()])
    env.to_review()
    linked = env.folder() / "review-docs" / "agent-taskwatch" / "checks.md"
    linked.write_text(linked.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    assert env.run("review") == 1
    job = env.get()
    assert (job.stage, job.wait_reason) == ("user_wait", "inputs_invalid")
    assert (job.reviews_used, job.review_inflight) == (0, 0)


def test_a_link_broken_during_the_review_keeps_the_round(env):
    script = (
        "from pathlib import Path; "
        "p = Path('../review-docs/agent-taskwatch/review/common.md'); "
        "p.write_text(p.read_text() + '\\n[gone](../gone.md)\\n')"
    )
    turn = {"reply": f"{PASS}\nNo findings.", "run": [[sys.executable, "-c", script]]}
    env.scenario([work_turn(), turn])
    assert env.run("work") == 0
    assert env.run("check") == 0
    assert env.run("review") == 0
    job = env.get()
    record = job.reviews[-1]
    assert (job.stage, job.reviews_used, job.review_inflight) == ("check", 1, 0)
    assert record["stale"] and not record["ok"]
    assert any("link does not resolve" in problem for problem in record["problems"])


def test_a_record_of_the_flat_guide_copy_keeps_its_text(env):
    env.scenario([work_turn()])
    assert env.run("work") == 0
    job = env.get()
    folder = env.folder()
    target = folder / "review-docs"
    guides = review_docs.guide_dir(target)
    legacy = {}
    for name in review_docs.profile_names("source"):
        flat = target / name
        flat.write_text((guides / name).read_text(encoding="utf-8"), encoding="utf-8")
        legacy[str(flat)] = job_runner._file_sha(flat)
    shutil.rmtree(target / review_docs.PACKAGE_DIR)
    env.jobs.save(replace(job, guideline_hashes=legacy), time.time())
    assert env.run("check") == 0
    current = env.get()
    assert current.stage == "review"
    assert (guides / "common.md").read_text(encoding="utf-8") == (target / "common.md").read_text(
        encoding="utf-8"
    )


def test_messages_list_each_predecessor_result_without_copying_it(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch, review="design")
    design = replace(env.get(), stage="done", fingerprint="fp-1", workspace=str(tmp_path / "ws"))
    env.jobs.save(design, 1500.0)
    code = env.jobs.submit(
        {
            "receipt_key": "k2",
            "approval_source": "msg-1",
            "approval_scope": "task-1",
            "prompt": "next",
            "review": "code",
            "target": design.target,
            "intent": design.intent,
            "spec": design.spec,
            "outputs": ["out.txt"],
            "check_command": CHECK,
            "checklist": "checklist.json",
            "progress": "PROGRESS.md",
            "predecessors": [design.id],
        },
        1600.0,
    )
    ctx = job_runner.Ctx(env.jobs, env.config, code, env.jobs.folder(code), tmp_path / "ws2")
    for text in (
        job_runner._agent_message(ctx, False),
        job_runner._review_message(ctx, (), False, tmp_path / "rr"),
    ):
        assert f"- {design.id} (design), stage done" in text
        assert f"output: {tmp_path / 'ws' / 'out.txt'}" in text
        assert "result fingerprint: fp-1" in text
        assert f"brief: {env.folder() / 'brief.md'}" in text
    plain = job_runner._agent_message(
        job_runner.Ctx(env.jobs, env.config, env.get(), env.folder(), tmp_path / "ws"), False
    )
    assert "Predecessor results" not in plain


def test_design_messages_name_defaults_file_and_short_hash(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch, review="design")
    ctx = job_runner.Ctx(env.jobs, env.config, env.get(), env.folder(), tmp_path / "ws")
    expected_path = env.jobs.state.root / "taskwatch" / "defaults.json"
    for text in (
        job_runner._agent_message(ctx, False),
        job_runner._review_message(ctx, (), False, tmp_path / "rr"),
    ):
        assert f"Owner defaults: {expected_path} (absent)" in text
    payload = b'{"version":1,"defaults":[]}\n'
    expected_path.write_bytes(payload)
    short = hashlib.sha256(payload).hexdigest()[:12]
    for text in (
        job_runner._agent_message(ctx, False),
        job_runner._review_message(ctx, (), False, tmp_path / "rr"),
    ):
        assert f"Owner defaults: {expected_path} (sha256 {short})" in text


# --- the launch selects the model ------------------------------------------------------------

QUOTA = {
    "status": "failed",
    "error": {"message": "429 usage limit reached retry-after-ms=1000"},
}


def set_roles(env, **roles: str) -> None:
    """What each role means for the next launch; the fake omp reads this file when it starts."""
    env.state.mkdir(parents=True, exist_ok=True)
    (env.state / "roles.json").write_text(json.dumps(roles), encoding="utf-8")


def on_model(env, *selection: str) -> None:
    env.config = replace(env.config, omp_command=(*env.config.omp_command, *selection))


def launches(env) -> list[list[dict]]:
    """The commands each fake process received, in order, one list per launch."""
    runs: list[list[dict]] = []
    for entry in env.log():
        if "argv" in entry:
            runs.append([])
        else:
            runs[-1].append(entry)
    return runs


def lines(path: str) -> list[dict]:
    return [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines()]


def test_first_open_binds_the_startup_model_before_the_prompt(env):
    env.scenario([work_turn()])
    assert env.run("work") == 0
    (run,) = launches(env)
    kinds = [entry["type"] for entry in run]
    assert kinds[:5] == ["negotiate_protocol", "get_state", "open_session", "get_state", "prompt"]
    opened = run[2]
    assert (opened["provider"], opened["modelId"]) == ("synthetic", "default")
    assert opened["sessionDir"] == str(env.folder() / "sessions" / "work")
    assert lines(env.get().session_path)[0]["model"] == "synthetic/default"


def test_resume_after_a_quota_failure_uses_the_new_launch_model_and_keeps_the_conversation(env):
    set_roles(env, **{"@task": "alpha/one"})
    on_model(env, "--model", "@task")
    env.scenario([QUOTA, work_turn()])
    assert env.run("work") == 1
    failed = env.get()
    assert failed.stage == "work" and "429" in failed.error
    before = Path(failed.session_path).read_bytes()
    assert lines(failed.session_path)[0]["model"] == "alpha/one"

    set_roles(env, **{"@task": "beta/two"})  # the configured role order changed
    assert env.run("work", session_dir=failed.session_dir) == 0
    job = env.get()
    assert job.stage == "check" and job.session_path == failed.session_path
    first, second = launches(env)
    assert [(e["provider"], e["modelId"]) for e in (first[2], second[2])] == [
        ("alpha", "one"),
        ("beta", "two"),
    ]
    assert [e["type"] for e in second][:5] == [
        "negotiate_protocol",
        "get_state",
        "open_session",
        "get_state",
        "prompt",
    ]
    after = Path(job.session_path).read_bytes()
    assert after.startswith(before)  # the same file, earlier messages untouched
    served = lines(job.session_path)
    assert served[0]["prompt"] == env.prompts()[0] and served[0]["model"] == "alpha/one"
    assert served[1] == {"model_change": "beta/two"}
    assert served[2]["prompt"] == env.prompts()[1] and served[2]["model"] == "beta/two"
    assert "interrupted" in env.prompts()[1]
    assert [x["resumed"] for x in job.events if x["type"] == "session_open"] == [False, True]


def test_a_resume_that_keeps_the_same_launch_model_adds_no_model_change(env):
    on_model(env, "--model", "gamma/three")
    env.scenario([{"die_after_content": True}, work_turn()])
    assert env.run("work") == 1
    assert env.run("work") == 0
    served = lines(env.get().session_path)
    assert [x.get("model") for x in served] == ["gamma/three", "gamma/three"]
    assert all("model_change" not in x for x in served)


def test_an_explicit_model_command_is_bound_as_given(env):
    set_roles(env, **{"@task": "alpha/one"})
    on_model(env, "--model", "delta/four")
    env.scenario([work_turn()])
    assert env.run("work") == 0
    opened = launches(env)[0][2]
    assert (opened["provider"], opened["modelId"]) == ("delta", "four")


def test_a_wrapper_command_reports_the_model_it_launched_with(env, tmp_path):
    set_roles(env, **{"@task": "alpha/one"})
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text(
        "import os, sys\n"
        f"os.execv(sys.executable, [sys.executable, {str(FAKE)!r}, '--model', '@task',"
        " *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    env.config = replace(env.config, omp_command=(sys.executable, str(wrapper)))
    env.scenario([work_turn()])
    assert env.run("work") == 0
    assert launches(env)[0][2]["modelId"] == "one"
    assert env.log()[0]["argv"] == ["--model", "@task", "--mode", "rpc", "--no-ui"]


def test_work_fix_and_review_each_bind_their_own_launch_model(env):
    set_roles(env, **{"@task": "alpha/one", "@slow": "beta/two"})
    on_model(env, "--model", "@task")
    reviewer = (*env.config.omp_command[:-2], "--model", "@slow")
    env.config = replace(env.config, review_command=reviewer)
    env.scenario([work_turn(), {"reply": f"{FAIL}\nP1: revise"}, work_turn()])
    assert env.run("work") == 0
    assert env.run("check") == 0
    assert env.run("review") == 0
    assert env.get().stage == "fix"
    set_roles(env, **{"@task": "gamma/three", "@slow": "beta/two"})
    assert env.run("fix") == 0
    runs = launches(env)
    assert [[e["type"] for e in run].index("open_session") for run in runs] == [2, 2, 2]
    for run in runs:
        kinds = [e["type"] for e in run]
        assert kinds.index("get_state") < kinds.index("open_session") < kinds.index("prompt")
    assert [(run[2]["provider"], run[2]["modelId"]) for run in runs] == [
        ("alpha", "one"),
        ("beta", "two"),
        ("gamma", "three"),
    ]
    work = lines(env.get().session_path)
    assert [x.get("model") or x.get("model_change") for x in work] == [
        "alpha/one",
        "gamma/three",
        "gamma/three",
    ]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (("omp",), ("omp", "--model", "@strong")),
        (("omp", "--model", "@task"), ("omp", "--model", "@strong")),
        (("omp", "--model", "@task", "--flag"), ("omp", "--model", "@strong", "--flag")),
        (("omp", "--model"), ("omp", "--model", "@strong")),
    ],
)
def test_a_job_role_sets_only_the_model_selector(command, expected):
    assert job_runner._role_command(command, "@strong") == expected


def role_env(tmp_path, monkeypatch, role="@strong", **extra):
    """A job whose host allows one role; its command is the fake omp."""
    host_config(tmp_path / "root", worker_roles=[role])
    return Env(tmp_path, monkeypatch, worker_role=role, **extra)


def test_a_job_worker_role_is_appended_without_a_model_flag(tmp_path, monkeypatch):
    env = role_env(tmp_path, monkeypatch)
    set_roles(env, **{"@strong": "alpha/strong"})
    env.scenario([work_turn()])
    assert env.run("work") == 0
    launch = next(e for e in env.get().events if e["type"] == "worker_launch")
    assert tuple(launch["command"]) == (sys.executable, str(FAKE), "--model", "@strong")
    opened = launches(env)[0][2]
    assert (opened["provider"], opened["modelId"]) == ("alpha", "strong")


def test_a_job_worker_role_replaces_an_existing_model_value(tmp_path, monkeypatch):
    env = role_env(tmp_path, monkeypatch)
    on_model(env, "--model", "@task")
    set_roles(env, **{"@task": "beta/task", "@strong": "alpha/strong"})
    env.scenario([work_turn()])
    assert env.run("work") == 0
    launch = next(e for e in env.get().events if e["type"] == "worker_launch")
    assert tuple(launch["command"]) == (sys.executable, str(FAKE), "--model", "@strong")
    opened = launches(env)[0][2]
    assert (opened["provider"], opened["modelId"]) == ("alpha", "strong")


def test_a_job_worker_role_leaves_the_review_command_unchanged(tmp_path, monkeypatch):
    env = role_env(tmp_path, monkeypatch)
    on_model(env, "--model", "@task")
    set_roles(env, **{"@task": "beta/task", "@strong": "alpha/strong"})
    env.scenario([work_turn(), {"reply": f"{PASS}\nNo findings."}])
    assert env.run("work") == 0
    assert env.run("check") == 0
    assert env.run("review") == 0
    review_argv = [entry["argv"] for entry in env.log() if "argv" in entry][-1]
    assert review_argv == ["--model", "@task", "--mode", "rpc", "--no-ui"]
    opened = launches(env)[1][2]
    assert (opened["provider"], opened["modelId"]) == ("beta", "task")


def test_a_new_attempt_keeps_the_worker_role_frozen_at_submit(tmp_path, monkeypatch):
    env = role_env(tmp_path, monkeypatch)
    set_roles(env, **{"@strong": "alpha/strong"})
    env.scenario([{"die_after_content": True}, work_turn()])
    assert env.run("work") == 1
    # The host may stop allowing the role; the record keeps the one the job was submitted with.
    path = tmp_path / "root" / "taskwatch" / "jobs-config.json"
    data = {**json.loads(path.read_text(encoding="utf-8")), "worker_roles": []}
    path.write_text(json.dumps(data), encoding="utf-8")
    assert env.run("work") == 0
    assert env.get().worker_role == "@strong"
    assert [entry["argv"] for entry in env.log() if "argv" in entry] == [
        ["--model", "@strong", "--mode", "rpc", "--no-ui"],
        ["--model", "@strong", "--mode", "rpc", "--no-ui"],
    ]
    assert [(run[2]["provider"], run[2]["modelId"]) for run in launches(env)] == [
        ("alpha", "strong"),
        ("alpha", "strong"),
    ]


@pytest.mark.parametrize(
    ("extra", "problem"),
    [
        ({"startup_state": "missing"}, "get_state reported no model"),
        ({"startup_state": "malformed"}, "get_state reported no model"),
        ({"open": "reject"}, "Model not found"),
        ({"open": "cancel"}, "cancelled"),
        ({"open": "hang"}, "timed out"),
        ({"open": "ignore"}, "bound alpha/one, not beta/two"),
    ],
)
def test_a_failed_model_binding_stops_before_any_prompt_and_keeps_the_transcript(
    env, monkeypatch, extra, problem
):
    env.config = replace(env.config, rpc_timeout=60)
    set_roles(env, **{"@task": "alpha/one"})
    on_model(env, "--model", "@task")
    env.scenario([QUOTA])
    assert env.run("work") == 1
    failed = env.get()
    before = Path(failed.session_path).read_bytes()
    events = [e["type"] for e in failed.events]

    set_roles(env, **{"@task": "beta/two"})
    env.scenario([work_turn()], **extra)
    if extra.get("open") == "hang":
        # Expire only the unanswered request, not the start of the process before it.
        open_session = RpcClient.open_session
        monkeypatch.setattr(
            RpcClient,
            "open_session",
            lambda client, path, _, **model: open_session(client, path, 1, **model),
        )
    assert env.run("work") == 1
    job = env.get()
    assert job.stage == "work" and problem in job.error
    if extra.get("open") == "hang":
        assert "open_session" in job.error
    if extra.get("open") == "reject":
        assert "open_session" in job.error and "provider and modelId" in job.error
    assert len(env.prompts()) == 1  # only the first attempt's prompt
    assert Path(failed.session_path).read_bytes() == before
    assert [e["type"] for e in job.events if e["type"] in {"step_exit", "session_open"}] == [
        e for e in events if e in {"step_exit", "session_open"}
    ]
    assert job.ended_at == 0


# --- terminal 429 ---------------------------------------------------------------------------


def limited(message: str) -> dict:
    return {"status": "error", "error": {"message": message}}


def test_a_429_with_a_deadline_keeps_the_saved_stage_and_spends_nothing(env):
    env.scenario([limited('429 {"type":"rate_limit_error"} retry-after-ms=60000')])
    before = time.time()
    assert env.run("work") == 1
    job = env.get()
    assert (job.stage, job.wait_reason, job.recoveries, job.reviews_used) == ("work", "", 0, 0)
    assert before + 60 <= job.retry_not_before <= time.time() + 60
    assert job.ended_at > 0 and "retry-after-ms=60000" in job.error
    event = next(e for e in job.events if e["type"] == "rate_limited")
    assert (event["stage"], event["retry_not_before"]) == ("work", job.retry_not_before)


def test_fallback_429s_retry_at_the_earliest_deadline_without_spending_budget(env):
    detail = "429 Retry-After: 1209600"
    first = limited(detail)
    first["messages"] = [
        {
            "role": "assistant",
            "stopReason": "error",
            "provider": "synthetic",
            "model": "first",
            "errorStatus": 429,
            "errorMessage": "Quota exceeded; retry-after-ms=1020000",
        },
        {
            "role": "assistant",
            "stopReason": "error",
            "provider": "synthetic",
            "model": "last",
            "errorStatus": 429,
            "errorMessage": detail,
        },
    ]
    env.scenario([first, limited("429 Retry-After: 120")])
    env.to_review()
    for delay in (1020, 120):
        before = time.time()
        assert env.run("review", reviews_used=2, recoveries=2) == 1
        job = env.get()
        assert before + delay <= job.retry_not_before <= time.time() + delay
        assert (job.stage, job.reviews_used, job.review_inflight, job.recoveries) == (
            "review",
            1,
            0,
            2,
        )
    events = [e for e in job.events if e["type"] == "rate_limited"]
    assert [e["stage"] for e in events] == ["review", "review"]
    assert events[1]["retry_not_before"] == job.retry_not_before


@pytest.mark.parametrize("stage", ["work", "review"])
def test_a_pre_epoch_retry_date_is_saved_and_retried_once_by_the_scanner(env, stage):
    from taskwatch.job_scan import scan_jobs
    from tests.test_job_scan import FakeService

    env.scenario([limited("429 Retry-After: Wed, 31 Dec 1969 23:59:59 GMT")])
    if stage == "review":
        env.to_review()
    assert env.run(stage, recoveries=2) == 1
    limited_job = env.get()
    assert (limited_job.stage, limited_job.retry_not_before, limited_job.recoveries) == (
        stage,
        0.0,
        2,
    )
    assert limited_job.ended_at > 0 and limited_job.review_inflight == 0
    assert limited_job.reviews_used == 0
    service = FakeService()
    service.states[limited_job.unit] = "inactive"
    now = time.time()
    assert scan_jobs(env.jobs, env.config, now=now, boot_id="synthetic", service=service) == [
        limited_job.id
    ]
    assert len(service.started) == 1
    assert env.get().attempt == limited_job.attempt + 1
    assert env.get().reviews_used == int(stage == "review")
    assert scan_jobs(env.jobs, env.config, now=now + 1, boot_id="synthetic", service=service) == []


def test_a_429_without_a_hint_waits_for_the_owner_and_spends_nothing(env):
    env.scenario([limited("429 usage limit reached")])
    assert env.run("work", recoveries=2) == 1
    job = env.get()
    assert (job.stage, job.wait_reason, job.resume_stage) == ("user_wait", "rate_limit", "work")
    assert (job.recoveries, job.retry_not_before) == (2, 0.0)
    assert "usage limit reached" in job.error


def test_a_429_in_a_fix_spends_neither_a_recovery_nor_a_review(env):
    env.scenario([{"reply": f"{FAIL}\nP1: wrong"}, limited("429 retry-after-ms=1000")])
    env.to_review()
    assert env.run("review") == 0 and env.get().stage == "fix"
    assert env.run("fix") == 1
    job = env.get()
    assert (job.stage, job.recoveries, job.reviews_used) == ("fix", 0, 1)
    assert job.retry_not_before > 0


@pytest.mark.parametrize("hint", ["retry-after-ms=1000", "no hint"])
def test_a_429_in_a_review_refunds_only_its_own_reservation(env, hint):
    env.scenario([limited(f"429 {hint}"), {"reply": f"{PASS}\nNo findings."}])
    env.to_review()
    assert env.run("review", reviews_used=2, max_reviews=3) == 1  # earlier attempt: 1 spent
    job = env.get()
    assert (job.reviews_used, job.review_inflight, job.reviews) == (1, 0, ())
    assert job.stage == ("review" if "ms" in hint else "user_wait")
    assert job.recoveries == 0
    assert env.run("review") == 0  # the due retry reserves again and completes
    job = env.get()
    assert (job.stage, job.reviews_used, job.review_inflight) == ("deliver_pending", 2, 0)


def test_a_stale_attempt_cannot_refund_or_park_a_newer_attempt(env):
    env.to_review()
    old = env.put("review")
    env.put("review")  # the scanner relaunched: a newer attempt holds the reservation
    assert job_runner._rate_limited(env.jobs, old, "429", RateLimit(None)) == 2
    job = env.get()
    assert (job.stage, job.reviews_used, job.review_inflight) == ("review", 2, env.attempt)


def test_an_accepted_verdict_is_never_refunded(env):
    env.scenario([{"reply": f"{FAIL}\nP1: wrong"}])
    env.to_review()
    old = env.put("review")
    assert run_job(env.jobs, env.config, env.job.id, env.attempt) == 0
    assert job_runner._rate_limited(env.jobs, old, "429", RateLimit(None)) == 2
    job = env.get()
    assert (job.stage, job.reviews_used, len(job.reviews)) == ("fix", 1, 1)


@pytest.mark.parametrize("outcome", ["malformed", "rate_limit", "failure"])
def test_a_completed_attempt_cannot_call_again_or_accept_late_output(env, outcome):
    turns = (
        [{"reply": "not a verdict"}, {"reply": "still not a verdict"}]
        if outcome == "malformed"
        else [limited("429 retry-after-ms=60000" if outcome == "rate_limit" else "unsupported API")]
    )
    env.scenario([*turns, {"reply": PASS}])
    env.to_review()
    old = env.put("review")
    assert run_job(env.jobs, env.config, env.job.id, env.attempt) == (
        0 if outcome == "malformed" else 1
    )
    completed = env.get()
    prompts = len(env.prompts())
    assert completed.stage == "review" and completed.review_inflight == 0
    assert run_job(env.jobs, env.config, env.job.id, env.attempt) == 2
    assert job_runner._rate_limited(env.jobs, old, "429", RateLimit(None)) == 2
    assert env.get() == completed
    assert len(env.prompts()) == prompts


@pytest.mark.parametrize(
    "message",
    ["Unhandled API in mapOptionsForApi: web-search", "upstream said 429 once, retry-after-ms=999"],
)
def test_other_terminal_failures_stay_ordinary(env, message):
    env.scenario([limited(message)])
    assert env.run("work") == 1
    job = env.get()
    assert (job.stage, job.retry_not_before, job.ended_at) == ("work", 0.0, 0.0)
    assert message in job.error
    assert [e["type"] for e in job.events if e["type"] in {"step_failed", "rate_limited"}] == [
        "step_failed"
    ]


def test_a_reply_that_only_mentions_429_is_not_a_rate_limit(env):
    env.scenario([{"reply": f"{PASS}\nThe client retries after a 429, retry-after-ms=5"}])
    env.to_review()
    assert env.run("review") == 0
    job = env.get()
    assert (job.stage, job.retry_not_before) == ("deliver_pending", 0.0)


def _precheck(env) -> list[str]:
    """`check --run-command` as the agent runs it, while the job is in its work stage."""
    (env.folder() / "logs").mkdir(exist_ok=True)  # The runner makes it when a step starts.
    with env.jobs.state.lock():
        job = replace(env.get(), workspace=str(env.folder() / "work"))
        env.jobs.save(job, 1500.0)
    return job_runner.shape_problems(env.jobs, env.config, env.get(), run_command=True)


def test_check_reuses_the_command_run_the_agent_made_for_the_same_result(env, tmp_path):
    counter = tmp_path / "runs.txt"
    _counting_check(env, counter)
    env.seed(GOOD_FILES)
    assert _precheck(env) == []
    assert counter.read_text() == "x"
    assert env.run("check") == 0
    job = env.get()
    check = job.checks[-1]
    assert counter.read_text() == "x" and check["ok"] and job.stage == "review"
    assert check["reused_precheck"] is True and "reused_check" not in check
    # The record has a log of its own, so a later run of the agent cannot change it.
    assert check["log"].endswith(f"check-{check['seq']}.log")
    assert Path(check["log"]).read_bytes() == (env.folder() / "logs/precheck.log").read_bytes()
    # A later check of the same result reuses the recorded check, not the agent's run.
    assert env.run("check") == 0
    assert counter.read_text() == "x" and env.get().checks[-1]["reused_check"] == check["seq"]


def test_check_runs_the_command_when_the_result_changed_after_the_agents_run(env, tmp_path):
    counter = tmp_path / "runs.txt"
    _counting_check(env, counter)
    env.seed(GOOD_FILES)
    assert _precheck(env) == []
    (env.folder() / "work" / "out.txt").write_text("ok\nmore\n", encoding="utf-8")
    assert env.run("check") == 0
    assert counter.read_text() == "xx" and "reused_precheck" not in env.get().checks[-1]


def test_check_runs_the_command_when_the_agents_log_was_rewritten(env, tmp_path):
    counter = tmp_path / "runs.txt"
    _counting_check(env, counter)
    env.seed(GOOD_FILES)
    assert _precheck(env) == []
    (env.folder() / "logs" / "precheck.log").write_text("rewritten\n", encoding="utf-8")
    assert env.run("check") == 0
    assert counter.read_text() == "xx" and "reused_precheck" not in env.get().checks[-1]


def test_a_failing_run_of_the_agent_replaces_its_passing_one(env, tmp_path):
    counter = tmp_path / "runs.txt"
    _counting_check(env, counter)
    env.seed(GOOD_FILES)
    assert _precheck(env) == []
    out = env.folder() / "work" / "out.txt"
    out.write_text("bad\n", encoding="utf-8")
    assert any("exited 1" in problem for problem in _precheck(env))
    out.write_text("ok\n", encoding="utf-8")
    assert not (env.folder() / "logs" / "precheck.json").exists()
    assert env.run("check") == 0
    assert counter.read_text() == "xxx" and "reused_precheck" not in env.get().checks[-1]


def test_a_command_that_changes_the_result_is_not_recorded_as_a_run(env, tmp_path):
    counter = tmp_path / "runs.txt"
    script = f"open({str(counter)!r}, 'a').write('x')\nopen('out.txt', 'a').write('ok\\n')\n"
    with env.jobs.state.lock():
        env.jobs.save(replace(env.get(), check_command=(sys.executable, "-c", script)), 1500.0)
    env.seed(GOOD_FILES)
    assert _precheck(env) == []
    assert not (env.folder() / "logs" / "precheck.json").exists()
    assert env.run("check") == 0
    assert counter.read_text() == "xx"


def _pending_bot_replies(env):
    from taskwatch import job_findings

    env.to_review()
    threads = {}
    entries = []
    for number, status in ((1, "not_fixed"), (2, "fixed")):
        finding = f"r2.F{number}"
        threads[f"thread-{number}"] = {
            "root_id": number,
            "finding": finding,
            "path": "out.txt",
            "digest": str(number) * 64,
            "severity": "P2",
            "status": "open",
        }
        entries.append(
            {
                "id": finding,
                "status": status,
                **({"reason": "Synthetic @owner reason."} if number == 1 else {"commit": "a" * 40}),
            }
        )
    (env.folder() / "findings.json").write_text(json.dumps(entries), encoding="utf-8")
    env.jobs.save(
        replace(env.get(), land_state={"bot": {"threads": threads, "round": {"awaiting": True}}}),
        1600.0,
    )
    # A check that ran after the fix freezes the exact reply bytes it covered.
    job = env.get()
    with env.jobs.state.lock():
        env.jobs.save(
            replace(
                job,
                checks=(
                    *job.checks[:-1],
                    {
                        **job.checks[-1],
                        "bot_dispositions": tuple(job_findings.bot_dispositions(job, env.folder())),
                    },
                ),
            ),
            1601.0,
        )
    env.put("review")


@pytest.mark.parametrize("explicit", [False, True])
def test_bot_dispositions_need_each_explicit_acceptance_and_store_exact_bytes(env, explicit):
    from taskwatch import job_findings

    _pending_bot_replies(env)
    candidates = job_findings.bot_dispositions(env.get(), env.folder())
    reply = PASS
    if explicit:
        reply += "\nBOT_DISPOSITION r2.F1: accepted\nBOT_DISPOSITION r2.F2: accepted"
    env.scenario([{"reply": reply}])
    assert env.run("review") == 0
    review = env.get().reviews[-1]
    assert review["ok"] == explicit
    assert json.dumps(candidates, ensure_ascii=False, indent=2) in env.prompts()[0]
    if explicit:
        assert review["bot_dispositions"] == tuple(candidates)
        assert review["bot_answers"] == (candidates[0],)
        assert review["bot_fixed_replies"] == (candidates[1],)
    else:
        assert "missing explicit acceptance" in "; ".join(review["problems"])
        assert "bot_dispositions" not in review


def test_worker_disposition_change_during_review_requeues_check(env, monkeypatch):
    _pending_bot_replies(env)
    original = job_runner._converse

    def changed(*args, **kwargs):
        reply = original(*args, **kwargs)
        path = env.folder() / "findings.json"
        entries = json.loads(path.read_text(encoding="utf-8"))
        entries[0]["reason"] = "Different reason after review."
        path.write_text(json.dumps(entries), encoding="utf-8")
        return reply

    monkeypatch.setattr(job_runner, "_converse", changed)
    env.scenario(
        [{"reply": PASS + "\nBOT_DISPOSITION r2.F1: accepted\nBOT_DISPOSITION r2.F2: accepted"}]
    )
    assert env.run("review") == 0
    assert env.get().stage == "check"
    assert env.get().reviews == ()
    assert "bot dispositions changed" in env.get().error


def test_bot_candidate_changed_after_check_returns_to_check(env):
    _pending_bot_replies(env)
    # The record changes after the check froze the bytes the reviewer would judge.
    path = env.folder() / "findings.json"
    entries = json.loads(path.read_text(encoding="utf-8"))
    entries[0]["reason"] = "Different reason after the check."
    path.write_text(json.dumps(entries), encoding="utf-8")
    env.scenario([{"reply": PASS}])
    before = env.get().reviews_used
    assert env.run("review") == 0
    job = env.get()
    assert job.stage == "check" and job.reviews == ()
    assert job.reviews_used == before


def test_print_checked_string_requires_every_bot_disposition():
    verdict = json.loads(PASS)
    candidates = [{"finding": "r2.F1"}, {"finding": "r3.F1"}]
    verdict["checked"] += "\nBOT_DISPOSITION r2.F1: accepted"
    assert job_runner._bot_acceptance_problems(json.dumps(verdict), candidates) == [
        "missing explicit acceptance: BOT_DISPOSITION r3.F1: accepted"
    ]
    verdict["checked"] += "\nBOT_DISPOSITION r3.F1: accepted"
    assert job_runner._bot_acceptance_problems(json.dumps(verdict), candidates) == []


# --- amend -----------------------------------------------------------------------------------


def amend_files(tmp_path: Path, spec: str = VALID_SPEC + "\nAmended.\n") -> dict:
    path = tmp_path / "amended-spec.md"
    path.write_text(spec, encoding="utf-8")
    return {"spec": str(path)}


def test_a_spec_amend_makes_the_result_stale_and_the_old_check_unusable(env):
    env.to_review()
    ctx = job_runner.Ctx(env.jobs, env.config, env.get(), env.folder(), env.folder() / "work")
    assert job_runner._result_stale(ctx) is False
    assert job_runner._passing_run(ctx) is not None
    env.jobs.amend(env.job.id, amend_files(env.tmp), "plan changed", 3000.0)
    amended = job_runner.Ctx(env.jobs, env.config, env.get(), env.folder(), env.folder() / "work")
    assert job_runner._result_stale(amended) is True
    assert job_runner._passing_run(amended) is None  # the command would run against a new basis


def test_an_amend_closes_the_running_attempt_so_the_runner_writes_nothing(env):
    env.put("work")
    amended = env.jobs.amend(env.job.id, amend_files(env.tmp), "plan changed", 3000.0)
    assert (amended.stage, amended.ended_at) == ("work", 3000.0)
    assert run_job(env.jobs, env.config, env.job.id, env.attempt) == 2
    assert env.get() == amended


def test_an_amended_job_tells_the_resumed_worker_and_the_reviewer(env):
    launched = {"type": "worker_launch", "attempt": 1, "stage": "work", "at": 1.0}
    env.jobs.save(replace(env.get(), stage="fix", attempt=1, events=(launched,)), 1500.0)
    document = {**amend_files(env.tmp), "prompt": "NEW PROMPT"}
    amended = env.jobs.amend(env.job.id, document, "the owner chose a new format", 3000.0)
    ctx = job_runner.Ctx(env.jobs, env.config, amended, env.folder(), env.tmp / "ws")
    message = job_runner._agent_message(ctx, True)
    assert "amended after your last session" in message
    assert "- amendment 1: the owner chose a new format" in message
    assert "  spec: replaced" in message and "  +Amended." in message
    assert "  prompt: replaced" in message and message.startswith("NEW PROMPT")
    assert "The approved plan was amended (listed above)" in message
    assert f"Spec: {amended.spec}" in message
    review = job_runner._review_message(ctx, (), False, env.tmp / "rr")
    assert "- amendment 1 (spec, prompt): the owner chose a new format" in review
    assert "approval scope did not change" in review and "Approval scope: task-1" in review


def test_the_amendment_note_covers_only_what_the_worker_has_not_seen(env):
    first = env.jobs.amend(env.job.id, amend_files(env.tmp), "before any worker", 2000.0)
    ctx = job_runner.Ctx(env.jobs, env.config, first, env.folder(), env.tmp / "ws")
    assert "amended after your last session" not in job_runner._agent_message(ctx, False)
    launched = {"type": "worker_launch", "attempt": 2, "stage": "work", "at": 2500.0}
    seen = replace(first, events=(*first.events, launched))
    ctx = job_runner.Ctx(env.jobs, env.config, seen, env.folder(), env.tmp / "ws")
    assert "amended after your last session" not in job_runner._agent_message(ctx, False)
    assert "Plan amendments after approval" in job_runner._review_message(
        ctx, (), False, env.tmp / "rr"
    )


def test_a_long_amended_spec_diff_is_cut_to_a_bounded_note(env):
    env.jobs.save(replace(env.get(), attempt=1, events=({"type": "worker_launch"},)), 1500.0)
    long = VALID_SPEC + "".join(f"line {i}\n" for i in range(200))
    amended = env.jobs.amend(env.job.id, amend_files(env.tmp, long), "big rewrite", 3000.0)
    note = "\n".join(job_runner._amend_lines(amended))
    assert "+line 10" in note and "+line 150" not in note
    assert "[diff cut: read the current file]" in note and len(note) < 4500


def test_the_approval_text_names_the_end_commands_own_writes(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch, review="source")
    ctx = job_runner.Ctx(env.jobs, env.config, env.get(), env.folder(), tmp_path / "ws")
    text = job_runner._approval_text(ctx)
    assert "`logs/precheck.log` and `logs/precheck.json`" in text
    assert "wait for a check slot" in text
