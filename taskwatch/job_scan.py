"""Timer scan for the independent job board: admit, launch, recover, stop.

Scheduling holds the State lock so a runner cannot change the snapshot mid-decision.
Stop notice senders run after releasing it. A step is one systemd service. The runner
marks a finished step by setting ``ended_at`` together with the next stage; the scan
then launches that next step under a new attempt while the job keeps its slot and target.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from .job_cleanup import (
    PRIVATE_TMP,
    remove_build_folders,
    remove_private_tmp,
    remove_review_tool_caches,
)
from .job_delivery import deliver_job, notify_wait
from .job_env import job_environment
from .job_workspace import WorkspaceError, deep_settle, repository_key, settle
from .jobs import MAX_RECOVERIES, JobState, Lineage, follow_links, progress_fingerprint

SLOT_STAGES = frozenset({"work", "check", "review", "fix", "land"})
DONE_STAGES = frozenset({"deliver_pending", "done"})
DEAD = frozenset({"inactive", "missing"})
LIVE_STATES = frozenset({"active", "activating", "reloading", "deactivating"})
_SPAWN_ERRORS = (OSError, RuntimeError, subprocess.SubprocessError)
_INPUT_ERRORS = (ValueError, OSError, KeyError)
BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
CGROUP_ROOT = Path("/sys/fs/cgroup")
# A stall must stay suspected this long before the service is stopped. Extra scans after a
# step ends can run seconds apart, so "unchanged on the next scan" no longer means minutes.
STALL_GRACE_SECONDS = 300
WAKE_DELAY = "2s"
# systemd.timer(5): AccuracySec defaults to 1min, so a 2s timer may fire up to a minute late
# (measured AccuracyUSec=1min). 1s is the smallest value the man page recommends for precision.
WAKE_ACCURACY = "1s"
# A step writes logs, sessions, git objects and temporary files. Below this much free space a
# relaunch is likely to die on ENOSPC again, so the scan stops instead of burning a recovery.
DISK_FLOOR_BYTES = 2 * 1024**3
# A new job needs room for its first step too. Below this much free space it stays queued, so a
# nearly full disk does not strand the jobs that must free it.
DISK_START_FLOOR_BYTES = 10 * 1024**3
# systemd splits BindPaths on whitespace and ':', and unquotes and unescapes it, so such a
# path cannot be passed through as is.
_UNBINDABLE = frozenset(" \t\n:'\"\\")


class Systemd:
    """User systemd. Anything not proven dead or alive is reported as unknown."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def status(self, unit: str) -> str:
        info = self._show(unit)
        if info is None:
            return "unknown"
        if info.get("LoadState") == "not-found":
            return "missing"
        state = info.get("ActiveState", "")
        # A stray process left in the cgroup means the step is not dead.
        if state in LIVE_STATES or not _cgroup_empty(info.get("ControlGroup", "")):
            return "active"
        return "inactive" if state in ("inactive", "failed") else "unknown"

    def start(self, job: JobState, private_tmp: Path | None = None) -> None:
        """Start the step as a user service; with `private_tmp` its /tmp is that folder.

        `exec` acknowledges successful execution rather than a fork. With a private /tmp
        this also catches a refused namespace or mount before counting the step as started.
        """
        argv = [
            "systemd-run",
            "--user",
            "--quiet",
            f"--unit={job.unit}",
            "--property=KillMode=control-group",
            "--service-type=exec",
        ]
        if private_tmp is not None:
            if _UNBINDABLE & set(str(private_tmp)):
                raise RuntimeError(f"private /tmp: the path {private_tmp} cannot be bound")
            argv += [
                "--property=PrivateUsers=yes",
                f"--property=BindPaths={private_tmp}:/tmp",
            ]
        argv += [
            sys.executable,
            "-m",
            "taskwatch.job_cli",
            "--root",
            str(self.root),
            "run",
            job.id,
            "--attempt",
            str(job.attempt),
        ]
        try:
            subprocess.run(argv, check=True, capture_output=True, timeout=30)
        except subprocess.CalledProcessError as exc:
            if private_tmp is None:
                raise
            reason = (exc.stderr or b"").decode("utf-8", "replace").strip()[-300:]
            raise RuntimeError(
                f"systemd-run failed with a private /tmp ({reason or exc}); a host without user "
                'namespaces needs "private_tmp": false in jobs-config.json'
            ) from exc

    def wake(self) -> None:
        """Run one extra scan shortly, so the next step does not wait for the timer."""
        argv = [
            "systemd-run",
            "--user",
            "--quiet",
            "--collect",
            f"--on-active={WAKE_DELAY}",
            f"--timer-property=AccuracySec={WAKE_ACCURACY}",
            sys.executable,
            "-m",
            "taskwatch.job_cli",
            "--root",
            str(self.root),
            "scan",
        ]
        subprocess.run(argv, check=True, capture_output=True, timeout=30)

    def stop(self, unit: str) -> bool:
        try:
            subprocess.run(
                ["systemctl", "--user", "stop", unit],
                check=False,
                capture_output=True,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return self.status(unit) in DEAD

    def _show(self, unit: str) -> dict[str, str] | None:
        argv = ["systemctl", "--user", "show", unit]
        argv += ["-p", "LoadState", "-p", "ActiveState", "-p", "ControlGroup"]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        info = dict(line.partition("=")[::2] for line in proc.stdout.splitlines())
        # systemctl may exit nonzero for a unit it reports as not-found; that is a clear answer.
        if proc.returncode != 0 and info.get("LoadState") != "not-found":
            return None
        return info


def _cgroup_empty(cgroup: str) -> bool:
    """True only when neither the group nor any descendant group holds a process."""
    if not cgroup:
        return True
    base = CGROUP_ROOT / cgroup.lstrip("/")
    try:
        if "populated 1" in (base / "cgroup.events").read_text(encoding="utf-8").splitlines():
            return False
    except FileNotFoundError:
        pass
    except OSError:
        return False
    try:
        return not any(p.read_text(encoding="utf-8").strip() for p in base.rglob("cgroup.procs"))
    except OSError:
        return False


def scan_jobs(
    jobs,
    config,
    *,
    now: float | None = None,
    boot_id: str | None = None,
    service=None,
) -> list[str]:
    """Run one scan and return the IDs of jobs whose step was launched.

    A damaged journal raises before any job is touched, so nothing starts on bad data.
    """
    scan = _Scan(
        jobs,
        config,
        time.time() if now is None else now,
        boot_id if boot_id is not None else BOOT_ID_PATH.read_text(encoding="utf-8").strip(),
        service if service is not None else Systemd(jobs.state.root),
    )
    with jobs.state.lock():
        launched = scan.run()
        waiting = [
            job for job in jobs.load().values() if job.stage in {"user_wait", "approval_wait"}
        ]
    for job in waiting:
        notify_wait(jobs, config, job, scan.now)
    return launched


class _Scan:
    def __init__(self, jobs, config, now: float, boot: str, service) -> None:
        self.jobs = jobs
        self.config = config
        self.now = now
        self.boot = boot
        self.service = service
        self.launched: list[str] = []
        self.fetched: set[str] = set()
        self.all: dict[str, JobState] = {}
        self.order: list[str] = []

    def _save(self, job: JobState) -> None:
        self.jobs.save(job, self.now)
        self.all[job.id] = job

    def run(self) -> list[str]:
        self.all = self.jobs.load()
        self.order = [job.id for job in sorted(self.all.values(), key=_rank)]
        for identifier in self.order:
            self._follow(self.all[identifier])
        for identifier in self.order:
            self._tend(self.all[identifier])
        for identifier in self.order:
            self._gate(self.all[identifier])
        for identifier in self.order:
            job = self.all[identifier]
            if _is_gap(job) and self._confirm_dead(job):
                self._step_on(job)
        for identifier in self.order:
            job = self.all[identifier]
            if _is_pending(job) and not (job.stage == "queued" and job.approval_required):
                self._admit(job)
        return self.launched

    def _follow(self, job: JobState) -> None:
        if (
            job.stage in SLOT_STAGES
            and job.base_predecessor
            and _lineage_stage(self._lineage(job.base_predecessor)) in {"cancelled", "missing"}
        ):
            self._park(job, "predecessor_cancelled")

    def _gate(self, job: JobState) -> None:
        """Ask the owner only once every predecessor is `done`, so the brief exists first."""
        if job.stage != "queued" or not job.approval_required:
            return
        lineages = (self._lineage(p) for p in job.predecessors)
        waiting = next((line.id for line in lineages if _lineage_stage(line) != "done"), None)
        if waiting is not None:
            reason = f"predecessor:{waiting}"
            if job.wait_reason != reason:
                self._save(replace(job, wait_reason=reason))
            return
        first = "review" if job.review_target is not None else "work"
        job = replace(
            job, stage="approval_wait", resume_stage=first, wait_reason="approval_required"
        )
        self._save(self._event(job, "approval_wait"))

    def _lineage(self, identifier: str) -> Lineage:
        return follow_links(identifier, self.all.get)

    # -- existing jobs ----------------------------------------------------------------------

    def _tend(self, job: JobState) -> None:
        if job.stage in SLOT_STAGES:
            if job.unit and job.ended_at <= 0:
                self._watch(job)
        elif job.unit:
            self._release(job)
        job = self.all[job.id]
        if job.stage == "deliver_pending" and not job.unit:
            self.all[job.id] = deliver_job(self.jobs, self.config, job, self.now)
        self._settle(self.all[job.id])

    def _settle(self, job: JobState) -> None:
        """Remove a finished job's clean worktree and its integrated branch; keep the rest.

        Only `done` and `cancelled` qualify: at `deliver_pending` the result is still unsent.
        A job whose unit is not yet confirmed dead may still use the folder. Once the job ended
        more than `cleanup_days` ago, `_deep_clean` removes what can be rebuilt.
        """
        if job.stage not in {"done", "cancelled"} or job.unit:
            return
        remove_review_tool_caches(self.jobs.folder(job))
        try:
            changes = settle(job, job_environment(self.config.env), self.fetched)
        except (OSError, subprocess.SubprocessError):
            return  # Retried by the next scan; one repository must not stop the others.
        if changes:
            job = replace(job, **changes)
            self._save(job)
        if not job.deep_cleanup and self.now - _ended_at(job) > self.config.cleanup_days * 86400:
            self._deep_clean(job)

    def _deep_clean(self, job: JobState) -> None:
        """Remove build folders, review worktree copies and a kept worktree of an old job.

        The marker is recorded once nothing is kept for want of this step; a worktree whose
        uncommitted work could not be saved stays and the next scan tries again.
        """
        folder = self.jobs.folder(job)
        freed = remove_build_folders(folder)
        try:
            changes, more = deep_settle(job, job_environment(self.config.env), folder)
        except (OSError, subprocess.SubprocessError):
            return
        job = replace(job, **changes)
        if job.workspace_state.startswith("kept"):
            if changes:
                self._save(job)
            return
        date = datetime.fromtimestamp(self.now, timezone.utc).strftime("%Y-%m-%d")
        marker = f"{date} freed {freed + more} bytes"
        self._save(replace(job, deep_cleanup=marker))

    def _confirm_dead(self, job: JobState) -> bool:
        """True when the job's whole old service is dead; never assumed, even after a reboot."""
        if self.service.status(job.unit) in DEAD or self.service.stop(job.unit):
            # Nothing in a step's /tmp is evidence, so it goes with the step.
            remove_private_tmp(self.jobs.folder(job))
            return True
        if job.error != "stop_unconfirmed":
            self._save(replace(job, error="stop_unconfirmed"))
        return False

    def _release(self, job: JobState) -> None:
        """Free a unit that no stage owns (cancel, wait, done, re-queue) once it is dead.

        The slot and target stay held until the whole service is confirmed stopped.
        """
        if self._confirm_dead(job):
            self._save(self._event(replace(job, unit=""), "unit_released"))

    def _watch(self, job: JobState) -> None:
        if job.boot_id and job.boot_id != self.boot:
            self._recover(self._event(job, "reboot_interrupted"))
            return
        status = self.service.status(job.unit)
        if status in DEAD:
            self._recover(self._event(job, "service_dead"))
        elif status == "active":
            if job.error.startswith("start_failed:") and not _has_started(job):
                job = self._event(job, "service_active")
                self._save(job)
            self._check_stall(job)
        else:
            self._park(job, "service_unknown")

    def _check_stall(self, job: JobState) -> None:
        job = self._refresh_progress(job)
        if job is None:
            return
        seen = max(job.last_progress_at, job.evidence_at)
        stalled = self.now - seen >= self.config.stall_seconds + job.expected_wait_seconds
        if not stalled:
            if job.stall_suspected:
                self._save(replace(job, stall_suspected=False))
        elif not job.stall_suspected:
            self._save(self._event(replace(job, stall_suspected=True), "stall_suspected"))
        elif self.now - _suspected_at(job) < STALL_GRACE_SECONDS:
            return
        elif self.service.stop(job.unit):
            self._recover(self._event(job, "stall_stopped"))
        else:
            self._park(job, "stall_stop_unconfirmed")

    def _refresh_progress(self, job: JobState) -> JobState | None:
        """Return None after parking a job whose progress files cannot be read."""
        if not job.workspace:
            return job
        try:
            digest = progress_fingerprint(job, Path(job.workspace), self.jobs.folder(job))
        except OSError as exc:
            # One unreadable file must not stop the scan of unrelated jobs.
            self._park(job, "progress_unreadable", f"progress_unreadable: {exc}")
            return None
        if digest == job.progress_hash:
            return job
        # The first hash is only a baseline: absent files are not progress.
        job = replace(
            job,
            progress_hash=digest,
            last_progress_at=self.now if job.progress_hash else job.last_progress_at,
        )
        self._save(job)
        return job

    def _disk_low(
        self, job: JobState, floor: int, *, check_shared_tmp: bool = True
    ) -> tuple[Path, int] | None:
        """Return the first measured shortage, or raise if a required probe fails."""
        low = _low_space(self.jobs.folder(job), floor)
        if low is not None or not check_shared_tmp:
            return low
        temp = job_environment(self.config.env).get("TMPDIR") or tempfile.gettempdir()
        return _low_space(Path(temp), floor)

    def _start_disk_low(self, job: JobState) -> bool:
        # The private /tmp is backed by the job folder, already checked above.
        low = self._disk_low(
            job, DISK_START_FLOOR_BYTES, check_shared_tmp=not self.config.private_tmp
        )
        return low is not None

    def _disk_wait(self, job: JobState, reason: str, error: str = "") -> None:
        if (job.wait_reason, job.error) != (reason, error):
            self._save(replace(job, wait_reason=reason, error=error))

    def _full_disk(self, job: JobState) -> str:
        low = self._disk_low(job, DISK_FLOOR_BYTES)
        if low is None:
            return ""
        path, free = low
        return f"disk_full: {path} has {free} bytes free, the floor is {DISK_FLOOR_BYTES}"

    def _recover(self, job: JobState) -> None:
        try:
            full = self._full_disk(job)
            first_wait = not full and not _has_started(job) and self._start_disk_low(job)
        except OSError as exc:
            self._disk_wait(job, "disk_unavailable", f"disk_unavailable: {exc}")
            return
        if full:
            self._park(job, "disk_full", full)
        elif first_wait:
            self._disk_wait(job, "disk_low")
        elif job.stage == "review":
            # Each relaunch reserves its own review, so the review cap bounds it.
            if self._confirm_dead(job):
                self._launch(job, "review")
        elif job.recoveries >= MAX_RECOVERIES:
            self._park(job, "recoveries_exhausted")
        elif self._confirm_dead(job):
            self._launch(replace(job, recoveries=job.recoveries + 1), job.stage)

    def _step_on(self, job: JobState) -> None:
        """A step ended and its service is dead: start the next step, or wait out a rate limit.

        A job cooling down gives its slot back but keeps its target."""
        if job.stage == "land" and (waiting := self._predecessor_wait(job)):
            self._save(self._event(replace(job, unit="", wait_reason=waiting), "land_waiting"))
        elif job.retry_not_before > self.now:
            self._save(self._event(replace(job, unit=""), "cooling", until=job.retry_not_before))
        else:
            self._launch(job, job.stage)

    # -- launching --------------------------------------------------------------------------

    def _admit(self, job: JobState) -> None:
        try:
            reason = self._blocker(job)
        except OSError as exc:
            self._disk_wait(job, "disk_unavailable", f"disk_unavailable: {exc}")
            return
        if reason is None:
            self._launch(job, _launch_stage(job))
        elif job.stage in {"queued", "land"}:
            error = "" if job.wait_reason == "disk_unavailable" else job.error
            self._disk_wait(job, reason, error)

    def _blocker(self, job: JobState) -> str | None:
        if job.unit:
            return "unit"
        # Explicit resume requeues a job, including one whose only start was refused.
        if job.stage == "queued" and not _has_started(job) and self._start_disk_low(job):
            return "disk_low"
        if waiting := self._predecessor_wait(job):
            return waiting
        if job.retry_not_before > self.now:
            return "cooling"
        slots, targets = self._busy(job)
        if _shared_target(job) and job.target in targets:
            return "target"
        return "slot" if slots >= self.config.slots else None

    def _predecessor_wait(self, job: JobState) -> str | None:
        for identifier in job.predecessors:
            lineage = self._lineage(identifier)
            prior = lineage.job
            if lineage.landed or (
                prior is not None
                and (
                    prior.stage in DONE_STAGES
                    or (identifier == job.base_predecessor and _stacks_on(job, prior))
                )
            ):
                continue
            return f"predecessor:{lineage.id}"
        return None

    def _busy(self, job: JobState) -> tuple[int, set[str]]:
        """Occupied slots, and the targets other jobs hold: a running service holds both, a job
        cooling down after a rate limit only its target."""
        held = [other for other in self.all.values() if _holds(other)]
        cooling = [
            other
            for other in self.all.values()
            if other.stage in SLOT_STAGES and not other.unit and other.retry_not_before > self.now
        ]
        targets = {
            other.target
            for other in (*held, *cooling)
            if other.id != job.id and other.target and _shared_target(other)
        }
        return len(held), targets

    def _reserve_land(self, job: JobState) -> JobState | None:
        try:
            env = job_environment(self.config.env)
            key = repository_key(job.target, env)
            holders = (
                other
                for other in self.all.values()
                if other.id != job.id and other.unit and _land_unit(other)
            )
            blocked = any(
                (other.land_state.get("repository_key") or repository_key(other.target, env)) == key
                for other in holders
            )
        except (WorkspaceError, ValueError, OSError, subprocess.SubprocessError) as exc:
            self._park(replace(job, resume_stage="land"), "land_repository_unknown", str(exc))
            return None
        if blocked:
            # Launch paths run only after the old unit is proven dead, so none is left to free.
            if job.unit or job.wait_reason != "repository":
                self._save(replace(job, unit="", wait_reason="repository"))
            return None
        return replace(job, land_state={**job.land_state, "repository_key": key})

    def _launch(self, job: JobState, stage: str) -> None:
        if stage == "land":
            reserved = self._reserve_land(job)
            if reserved is None:
                return
            job = reserved
        try:
            self.jobs.verify_inputs(job)
        except _INPUT_ERRORS as exc:
            self._park(job, "inputs_invalid", str(exc))
            return
        if stage == "review" and job.reviews_used >= job.max_reviews:
            self._park(job, "review_exhausted", "review_exhausted")
            return
        attempt = job.attempt + 1
        due = job.retry_not_before
        needs_ack = not _has_started(job)
        job = replace(
            job,
            attempt=attempt,
            stage=stage,
            unit=f"taskwatch-{job.id}-a{attempt}.service",
            boot_id=self.boot,
            started_at=self.now,
            ended_at=0.0,
            last_progress_at=self.now,
            stall_suspected=False,
            wait_reason="",
            error="",
            # The deadline is cleared only here, once the launch is due.
            retry_not_before=0.0,
            # Reserved before the step starts: a review that is interrupted still used its slot.
            reviews_used=job.reviews_used + int(stage == "review"),
            review_inflight=attempt if stage == "review" else job.review_inflight,
        )
        # Reserve before the service call: a lost ack is found later by unit name.
        extra = {"retry_not_before": due} if due else {}
        job = self._event(job, "launched", stage=stage, needs_ack=needs_ack, **extra)
        self._save(job)
        self.launched.append(job.id)
        try:
            self.service.start(job, self._private_tmp(job))
        except _SPAWN_ERRORS as exc:
            failed = replace(job, error=f"start_failed: {exc}")
            self._save(self._event(failed, "start_failed", error=str(exc)))
        else:
            if needs_ack:
                self._save(self._event(job, "start_confirmed"))

    def _private_tmp(self, job: JobState) -> Path | None:
        if not self.config.private_tmp:
            return None
        path = self.jobs.folder(job) / PRIVATE_TMP
        path.mkdir(mode=0o700, exist_ok=True)
        return path

    def _park(self, job: JobState, reason: str, error: str = "") -> None:
        """Wait for the user. The unit is kept until it is confirmed dead, so slot and target
        are never freed while a process may still run."""
        job = replace(
            job,
            resume_stage=job.stage if job.stage in SLOT_STAGES else job.resume_stage,
            stage="user_wait",
            wait_reason=reason,
            error=error or reason,
            ended_at=self.now,
        )
        job = self._event(job, "parked", reason=reason)
        self._save(job)
        if job.unit:
            self._release(job)

    def _event(self, job: JobState, kind: str, **extra: object) -> JobState:
        event = {"source": "scan", "kind": kind, "at": self.now, "attempt": job.attempt}
        return replace(job, events=(*job.events, {**event, **extra}))


def _rank(job: JobState) -> tuple[float, str]:
    return job.last_progress_at, job.id


def _suspected_at(job: JobState) -> float:
    for event in reversed(job.events):
        if event.get("kind") == "stall_suspected":
            return float(event.get("at", 0.0))
    return 0.0


def _ended_at(job: JobState) -> float:
    """When the job ended: `ended_at`, else its latest event; infinity when neither is known,
    so a job without a time is never old."""
    if job.ended_at > 0:
        return job.ended_at
    times = [float(event["at"]) for event in job.events if event.get("at")]
    return max(times, default=float("inf"))


def _shared_target(job: JobState) -> bool:
    """A code job that builds a result works in its own worktree; every other job reads or
    writes the target folder itself, so two of them must not run on one target."""
    return not (job.review == "code" and job.review_target is None)


def _holds(job: JobState) -> bool:
    # Any recorded unit may still be running, whatever the stage says, so it holds.
    return bool(job.unit)


def _land_unit(job: JobState) -> bool:
    if job.attempt in (job.land_state.get("draft_unlocked"), job.land_state.get("unlocked")):
        # A draft CI wait, a post-merge CI wait without an install hook and an opted-in CI wait
        # hold no repository lock, so they must not hold the reservation.
        return False
    # A runner can set its next stage before its current unit drops the repository lock.
    for event in reversed(job.events):
        if event.get("source") == "scan" and event.get("kind") == "launched":
            if event.get("attempt") == job.attempt and event.get("stage"):
                return event["stage"] == "land"
            break
    # Without a launch record, keep a possibly live legacy reservation.
    return "land" in (job.stage, job.resume_stage) or bool(job.land_state.get("repository_key"))


def _lineage_stage(lineage: Lineage) -> str:
    """`done` for a hand-landed predecessor, else the stage of the job the id leads to."""
    if lineage.landed:
        return "done"
    return lineage.job.stage if lineage.job else "missing"


def _stacks_on(job: JobState, prior: JobState) -> bool:
    """A landing job may start on its base predecessor's accepted result before it merges."""
    return bool(
        _launch_stage(job) != "land"
        and job.land
        and prior.land
        and (
            job.workspace_state in {"prepared", "active"}
            or (prior.stage == "land" and not prior.land_state.get("S"))
        )
    )


def _launch_stage(job: JobState) -> str:
    if job.stage in SLOT_STAGES:
        return job.stage
    resume = job.resume_stage
    return resume if resume in SLOT_STAGES else "work"


def _is_gap(job: JobState) -> bool:
    return job.stage in SLOT_STAGES and bool(job.unit) and job.ended_at > 0


def _is_pending(job: JobState) -> bool:
    return job.stage == "queued" or (job.stage in SLOT_STAGES and not job.unit)


def _low_space(path: Path, floor: int) -> tuple[Path, int] | None:
    free = shutil.disk_usage(path).free
    return (path, free) if free < floor else None


def _has_started(job: JobState) -> bool:
    if job.attempt == 0:
        return False
    refused = None
    oldest = job.attempt + 1
    for event in reversed(job.events):
        if event.get("type") in {"worker_launch", "step_exit", "step_failed"}:
            return True  # Runner evidence survives a lost service acknowledgement.
        if event.get("source") != "scan":
            continue
        kind = event.get("kind")
        if kind in {"start_confirmed", "service_active"}:
            return True
        if kind == "start_failed":
            refused = event.get("attempt")
        elif kind == "launched" and isinstance(attempt := event.get("attempt"), int):
            oldest = attempt
            if not event.get("needs_ack") and refused != oldest:
                return True  # Older records did not store successful acknowledgements.
    return oldest > 1  # Preserve earlier legacy attempts without launch events.
