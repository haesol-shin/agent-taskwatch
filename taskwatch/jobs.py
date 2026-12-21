"""Durable job snapshots sharing the existing state lock and JSONL publication."""

import hashlib
import json
import math
import re
import string
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from types import MappingProxyType

from .job_env import validate_env
from .job_legacy import upgrade
from .job_store import Store, read_snapshot
from .job_types import CHOICES_FILE, builds_design, declares_choices
from .state import RecordError, State, _create_new, _make_dirs

STAGES = frozenset(
    {
        "queued",
        "work",
        "check",
        "review",
        "fix",
        "land",
        "approval_wait",
        "deliver_pending",
        "done",
        "user_wait",
        "cancelled",
    }
)
REVIEWS = frozenset({"code", "design", "source"})
# Records written before the field was renamed used `kind` with four values.
_OLD_KINDS = {"code": "code", "design": "design", "document": "source", "research": "source"}
MIN_REVIEWS = 1
MAX_REVIEWS = 5
DEFAULT_MAX_REVIEWS = 3
DEFAULT_MAX_CHECKS = 8
DEFAULT_CLEANUP_DAYS = 14
MAX_RECOVERIES = 3
MERGE_METHODS = ("squash", "merge")
MAX_CI_FIXES = 10

DEFAULT_BRANCH_PREFIX = "taskwatch/"
_PREFIX = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(/[A-Za-z0-9][A-Za-z0-9_-]*)*[/-]?")
# An omp model role, as the host and a job name it: a selector, never a model or command.
WORKER_ROLE = re.compile(r"@[a-z][a-z0-9_-]*")


def _freeze(value):
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def _json_value(value):
    if isinstance(value, Mapping):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_json_value(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class JobState:
    id: str
    receipt_key: str
    approval_source: str
    approval_scope: str
    prompt: str
    review: str
    target: str
    intent: str
    spec: str
    outputs: tuple[str, ...]
    check_command: tuple[str, ...]
    checklist: str
    progress: str
    inputs: Mapping[str, tuple[str, ...]]
    input_hashes: Mapping[str, str]
    predecessors: tuple[str, ...]
    expected_wait_seconds: int
    approval_required: bool
    stage: str = "queued"
    wait_reason: str = ""
    attempt: int = 0
    unit: str = ""
    boot_id: str = ""
    session_path: str = ""
    session_dir: str = ""
    workspace: str = ""
    started_at: float = 0.0
    ended_at: float = 0.0
    last_progress_at: float = 0.0
    progress_hash: str = ""
    evidence_at: float = 0.0
    stall_suspected: bool = False
    recoveries: int = 0
    # Review budget. `reviews_used` counts the attempts of the current cycle, the first review
    # included; each is reserved before it starts. `review_cycle_start` indexes `reviews`, and
    # `review_inflight` is the attempt holding a reservation whose review has not completed.
    max_reviews: int = DEFAULT_MAX_REVIEWS
    reviews_used: int = 0
    review_cycle_start: int = 0
    review_inflight: int = 0
    # Check budget. Every check step of the current cycle counts, the first included, and a
    # pass does not reset it; `check_cycle_start` indexes `checks`, so an explicit resume opens
    # a new budget without rewriting the records.
    max_checks: int = DEFAULT_MAX_CHECKS
    check_cycle_start: int = 0
    # A terminal HTTP 429 parks the saved stage until this epoch second; 0 is no deadline.
    retry_not_before: float = 0.0
    resume_stage: str = "work"
    events: tuple[Mapping, ...] = ()
    checks: tuple[Mapping, ...] = ()
    reviews: tuple[Mapping, ...] = ()
    fingerprint: str = ""
    basis: str = ""
    error: str = ""
    guideline_hashes: Mapping[str, str] | None = None
    deliveries: tuple[Mapping, ...] = ()
    notices: tuple[Mapping, ...] = ()
    # Set for a review-only job: {"files": [...]} relative to target, or {"commit": full sha}.
    review_target: Mapping | None = None
    # Code jobs. `base` is the optional starting commit or branch at submit and the commit
    # actually used once the work folder exists. The states are empty on older records.
    base: str = ""
    base_note: str = ""
    branch: str = ""
    base_predecessor: str = ""
    workspace_state: str = ""
    branch_state: str = ""
    # Set once the scan removed an old job's rebuildable folders: "<date> freed <n> bytes".
    deep_cleanup: str = ""
    # Code jobs. New submissions declare one complete-result publication unit:
    # [{"id", "base", "head"}]. Historical records may contain multiple units.
    # Their text files live in the job folder under pr/<id>/.
    public_text: tuple[Mapping, ...] = ()
    # Per unit: the shas of base, head and tree and the text fingerprint the last check saw.
    texts: Mapping[str, Mapping] = field(default_factory=dict)
    land: bool = False
    land_state: Mapping = field(default_factory=dict)
    # Landing flow, frozen at submit from the host setting of the target repository and a
    # per-submission override. `ci_before_review` opens a draft PR and waits for CI first;
    # `merge_method` is squash or merge; `ci_fix_max` bounds fix rounds per publication.
    ci_before_review: bool = False
    merge_method: str = "squash"
    ci_fix_max: int = 2
    # Code jobs: "full" answers every spec heading, "task_file" only SPEC_TASK_FILE_HEADINGS.
    spec_mode: str = "full"
    # Attempts already present when upgrading pre-print records remain RPC.
    legacy_worker_attempt: int = 0
    # The omp model role the job's work and fix launch with, frozen at submit. Empty keeps the
    # host command as written.
    worker_role: str = ""
    # The worker mode the submission named, frozen with the job. Empty follows the host
    # `worker_mode` as before; a named mode never falls back to the other one.
    worker_mode: str = ""
    # The review mode the submission named, frozen with the job. Empty follows the host
    # `review_mode` as before; a named mode never falls back to the other one.
    review_mode: str = ""
    # Code jobs: the host setup steps of the target repository, frozen when the worktree is
    # prepared: [{"cwd", "argv"}]. Empty runs nothing.
    setup_steps: tuple[Mapping, ...] = ()

    def __post_init__(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            if isinstance(value, (Mapping, list, tuple)):
                object.__setattr__(self, item.name, _freeze(value))

    def to_json(self) -> dict:
        return {field.name: _json_value(getattr(self, field.name)) for field in fields(self)}


@dataclass(frozen=True, slots=True)
class JobConfig:
    slots: int = 2
    stall_seconds: int = 1800
    omp_command: tuple[str, ...] = ("omp",)
    rpc_timeout: int = 3600
    # Landing starts every git and gh command under this limit; a timeout still stops.
    land_command_timeout: int = 300
    deliver_command: tuple[str, ...] = ("false", "{message}")
    review_command: tuple[str, ...] | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    branch_prefix: str = DEFAULT_BRANCH_PREFIX
    bullet_one_line: bool = False
    language: str | None = None  # None: the card is written in the language of the intent
    review_mode: str = "rpc"  # "print": the review command runs once per review, not over RPC
    max_reviews: int = DEFAULT_MAX_REVIEWS  # reviews per cycle, the first included
    install_command: tuple[str, ...] | None = None
    worker_mode: str = "rpc"
    worker_command: tuple[str, ...] | None = None
    worker_roles: tuple[str, ...] | None = None
    private_tmp: bool = True
    install_commands: Mapping[str, tuple[str, ...]] | None = None
    review_bots: Mapping[str, tuple[str, ...]] | None = None
    review_bot_wait: int = 600
    land_base_update: bool = True
    check_slots: int | None = None  # None: every check command may run at once
    # Per repository identity; a submission may override each value. Omitted keeps today's
    # order, a squash merge and two CI fix rounds.
    ci_before_review: Mapping[str, bool] | None = None
    merge_method: Mapping[str, str] | None = None
    ci_fix_max: Mapping[str, int] | None = None
    max_checks: int = DEFAULT_MAX_CHECKS  # check steps per cycle, the first included
    # The argv of a print review on a host whose `review_mode` is rpc; with a print host,
    # `review_command` is the print command.
    print_review_command: tuple[str, ...] | None = None
    # Per repository identity: steps that run in a new job worktree before the worker starts.
    worktree_setup_commands: Mapping[str, tuple[Mapping, ...]] | None = None
    heavy_commands: tuple[str, ...] | None = None
    # Per repository identity: the reviewed landing releases the repository lock during its
    # CI wait when no other landing job changes the same files. Omitted keeps the lock held.
    land_concurrent_ci: Mapping[str, bool] | None = None
    # Per repository identity: a base conflict at landing returns to fix in the same job and
    # CHANGELOG merges follow the committed attributes. Omitted keeps the owner stop.
    land_conflict_fix: Mapping[str, bool] | None = None
    # Per repository identity: "infra" reruns a failed CI only after a runner failure and sends
    # a failed workflow step straight to fix. Omitted keeps a rerun of every failed run.
    ci_rerun: Mapping[str, str] | None = None
    # Per repository identity: round 1 of a code job whose diff cannot alter behavior gets a
    # short review. Omitted keeps a full review.
    short_review: Mapping[str, bool] | None = None
    # Days after a job ends before the scan removes its build folders and code copies.
    cleanup_days: int = DEFAULT_CLEANUP_DAYS

    def __post_init__(self) -> None:
        for name in (
            "review_bots",
            "ci_before_review",
            "merge_method",
            "ci_fix_max",
            "worktree_setup_commands",
            "land_concurrent_ci",
            "land_conflict_fix",
            "ci_rerun",
            "short_review",
        ):
            if getattr(self, name) is not None:
                object.__setattr__(self, name, _freeze(getattr(self, name)))


COMMIT_RULES = ("bullet_one_line",)
LANGUAGES = ("en", "ko")  # the keys of `brief.LABELS`
LANGUAGE_NAMES = {"en": "English", "ko": "Korean"}
REVIEW_MODES = ("rpc", "print")


def _review_mode(obj: dict) -> str:
    mode = obj.get("review_mode", "rpc")
    if mode not in REVIEW_MODES:
        raise ValueError(f"review_mode must be one of: {', '.join(REVIEW_MODES)}")
    if mode == "print" and "review_command" not in obj:
        raise ValueError("review_mode print needs review_command")
    return mode


def _print_review_command(obj: dict, review_mode: str) -> tuple[str, ...] | None:
    if "print_review_command" not in obj:
        return None
    _strings(obj["print_review_command"], "print_review_command", nonempty=True)
    if review_mode == "print":
        raise ValueError("print_review_command needs a host review_mode rpc; use review_command")
    return tuple(obj["print_review_command"])


def _max_reviews(value: object) -> int:
    if type(value) is not int or not MIN_REVIEWS <= value <= MAX_REVIEWS:
        raise ValueError(f"max_reviews must be an integer from {MIN_REVIEWS} to {MAX_REVIEWS}")
    return value


def _install_command(value: object) -> tuple[str, ...] | None:
    """Validate host argv templates without interpreting shell syntax."""
    if value is None:
        return None
    _strings(value, "install_command", nonempty=True)
    if Path(value[0]).name in {"sh", "bash", "dash", "zsh", "fish", "csh", "ksh"}:
        raise ValueError("install_command must invoke an executable directly, not a shell")
    placeholders = []
    try:
        for argument in value:
            for _, name, spec, conversion in string.Formatter().parse(argument):
                if name is not None:
                    if name not in {"sha", "target"} or spec or conversion:
                        raise ValueError("install_command accepts only {sha} and {target}")
                    placeholders.append(name)
    except ValueError as exc:
        raise ValueError(f"invalid install_command template: {exc}") from exc
    if "sha" not in placeholders:
        raise ValueError("install_command requires a full {sha} placeholder")
    return tuple(value)


def _install_commands(value: object) -> Mapping[str, tuple[str, ...]] | None:
    from . import forge

    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("install_commands must be an object of repository identities to argv")
    commands = {}
    for key, command in value.items():
        try:
            host = key.split("/", 1)[0].lower()
            identity = "/".join(forge.parse_origin(f"https://{key}", (host,))).lower()
            if identity != key.lower() or identity in commands:
                raise ValueError("noncanonical or duplicate repository identity")
            argv = _install_command(command)
            if argv is None:
                raise ValueError("entry must be a nonempty argv")
        except (ValueError, forge.ForgeError) as exc:
            raise ValueError(f"invalid install_commands entry {key!r}: {exc}") from exc
        commands[identity] = argv
    return MappingProxyType(commands)


def _worktree_setup_commands(value: object) -> Mapping[str, tuple[Mapping, ...]] | None:
    from . import forge

    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(
            "worktree_setup_commands must be an object of repository identities to step lists"
        )
    commands = {}
    for key, steps in value.items():
        try:
            host = key.split("/", 1)[0].lower()
            identity = "/".join(forge.parse_origin(f"https://{key}", (host,))).lower()
            if identity != key.lower() or identity in commands:
                raise ValueError("noncanonical or duplicate repository identity")
            if not isinstance(steps, list) or not steps:
                raise ValueError("entry must be a nonempty list of steps")
            parsed = []
            for step in steps:
                if not isinstance(step, dict) or set(step) - {"argv", "cwd"} or "argv" not in step:
                    raise ValueError("a step is an object with argv and an optional cwd")
                _strings(step["argv"], "argv", nonempty=True)
                if "cwd" in step:
                    _relative(step["cwd"], "cwd")
                parsed.append({"cwd": step.get("cwd", ""), "argv": list(step["argv"])})
        except (ValueError, forge.ForgeError) as exc:
            raise ValueError(f"invalid worktree_setup_commands entry {key!r}: {exc}") from exc
        commands[identity] = parsed
    return commands


def _review_bots(value: object) -> Mapping[str, tuple[str, ...]] | None:
    from . import forge

    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("review_bots must be an object of repository identities to app slugs")
    bots = {}
    for key, apps in value.items():
        try:
            host = key.split("/", 1)[0].lower()
            identity = "/".join(forge.parse_origin(f"https://{key}", (host,))).lower()
            if identity != key.lower() or identity in bots:
                raise ValueError("noncanonical or duplicate repository identity")
            if not isinstance(apps, list) or not apps:
                raise ValueError("entry must be a nonempty list of app slugs")
            if any(
                not isinstance(app, str) or not re.fullmatch(r"[a-z0-9-]+", app) for app in apps
            ):
                raise ValueError("app slugs must match [a-z0-9-]+")
        except (ValueError, forge.ForgeError) as exc:
            raise ValueError(f"invalid review_bots entry {key!r}: {exc}") from exc
        bots[identity] = tuple(apps)
    return MappingProxyType(bots)


def _repository_settings(value: object, label: str, check) -> Mapping | None:
    """An object from canonical repository identity to one validated value."""
    from . import forge

    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object of repository identities to values")
    settings = {}
    for key, item in value.items():
        try:
            host = key.split("/", 1)[0].lower()
            identity = "/".join(forge.parse_origin(f"https://{key}", (host,))).lower()
            if identity != key.lower() or identity in settings:
                raise ValueError("noncanonical or duplicate repository identity")
            settings[identity] = check(item)
        except (ValueError, forge.ForgeError) as exc:
            raise ValueError(f"invalid {label} entry {key!r}: {exc}") from exc
    return MappingProxyType(settings)


def _flow_order(value: object) -> bool:
    if type(value) is not bool:
        raise ValueError("ci_before_review must be true or false")
    return value


def _land_concurrent_ci(value: object) -> bool:
    if type(value) is not bool:
        raise ValueError("land_concurrent_ci must be true or false")
    return value


def _land_conflict_fix(value: object) -> bool:
    if type(value) is not bool:
        raise ValueError("land_conflict_fix must be true or false")
    return value


def _short_review(value: object) -> bool:
    if type(value) is not bool:
        raise ValueError("short_review must be true or false")
    return value


CI_RERUN_RULES = ("failed", "infra")


def _ci_rerun(value: object) -> str:
    if value not in CI_RERUN_RULES:
        raise ValueError(f"ci_rerun must be one of: {', '.join(CI_RERUN_RULES)}")
    return value


def _merge_method(value: object) -> str:
    if value not in MERGE_METHODS:
        raise ValueError(f"merge_method must be one of: {', '.join(MERGE_METHODS)}")
    return value


def _ci_fix_max(value: object) -> int:
    if type(value) is not int or not 0 <= value <= MAX_CI_FIXES:
        raise ValueError(f"ci_fix_max must be an integer from 0 to {MAX_CI_FIXES}")
    return value


def _review_bot_wait(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("review_bot_wait must be a positive integer")
    return value


def _check_slots(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("check_slots must be a positive integer")
    return value


def _heavy_commands(obj: dict, check_slots: int | None) -> tuple[str, ...] | None:
    if "heavy_commands" not in obj:
        return None
    names = obj["heavy_commands"]
    _strings(names, "heavy_commands", nonempty=True)
    if any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*", name) for name in names):
        raise ValueError("heavy_commands needs bare command names")
    if check_slots is None:
        raise ValueError("heavy_commands requires check_slots")
    return tuple(dict.fromkeys(names))


def _cleanup_days(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("cleanup_days must be a positive integer")
    return value


def _max_checks(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("max_checks must be a positive integer")
    return value


def _land_command_timeout(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("land_command_timeout must be a positive integer")
    return value


def _land_base_update(value: object) -> bool:
    if type(value) is not bool:
        raise ValueError("land_base_update must be true or false")
    return value


def _worker_roles(value: object) -> tuple[str, ...] | None:
    """The roles a job may name; absent and empty both allow none."""
    if value is None:
        return None
    _strings(value, "worker_roles")
    for role in value:
        if not WORKER_ROLE.fullmatch(role):
            raise ValueError(f"worker_roles entries must match {WORKER_ROLE.pattern}: {role}")
    return tuple(value)


def load_job_config(root: Path) -> JobConfig:
    path = root / "taskwatch" / "jobs-config.json"
    obj = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(obj, dict) or set(obj) - {
        "review_command",
        "print_review_command",
        "env",
        "branch_prefix",
        "commit_rules",
        "language",
        "review_mode",
        "max_reviews",
        "worker_mode",
        "worker_command",
        "worker_roles",
        "install_command",
        "install_commands",
        "private_tmp",
        "review_bots",
        "review_bot_wait",
        "land_base_update",
        "land_command_timeout",
        "check_slots",
        "heavy_commands",
        "ci_before_review",
        "merge_method",
        "ci_fix_max",
        "max_checks",
        "worktree_setup_commands",
        "land_concurrent_ci",
        "land_conflict_fix",
        "ci_rerun",
        "short_review",
        "cleanup_days",
    } != {
        "version",
        "slots",
        "stall_seconds",
        "omp_command",
        "rpc_timeout",
        "deliver_command",
    }:
        raise ValueError(
            "jobs config needs version, slots, stall_seconds, omp_command, rpc_timeout, "
            "deliver_command"
        )
    if type(obj["version"]) is not int or obj["version"] != 1:
        raise ValueError("unknown jobs config version")
    for key in ("slots", "stall_seconds", "rpc_timeout"):
        if type(obj[key]) is not int or obj[key] < 1:
            raise ValueError(f"{key} must be a positive integer")
    _strings(obj["omp_command"], "omp_command", nonempty=True)
    if "review_command" in obj:
        _strings(obj["review_command"], "review_command", nonempty=True)
    if "worker_command" in obj:
        _strings(obj["worker_command"], "worker_command", nonempty=True)
    worker_mode = obj.get("worker_mode", "rpc")
    if worker_mode not in ("rpc", "print"):
        raise ValueError("worker_mode must be one of: rpc, print")
    if worker_mode == "print" and "worker_command" not in obj:
        raise ValueError("worker_mode print needs worker_command")
    env = validate_env(obj["env"]) if "env" in obj else {}
    prefix = obj.get("branch_prefix", DEFAULT_BRANCH_PREFIX)
    if not isinstance(prefix, str) or not _PREFIX.fullmatch(prefix):
        raise ValueError("branch_prefix must be letters, digits, '_' and '-' parts joined by '/'")
    rules = obj.get("commit_rules", {})
    if not isinstance(rules, dict) or set(rules) - set(COMMIT_RULES):
        raise ValueError(
            f"commit_rules is an object with only these keys: {', '.join(COMMIT_RULES)}"
        )
    if any(type(value) is not bool for value in rules.values()):
        raise ValueError("commit_rules values must be true or false")
    language = obj.get("language")
    if "language" in obj and language not in LANGUAGES:
        raise ValueError(f"language must be one of: {', '.join(LANGUAGES)}")
    review_mode = _review_mode(obj)
    print_review_command = _print_review_command(obj, review_mode)
    max_reviews = _max_reviews(obj["max_reviews"]) if "max_reviews" in obj else DEFAULT_MAX_REVIEWS
    install = _install_command(obj.get("install_command"))
    private_tmp = obj.get("private_tmp", True)
    if type(private_tmp) is not bool:
        raise ValueError("private_tmp must be true or false")
    review_bot_wait = _review_bot_wait(obj.get("review_bot_wait", 600))
    land_base_update = _land_base_update(obj.get("land_base_update", True))
    land_command_timeout = _land_command_timeout(obj.get("land_command_timeout", 300))
    check_slots = _check_slots(obj["check_slots"]) if "check_slots" in obj else None
    max_checks = _max_checks(obj["max_checks"]) if "max_checks" in obj else DEFAULT_MAX_CHECKS
    ci_before_review = _repository_settings(
        obj.get("ci_before_review"), "ci_before_review", _flow_order
    )
    merge_method = _repository_settings(obj.get("merge_method"), "merge_method", _merge_method)
    ci_fix_max = _repository_settings(obj.get("ci_fix_max"), "ci_fix_max", _ci_fix_max)
    _strings(obj["deliver_command"], "deliver_command", nonempty=True)
    command = obj["deliver_command"]
    if command.count("{message}") != 1 or any(
        "{message}" in part and part != "{message}" for part in command
    ):
        raise ValueError("deliver_command needs exactly one whole-argument {message}")
    return JobConfig(
        obj["slots"],
        obj["stall_seconds"],
        tuple(obj["omp_command"]),
        obj["rpc_timeout"],
        land_command_timeout,
        tuple(command),
        tuple(obj["review_command"]) if "review_command" in obj else None,
        env,
        prefix,
        rules.get("bullet_one_line", False),
        language,
        review_mode,
        max_reviews,
        install,
        worker_mode,
        tuple(obj["worker_command"]) if "worker_command" in obj else None,
        _worker_roles(obj.get("worker_roles")),
        private_tmp,
        _install_commands(obj["install_commands"]) if "install_commands" in obj else None,
        _review_bots(obj.get("review_bots")),
        review_bot_wait,
        land_base_update,
        check_slots,
        ci_before_review,
        merge_method,
        ci_fix_max,
        max_checks,
        print_review_command,
        _worktree_setup_commands(obj.get("worktree_setup_commands")),
        _heavy_commands(obj, check_slots),
        _repository_settings(
            obj.get("land_concurrent_ci"), "land_concurrent_ci", _land_concurrent_ci
        ),
        _repository_settings(obj.get("land_conflict_fix"), "land_conflict_fix", _land_conflict_fix),
        _repository_settings(obj.get("ci_rerun"), "ci_rerun", _ci_rerun),
        _repository_settings(obj.get("short_review"), "short_review", _short_review),
        _cleanup_days(obj.get("cleanup_days", DEFAULT_CLEANUP_DAYS)),
    )


def _digest(obj: dict) -> str:
    data = json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True, slots=True)
class Lineage:
    """Where a predecessor id leads. `job` is the live job it reaches, or the cancelled job a
    plain cancel left; `landed` is the commit that replaced a hand-landed one."""

    id: str
    job: JobState | None
    landed: str = ""


def cancel_link(job: JobState) -> Mapping:
    """The link the last `cancel` event of a cancelled job carries; empty for a plain cancel."""
    if job.stage != "cancelled":
        return {}
    event = next((e for e in reversed(job.events) if e.get("type") == "cancel"), {})
    landed, successor = event.get("landed_as"), event.get("superseded_by")
    if isinstance(landed, str) and re.fullmatch(r"[0-9a-f]{40}", landed):
        return {"landed_as": landed}
    if isinstance(successor, str) and successor:
        return {"superseded_by": successor}
    return {}


def follow_links(identifier: str, get: Callable[[str], JobState | None]) -> Lineage:
    """The one place a predecessor id is followed through `cancel` links to its live job.

    A superseded job leads to its replacement, again and again; a hand-landed one ends the walk
    as done. A plain cancel, a missing job and a loop stop at the last id reached, so the
    caller sees a blocked predecessor as it always has."""
    seen: set[str] = set()
    while True:
        job = get(identifier)
        seen.add(identifier)
        if job is None:
            return Lineage(identifier, None)
        link = cancel_link(job)
        if "landed_as" in link:
            return Lineage(identifier, job, link["landed_as"])
        successor = link.get("superseded_by", "")
        if not successor or successor in seen:
            return Lineage(identifier, job)
        identifier = successor


def supersede_problem(job: JobState, successor: str, existing: Mapping[str, JobState]) -> str:
    """Why `successor` cannot replace `job`, or an empty string."""
    replacement = existing.get(successor)
    if replacement is None:
        return f"superseding job {successor} does not exist"
    if replacement.target != job.target:
        return f"superseding job {successor} has a different target"
    seen: set[str] = set()
    while successor and successor not in seen:
        if successor == job.id:
            return f"job {job.id} would supersede itself"
        seen.add(successor)
        step = existing.get(successor)
        successor = cancel_link(step).get("superseded_by", "") if step else ""
    return ""


class Jobs:
    def __init__(self, root: Path) -> None:
        self.state = State(root.resolve())
        self._store = Store(self.state.dir)

    def folder(self, job: JobState) -> Path:
        return self.state.dir / "jobs" / job.id

    def load(self) -> dict[str, JobState]:
        with self.state.lock():
            index = self._store.prepare(time.time())
            return {
                ident: decode_job(read_snapshot(self.state.dir, ident, receipt)["job"])
                for ident, receipt in index["receipts"].items()
            }

    def save(self, job: JobState, now: float) -> None:
        with self.state.lock():
            self._store.save(job.to_json(), now)

    def submit(self, payload: dict, now: float | None = None) -> JobState:
        now = time.time() if now is None else now
        if not isinstance(payload, dict) or not isinstance(payload.get("receipt_key"), str):
            raise ValueError("submit needs a receipt_key")
        with self.state.lock():
            existing = self.load()
            for job in existing.values():
                if job.receipt_key == payload["receipt_key"]:
                    return job
            data = _submission(payload)
            host = _host_config(self.state.root)
            data.setdefault("max_reviews", host.max_reviews)
            data.setdefault("max_checks", host.max_checks)
            if data.get("land"):
                identity = origin_identity(data["target"])
                data.setdefault(
                    "ci_before_review", bool((host.ci_before_review or {}).get(identity, False))
                )
                data.setdefault("merge_method", (host.merge_method or {}).get(identity, "squash"))
                data.setdefault("ci_fix_max", (host.ci_fix_max or {}).get(identity, 2))
            _worker_mode_allowed(data, host)
            _review_mode_allowed(data, host)
            _worker_role_allowed(data, host)
            _resolve_receipt_tokens(data, existing, host.branch_prefix)
            _public_text_base(data, existing)
            data.update(id=uuid.uuid4().hex, last_progress_at=now)
            self._copy_inputs(data)
            job = JobState(**data)
            self.save(job, now)
            return job

    def _copy_inputs(self, job: dict) -> None:
        directory = self.state.dir / "jobs" / job["id"] / "inputs"
        _make_dirs(directory)
        hashes = {}
        for role, sources in {
            "intent": [job["intent"]],
            "spec": [job["spec"]],
            **job["inputs"],
        }.items():
            copied = []
            for index, source in enumerate(sources):
                data = Path(source).read_bytes()
                dest = directory / f"{role}-{index}.txt"
                _create_new(dest, data, 0o600)
                hashes[str(dest)] = hashlib.sha256(data).hexdigest()
                copied.append(str(dest))
            if role in {"intent", "spec"}:
                job[role] = copied[0]
            else:
                job["inputs"][role] = copied
        job["input_hashes"] = hashes

    def verify_inputs(self, job: JobState) -> None:
        for name, digest in job.input_hashes.items():
            if hashlib.sha256(Path(name).read_bytes()).hexdigest() != digest:
                raise ValueError("copied input does not match its hash")

    def amend(
        self, job_id: str, document: object, reason: str, now: float | None = None
    ) -> JobState:
        """Change the approved plan of a job in place; see docs/configuration.md#amend.

        The new files are versioned copies beside the old ones, `input_hashes` follows them and
        one `amend` event records the change. The review and check counters are never written.
        """
        now = time.time() if now is None else now
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("amend needs a reason")
        with self.state.lock():
            existing = self.load()
            job = existing.get(job_id)
            if job is None:
                raise ValueError(f"unknown job: {job_id}")
            _amend_stage(job)
            folder = self.folder(job)
            keys = _amend_keys(document)
            texts = _amend_texts(job, folder, keys)
            prompt = _amend_prompt(job, keys)
            predecessors = _amend_predecessors(job, keys, existing)
            if not (texts or prompt is not None or predecessors is not None):
                raise ValueError("the amendment changes nothing")
            seq = _amend_seq(job, folder / "inputs")
            written = _amend_write(folder / "inputs", seq, texts)
            plan = _amend_apply(job, written, prompt, predecessors)
            fence = _amend_fence(job, set(plan["changes"]), seq, now, reason)
            event = {
                "type": "amend",
                "at": now,
                "seq": seq,
                "reason": reason,
                "stage_before": job.stage,
                "stage_after": fence["fields"].get("stage", job.stage),
                "changes": plan["changes"],
                **fence["event"],
            }
            events = [*job.events, event]
            if fence["fields"].get("wait_reason"):
                events.append(
                    {"at": now, "type": "user_wait", "reason": fence["fields"]["wait_reason"]}
                )
            amended = replace(job, **plan["fields"], **fence["fields"], events=tuple(events))
            self.save(amended, now)
            return amended


AMEND_KEYS = ("spec", "intent", "prompt", "inputs", "predecessors")
# The approved scope: `wait` and `approve --scope` change it, `amend` never does.
_AMEND_SCOPE = frozenset(
    {
        "approval_scope",
        "target",
        "outputs",
        "check_command",
        "land",
        "base",
        "public_text",
        "max_reviews",
        "worker_role",
        "worker_mode",
        "review_mode",
    }
)
_AMEND_STAGES = frozenset({"queued", "approval_wait", "work", "check", "review", "fix", "land"})
# Changed keys that the worker's result depends on; a review input does not.
_AMEND_WORK = frozenset({"spec", "intent", "prompt", "inputs.work"})


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _amend_stage(job: JobState) -> None:
    if job.land_state.get("S") or job.land_state.get("merge_intent"):
        raise ValueError("a merge is already recorded; a later change is new work")
    if job.stage not in _AMEND_STAGES and job.stage != "user_wait":
        raise ValueError(f"a job in {job.stage} cannot be amended; a later change is new work")


def _amend_keys(document: object) -> dict:
    if not isinstance(document, dict) or not document:
        raise ValueError(f"amend needs a JSON object with some of: {', '.join(AMEND_KEYS)}")
    refused = sorted(document.keys() & _AMEND_SCOPE)
    if refused:
        raise ValueError(
            f"{', '.join(refused)} belongs to the approved scope and cannot be amended; "
            "change the scope with `wait` and `approve --scope`"
        )
    unknown = sorted(document.keys() - set(AMEND_KEYS))
    if unknown:
        raise ValueError(
            f"amend does not accept {', '.join(unknown)}; it takes {', '.join(AMEND_KEYS)}"
        )
    return document


def _amend_source(folder: Path, source: object, label: str) -> bytes:
    """The caller's file, read the way submit reads it, never one inside the job folder."""
    if not isinstance(source, str) or not source.strip():
        raise ValueError(f"{label} must be a file path")
    path = Path(source)
    if path.resolve().is_relative_to(folder.resolve()):
        raise ValueError(f"{label} must not be a file inside the job folder")
    return path.read_bytes()


def _role_paths(job: JobState, role: str) -> list[str]:
    if role in {"intent", "spec"}:
        return [getattr(job, role)]
    return list(job.inputs.get(role, ()))


def _amend_texts(job: JobState, folder: Path, keys: dict) -> dict[str, list[bytes]]:
    """The contents that replace a role (`intent`, `spec`, `work`, `review`), validated; a role
    whose content did not change is left out."""
    texts = {
        role: [_amend_source(folder, keys[role], role)]
        for role in ("intent", "spec")
        if role in keys
    }
    if "inputs" in keys:
        inputs = keys["inputs"]
        if not isinstance(inputs, dict) or not inputs or inputs.keys() - {"work", "review"}:
            raise ValueError("inputs must map work/review to file lists")
        for role, paths in inputs.items():
            _strings(paths, role)
            texts[role] = [_amend_source(folder, path, role) for path in paths]
    if "spec" in texts and job.review in SPEC_REVIEWS and job.review_target is None:
        _spec_template(texts["spec"][0].decode("utf-8"), job.spec_mode)
    return {
        role: blobs
        for role, blobs in texts.items()
        if [_sha(blob) for blob in blobs]
        != [job.input_hashes[path] for path in _role_paths(job, role)]
    }


def _amend_prompt(job: JobState, keys: dict) -> str | None:
    if "prompt" not in keys:
        return None
    if not isinstance(keys["prompt"], str) or not keys["prompt"].strip():
        raise ValueError("prompt must be nonempty text")
    return keys["prompt"] if keys["prompt"] != job.prompt else None


def _amend_predecessors(
    job: JobState, keys: dict, existing: Mapping[str, JobState]
) -> list[str] | None:
    """The resolved predecessor ids, only before the job's first launch."""
    if "predecessors" not in keys:
        return None
    if job.attempt:
        raise ValueError("predecessors can change only before the job's first launch")
    _strings(keys["predecessors"], "predecessors")
    data = {"predecessors": list(keys["predecessors"])}
    _resolve_receipt_tokens(data, existing, DEFAULT_BRANCH_PREFIX)
    resolved = data["predecessors"]
    if job.base_predecessor and job.base_predecessor not in resolved:
        raise ValueError(f"predecessors must keep the base predecessor {job.base_predecessor}")
    if any(_depends_on(existing, ident, job.id) for ident in resolved):
        raise ValueError("predecessors would make the job wait for itself")
    return resolved if resolved != list(job.predecessors) else None


def _depends_on(existing: Mapping[str, JobState], start: str, target: str) -> bool:
    """Whether `start` is `target` or waits, through predecessors, for it."""
    seen: set[str] = set()
    pending = [start]
    while pending:
        ident = pending.pop()
        if ident == target:
            return True
        if ident not in seen and ident in existing:
            seen.add(ident)
            pending.extend(existing[ident].predecessors)
    return False


def _amend_seq(job: JobState, directory: Path) -> int:
    """One more than the amendments recorded, skipping a number an interrupted amend left files
    for: the copies are written before the record."""
    seq = 1 + sum(event.get("type") == "amend" for event in job.events)
    while any(directory.glob(f"*.a{seq}.txt")):
        seq += 1
    return seq


def _amend_write(directory: Path, seq: int, texts: dict[str, list[bytes]]) -> dict[str, list]:
    """Versioned copies, O_EXCL and fsynced; the old copies stay."""
    written: dict[str, list] = {}
    for role, blobs in texts.items():
        written[role] = []
        for index, data in enumerate(blobs):
            dest = directory / f"{role}-{index}.a{seq}.txt"
            _create_new(dest, data, 0o600)
            written[role].append((str(dest), _sha(data)))
    return written


def _amend_apply(job: JobState, written: dict, prompt: str | None, predecessors) -> dict:
    """The record fields the new content changes, and one old and new sha256 per changed key."""
    hashes = dict(job.input_hashes)
    inputs = {role: list(paths) for role, paths in job.inputs.items()}
    fields_: dict = {}
    changes: dict = {}
    for role, entries in written.items():
        old_paths = _role_paths(job, role)
        old = [hashes.pop(path) for path in old_paths]
        new = [digest for _, digest in entries]
        hashes.update(dict(entries))
        if role in {"intent", "spec"}:
            fields_[role] = entries[0][0]
            changes[role] = {
                "old": old[0],
                "new": new[0],
                "old_path": old_paths[0],
                "new_path": entries[0][0],
            }
        else:
            inputs[role] = [path for path, _ in entries]
            changes[f"inputs.{role}"] = {
                "old": _digest(old),
                "new": _digest(new),
                "paths": inputs[role],
            }
    if prompt is not None:
        fields_["prompt"] = prompt
        changes["prompt"] = {"old": _sha(job.prompt.encode()), "new": _sha(prompt.encode())}
    if predecessors is not None:
        fields_["predecessors"] = tuple(predecessors)
        changes["predecessors"] = {
            "old": _digest(list(job.predecessors)),
            "new": _digest(predecessors),
            "ids": predecessors,
        }
    return {"fields": {**fields_, "inputs": inputs, "input_hashes": hashes}, "changes": changes}


def _amend_fence(job: JobState, changed: set[str], seq: int, now: float, reason: str) -> dict:
    """Where an amended job goes. A step that is queued, waiting for approval or stopped keeps
    its place. Any other step is fenced: `ended_at` closes its attempt for the runner's
    compare-and-set and the scan stops its unit before the next launch, the path a step takes
    when it hands over to the next one. Review counters are never touched, and a job that must go
    back to `fix` or `check` with no review left stops instead of extending the limit."""
    stage = job.stage
    if stage in {"queued", "approval_wait", "user_wait"}:
        return {"fields": {}, "event": {}}
    event: dict = {}
    land: dict = {}
    published = False
    if stage == "land":
        from .job_land import amend_return, is_published

        published = is_published(job.land_state)
        state: dict = {}
        if published:
            state, record = amend_return(job.land_state, f"amended: {reason[:500]}")
            event["return"] = {key: record[key] for key in ("reason", "pr", "round")}
        land = {"land_state": state}
    if job.review_target is not None:
        target = "review"
    elif stage in {"work", "fix"}:
        target = stage
    else:
        target = "fix" if published or changed & _AMEND_WORK else "check"
    route = {"stage": target, "resume_stage": target, "ended_at": now, **land}
    if stage == "review":
        route["review_inflight"] = 0
    if target != "work" and job.reviews_used >= job.max_reviews:
        route.update(
            stage="user_wait",
            wait_reason="amend_review_exhausted",
            error=(
                f"amendment {seq} sends the job back to {target}, but all {job.max_reviews} "
                "reviews of this cycle are spent; the limit is not extended. Resume to open a new "
                "review cycle"
            ),
        )
    return {"fields": route, "event": event}


def _strings(value: object, label: str, *, nonempty: bool = False) -> None:
    if not isinstance(value, list) or (nonempty and not value):
        raise ValueError(f"{label} must be {'a nonempty' if nonempty else 'a'} list")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError(f"{label} needs nonempty strings")


def _relative(value: object, label: str) -> None:
    if not isinstance(value, str) or not value or Path(value).is_absolute():
        raise ValueError(f"{label} must be a relative path")
    if ".." in Path(value).parts or value == ".":
        raise ValueError(f"{label} must stay in the workspace")


_COMMON_FIELDS = {
    "receipt_key",
    "approval_source",
    "approval_scope",
    "prompt",
    "review",
    "target",
    "intent",
    "spec",
}
_WORK_FIELDS = {"outputs", "check_command", "checklist", "progress"}
_OPTIONAL_FIELDS = {
    "inputs",
    "predecessors",
    "expected_wait_seconds",
    "approval_required",
    "base",
    "max_reviews",
    "public_text",
    "land",
    "spec_mode",
    "worker_role",
    "worker_mode",
    "review_mode",
    "ci_before_review",
    "merge_method",
    "ci_fix_max",
}
UNIT_FILES = ("title.txt", "body.md", "commit.txt")
# Optional public_text key: the repository requires the squash commit body to be blank.
BLANK_SQUASH_BODY = "blank_squash_body"
_UNIT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")

# The headings of docs/spec-template.md. A code or design job's spec answers each one, or says
# `n/a: <reason>`; a source job and a review-only job have no design to question.
SPEC_REVIEWS = frozenset({"code", "design"})
SPEC_HEADINGS = (
    "Purpose and cause",
    "Options and common practice",
    "Homes",
    "Overlaps",
    "Stable text",
    "Needed now",
    "Repeated judgments",
    "Owner decisions and asks",
    "Other users",
    "Writer choices",
    "Writes outside the workspace",
    "Units",
    "Public text",
)
# A spec_mode "task_file" job comes from a task file that already settled the rest.
SPEC_MODES = ("full", "task_file")
SPEC_TASK_FILE_HEADINGS = (
    "Purpose and cause",
    "Owner decisions and asks",
    "Writes outside the workspace",
    "Public text",
)
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_HEADING_LINE = re.compile(r"^##[ \t]+(.+?)[ \t]*$", re.MULTILINE)


def spec_sections(text: str) -> dict[str, str]:
    """The `## ` sections of a spec, comments removed. A repeated heading keeps its first body."""
    parts = _HEADING_LINE.split(_COMMENT.sub("", text))
    sections: dict[str, str] = {}
    for name, body in zip(parts[1::2], parts[2::2], strict=True):
        sections.setdefault(name, body.strip())
    return sections


def spec_problems(text: str, mode: str = "full") -> list[str]:
    sections = spec_sections(text)
    problems = []
    for name in SPEC_TASK_FILE_HEADINGS if mode == "task_file" else SPEC_HEADINGS:
        body = sections.get(name)
        if body is None:
            problems.append(f"missing heading: {name}")
        elif not body:
            problems.append(f"empty heading: {name}")
        elif re.match(r"n/a(?!\w)", body, re.IGNORECASE) and not re.match(
            r"n/a:\s*\S", body, re.IGNORECASE
        ):
            problems.append(f"n/a needs a reason, `n/a: <reason>`: {name}")
    return problems


def _spec_template(text: str, mode: str) -> None:
    problems = spec_problems(text, mode)
    if problems:
        raise ValueError(f"the spec does not follow docs/spec-template.md: {'; '.join(problems)}")


def _spec_mode_field(data: dict, review_only: bool) -> None:
    if "spec_mode" in data and (data["review"] != "code" or review_only):
        raise ValueError("spec_mode applies only to code jobs that build a result")
    data.setdefault("spec_mode", "full")
    if data["spec_mode"] not in SPEC_MODES:
        raise ValueError(f"spec_mode must be one of: {', '.join(SPEC_MODES)}")


def _land_field(data: dict, review_only: bool) -> None:
    data.setdefault("land", False)
    if type(data["land"]) is not bool:
        raise ValueError("land must be boolean")
    if data["land"] and (
        data["review"] != "code" or review_only or len(data.get("public_text", [])) != 1
    ):
        raise ValueError("land requires a result-building code job with one public_text unit")


def _flow_fields(data: dict) -> None:
    """The landing flow keys apply only to a landing job; a submission may override them."""
    keys = {"ci_before_review", "merge_method", "ci_fix_max"} & data.keys()
    if keys and not data["land"]:
        raise ValueError(f"{', '.join(sorted(keys))} applies only to a landing job")
    if "ci_before_review" in data:
        _flow_order(data["ci_before_review"])
    if "merge_method" in data:
        _merge_method(data["merge_method"])
    if "ci_fix_max" in data:
        _ci_fix_max(data["ci_fix_max"])


def origin_identity(target: str, hosts: tuple[str, ...] = ()) -> str:
    """The canonical identity of the target's origin, or empty when it cannot be read.

    `hosts` are the extra hosts the caller allows besides github.com."""
    from . import forge

    try:
        proc = subprocess.run(
            ["git", "-C", target, "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode:
            return ""
        host, owner, name = forge.parse_origin(proc.stdout.removesuffix("\n"), hosts)
        return f"{host}/{owner}/{name}".lower()
    except (OSError, subprocess.SubprocessError, ValueError, forge.ForgeError):
        return ""


def _submission(payload: dict) -> dict:
    # A review target replaces the work contract: there is no work stage to describe.
    review_only = isinstance(payload, dict) and "review_target" in payload
    if isinstance(payload, dict) and "kind" in payload:
        raise ValueError(
            "`kind` is not accepted; name the field `review` (code, design, or source)"
        )
    required = _COMMON_FIELDS | ({"review_target"} if review_only else _WORK_FIELDS)
    if required - payload.keys() or payload.keys() - required - _OPTIONAL_FIELDS:
        raise ValueError("submit has missing or unknown fields")
    data = {**payload}
    for key in required - {"outputs", "check_command", "review_target"}:
        if not isinstance(data[key], str) or not data[key].strip():
            raise ValueError(f"{key} must be nonempty text")
    if data["review"] not in REVIEWS:
        raise ValueError("unknown review; use code, design, or source")
    data["target"] = str(Path(data["target"]).resolve(strict=True))
    if not Path(data["target"]).is_dir():
        raise ValueError("target must be a directory")
    _spec_mode_field(data, review_only)
    if review_only:
        _review_fields(data)
    else:
        _work_fields(data)
        if data["review"] in SPEC_REVIEWS:
            _spec_template(Path(data["spec"]).read_text(encoding="utf-8"), data["spec_mode"])
    if "base" in data:
        _base_field(data, review_only)
    if "public_text" in data:
        _public_text_field(data, review_only)
    _land_field(data, review_only)
    _flow_fields(data)
    _worker_fields(data, review_only)
    data.setdefault("predecessors", [])
    _strings(data["predecessors"], "predecessors")
    _controls(data)
    inputs = data.get("inputs", {})
    if not isinstance(inputs, dict) or inputs.keys() - {"work", "review"}:
        raise ValueError("inputs must map work/review to file lists")
    for role, paths in inputs.items():
        _strings(paths, role)
    data["inputs"] = {role: list(paths) for role, paths in inputs.items()}
    if not review_only and builds_design(data["review"]) and not declares_choices(data["outputs"]):
        raise ValueError(
            f"design outputs must declare required root {CHOICES_FILE} for independent "
            "review; see docs/jobs/design.md"
        )
    return data


def _controls(data: dict) -> None:
    data.setdefault("expected_wait_seconds", 0)
    data.setdefault("approval_required", False)
    if type(data["expected_wait_seconds"]) is not int or data["expected_wait_seconds"] < 0:
        raise ValueError("expected_wait_seconds must be a nonnegative integer")
    if type(data["approval_required"]) is not bool:
        raise ValueError("approval_required must be boolean")
    if "max_reviews" in data:
        _max_reviews(data["max_reviews"])


def _base_field(data: dict, review_only: bool) -> None:
    base = data["base"]
    if not isinstance(base, str) or not base.strip() or base.startswith("-"):
        raise ValueError("base must be a commit or branch name")
    if data["review"] != "code" or review_only:
        raise ValueError("base applies only to code jobs that build a result")


def _host_config(root: Path) -> JobConfig:
    """The host settings a submission freezes; the built-in defaults before `init`."""
    try:
        return load_job_config(root)
    except FileNotFoundError:
        return JobConfig()


def _worker_role_field(data: dict, review_only: bool) -> None:
    role = data["worker_role"]
    if not isinstance(role, str) or not WORKER_ROLE.fullmatch(role):
        raise ValueError(f"worker_role must match {WORKER_ROLE.pattern}")
    if review_only:
        raise ValueError("worker_role applies only to a job with a work stage")


def _worker_fields(data: dict, review_only: bool) -> None:
    if "worker_role" in data:
        _worker_role_field(data, review_only)
    if "worker_mode" in data:
        _worker_mode_field(data, review_only)
    if "review_mode" in data:
        _review_mode_field(data)


def _worker_mode_field(data: dict, review_only: bool) -> None:
    if data["worker_mode"] not in ("rpc", "print"):
        raise ValueError("worker_mode must be one of: rpc, print")
    if review_only:
        raise ValueError("worker_mode applies only to a job with a work stage")


def _effective_worker_mode(data: dict, host: JobConfig) -> str:
    return data.get("worker_mode") or host.worker_mode


def _worker_mode_allowed(data: dict, host: JobConfig) -> None:
    """A print job needs the host's `worker_command`; nothing is stored without it."""
    if data.get("worker_mode") == "print" and host.worker_command is None:
        raise ValueError("worker_mode print needs host worker_command")


def _review_mode_field(data: dict) -> None:
    if data["review_mode"] not in REVIEW_MODES:
        raise ValueError(f"review_mode must be one of: {', '.join(REVIEW_MODES)}")


def effective_review_mode(job: JobState, host: JobConfig) -> str:
    return job.review_mode or host.review_mode


def review_command(host: JobConfig, mode: str) -> tuple[str, ...] | None:
    """The command the review step of `mode` launches; None means `omp_command` (rpc only).
    On a print host `review_command` is a print argv, so an rpc job there uses `omp_command`."""
    if mode == "print":
        return host.review_command if host.review_mode == "print" else host.print_review_command
    return host.review_command if host.review_mode == "rpc" else None


def _review_mode_allowed(data: dict, host: JobConfig) -> None:
    """A print review needs a host print command; nothing is stored without it."""
    if data.get("review_mode") == "print" and review_command(host, "print") is None:
        raise ValueError("review_mode print needs host print_review_command")


def _worker_role_allowed(data: dict, host: JobConfig) -> None:
    """A role is a selector the host allows and only an RPC worker can use."""
    role = data.get("worker_role", "")
    if not role:
        return
    if _effective_worker_mode(data, host) != "rpc":
        raise ValueError("worker_role needs worker_mode rpc")
    if host.worker_roles is None:
        raise ValueError("worker_role needs host worker_roles")
    if role not in host.worker_roles:
        raise ValueError(f"worker_role {role} is not in the host worker_roles")


def _resolve_receipt_tokens(data: dict, existing: Mapping[str, JobState], prefix: str) -> None:
    """Resolve receipt references, preferring a verified landed base over its retained branch."""
    by_receipt = {job.receipt_key: job for job in existing.values()}
    predecessors = []
    missing = []
    for token in data["predecessors"]:
        if token in existing:
            predecessors.append(token)
        elif token in by_receipt:
            predecessors.append(by_receipt[token].id)
        else:
            missing.append(token)
    if missing:
        raise ValueError(f"unknown predecessors: {', '.join(sorted(set(missing)))}")
    data["predecessors"] = predecessors
    base = data.get("base", "")
    if base.startswith("@"):
        key = base[1:]
        pred = by_receipt.get(key)
        if not key or pred is None:
            raise ValueError(f"unknown receipt key in base: {base}")
        if pred.review != "code" or pred.review_target is not None:
            raise ValueError(f"base {base} is not a code job that builds a branch")
        data["base"] = pred.branch or f"{prefix}{pred.id[:8]}"
        if pred.id not in predecessors:
            predecessors.append(pred.id)
        data["base_predecessor"] = pred.id
        if pred.land:
            from .job_env import job_environment
            from .job_workspace import WorkspaceError, verified_predecessor_base

            try:
                landed = verified_predecessor_base(data["target"], pred, job_environment({}))
            except WorkspaceError:
                # Unready predecessors remain deferred until workspace creation.
                pass
            else:
                if landed:
                    data["base"] = landed


def _ref(value: object, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or value.startswith("-")
        or any(ch.isspace() or ord(ch) < 32 for ch in value)
    ):
        raise ValueError(f"{label} must be a commit or branch name")
    return value


def _pin_public_text_base(data: dict, base: str) -> str:
    try:
        return _resolve_commit(Path(data["target"]), base, "public_text base")
    except ValueError as exc:
        if str(data.get("base", "")).startswith("@"):
            raise ValueError(
                f"{exc}; the job base is {data['base']}, so give public_text base the same"
                " reference"
            ) from exc
        raise


def _public_text_field(data: dict, review_only: bool) -> None:
    """Normalize and pin the sole complete-result publication unit."""
    units = data["public_text"]
    if data["review"] != "code" or review_only:
        raise ValueError("public_text applies only to code jobs that build a result")
    if not isinstance(units, list) or not units:
        raise ValueError("public_text must be a list containing exactly one unit")
    if len(units) != 1:
        raise ValueError("public_text accepts exactly one unit; split publication units into jobs")
    unit = units[0]
    allowed = {"id", "base", "head", BLANK_SQUASH_BODY}
    if not isinstance(unit, dict) or unit.keys() - allowed or "base" not in unit:
        raise ValueError(
            f"a public_text unit needs id and base, and may have head and {BLANK_SQUASH_BODY}"
        )
    if not isinstance(unit.get("id"), str) or _UNIT_ID.fullmatch(unit["id"]) is None:
        raise ValueError("a public_text id is lowercase letters, digits and hyphens")
    if BLANK_SQUASH_BODY in unit and unit[BLANK_SQUASH_BODY] is not True:
        raise ValueError(f"public_text {BLANK_SQUASH_BODY} must be true when present")
    base = _ref(unit["base"], "public_text base")
    if base.startswith("@"):
        if data.get("base") != base:
            raise ValueError(
                f"public_text base {base} must equal the job base: give base the same reference"
            )
        # A receipt reference stays symbolic: workspace creation resolves it with the job base.
        commit = base
    else:
        commit = _pin_public_text_base(data, base)
    pinned = {
        "id": unit["id"],
        "base": commit,
        "head": _ref(unit.get("head", "HEAD"), "public_text head"),
    }
    if unit.get(BLANK_SQUASH_BODY):
        # Stored only when declared, so records of units without it keep their old shape.
        pinned[BLANK_SQUASH_BODY] = True
    data["public_text"] = [pinned]


def _public_text_base(data: dict, existing: Mapping[str, JobState]) -> None:
    """Reject a public text base that can never match the job base, without changing the
    workspace base selection. A receipt reference is resolved with the job base later."""
    if not data.get("public_text") or not data.get("base"):
        return
    if data["public_text"][0]["base"].startswith("@"):
        return
    if _awaits_predecessor(data, existing):
        raise ValueError(
            "public_text base cannot match the job base: the predecessor's result is not a "
            "commit yet; give public_text base the same @<receipt key> as base"
        )
    try:
        base = _resolve_commit(Path(data["target"]), data["base"], "base")
    except ValueError:
        # A predecessor branch may not exist until its job runs. Workspace creation
        # resolves it, and the text check compares the resulting effective base.
        return
    if data["public_text"][0]["base"] != base:
        raise ValueError("public_text base must equal the effective job base")


def _awaits_predecessor(data: dict, existing: Mapping[str, JobState]) -> bool:
    """The job base is a predecessor's branch whose tip is not final: a landed predecessor was
    resolved to its commit, and a nonlanding one is final once its checks and review passed."""
    if re.fullmatch(r"[0-9a-f]{40}", data["base"]):
        return False
    pred = existing.get(data.get("base_predecessor", ""))
    return pred is not None and (pred.land or pred.stage not in {"deliver_pending", "done"})


def _work_fields(data: dict) -> None:
    for key in ("outputs", "check_command"):
        _strings(data[key], key, nonempty=True)
    # Only a code job writes in the target (a worktree of it); other reviews write in the job
    # work folder, where a same-named folder of the target is irrelevant.
    root = Path(data["target"])
    for item in data["outputs"]:
        _relative(item, "output")
        if data["review"] == "code" and (root / item).is_dir():
            raise ValueError(f"output is a directory, name its files: {item}")
    for key in ("checklist", "progress"):
        _relative(data[key], key)


def _review_fields(data: dict) -> None:
    """Fill the work contract with what a review-only job has: nothing to build or check."""
    target = data["review_target"]
    if not isinstance(target, dict) or len(target) != 1 or target.keys() - {"files", "commit"}:
        raise ValueError("review_target needs exactly one of files or commit")
    root = Path(data["target"])
    if "files" in target:
        _strings(target["files"], "review_target files", nonempty=True)
        for item in target["files"]:
            _relative(item, "review_target file")
            if not (root / item).is_file():
                raise ValueError(f"review_target file does not exist: {item}")
        data["review_target"] = {"files": list(target["files"])}
        data["outputs"] = list(target["files"])
    else:
        data["review_target"] = {"commit": _resolve_commit(root, target["commit"])}
        data["outputs"] = []
    data.update(check_command=[], checklist="", progress="", resume_stage="review")


def _resolve_commit(root: Path, revision: object, label: str = "review_target commit") -> str:
    if not isinstance(revision, str) or not revision.strip() or revision.startswith("-"):
        raise ValueError(f"{label} must be a revision")
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{revision}^{{commit}}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    sha = proc.stdout.strip()
    if proc.returncode != 0 or re.fullmatch(r"[0-9a-f]{40}", sha) is None:
        raise ValueError(f"{label} is not a commit of the target: {revision}")
    return sha


def _upgrade_record(job: dict) -> dict:
    """Read a record that still has the old `kind` field as its `review` value."""
    if "kind" not in job or "review" in job:
        return job
    upgraded = {key: value for key, value in job.items() if key != "kind"}
    upgraded["review"] = _OLD_KINDS.get(job["kind"])
    return upgraded


def decode_job(data: dict) -> JobState:
    """A validated record as a JobState; an older record is migrated, never rewritten."""
    _validate_record(data)
    upgraded = dict(upgrade(data, DEFAULT_MAX_REVIEWS))
    upgraded.setdefault("legacy_worker_attempt", data["attempt"])
    # A record written before the check budget starts a fresh cycle: its history cannot prove
    # which runs belonged to the current cycle, and charging them would stop it retroactively.
    upgraded.setdefault("check_cycle_start", len(data["checks"]))
    return JobState(**upgraded)


def _validate_record(job: dict) -> None:
    if not isinstance(job.get("id"), str) or not re.fullmatch(r"[0-9a-f]{32}", job["id"]):
        raise RecordError("jobs.jsonl: invalid job id")
    if job.get("stage") not in STAGES or job.get("review") not in REVIEWS:
        raise RecordError("jobs.jsonl: unknown stage or review")
    for key in ("attempt", "recoveries"):
        if type(job.get(key)) is not int or job[key] < 0:
            raise RecordError(f"jobs.jsonl: invalid {key}")
    legacy = job.get("legacy_worker_attempt", job["attempt"])
    if type(legacy) is not int or not 0 <= legacy <= job["attempt"]:
        raise RecordError("jobs.jsonl: invalid legacy_worker_attempt")
    review_only = job.get("review_target") is not None
    # A review-only job has no work contract; its checklist and progress stay empty.
    texts = (
        "receipt_key",
        "approval_source",
        "approval_scope",
        "prompt",
        "target",
        "intent",
        "spec",
    )
    for key in texts if review_only else (*texts, "checklist", "progress"):
        if not isinstance(job.get(key), str) or not job[key]:
            raise RecordError(f"jobs.jsonl: missing {key}")
    for key in ("outputs", "check_command", "predecessors", "events", "checks", "reviews"):
        if not isinstance(job.get(key), list):
            raise RecordError(f"jobs.jsonl: invalid {key}")
    if not isinstance(job.get("input_hashes"), dict):
        raise RecordError("jobs.jsonl: missing input hashes")
    for key in ("started_at", "ended_at", "last_progress_at", "evidence_at"):
        if type(job.get(key)) not in {int, float} or not math.isfinite(job[key]):
            raise RecordError(f"jobs.jsonl: invalid {key}")
    _validate_controls(job)
    _validate_budget(job)
    if job.get("review_target") is not None:
        _validate_review_target(job)
    _validate_manifest(job)
    _validate_attempts(job)
    _validate_public_text(job)
    _validate_land(job)


def _validate_attempts(job: dict) -> None:
    for key in ("deliveries", "notices"):
        attempts = job.get(key, [])
        if not isinstance(attempts, list) or any(
            not isinstance(row, dict) or row.get("status") not in {"started", "success", "unknown"}
            for row in attempts
        ):
            raise RecordError(f"jobs.jsonl: invalid {key} attempts")


def _validate_land(job: dict) -> None:
    if type(job.get("land", False)) is not bool:
        raise RecordError("jobs.jsonl: invalid land")
    if not isinstance(job.get("land_state", {}), dict):
        raise RecordError("jobs.jsonl: invalid land_state")
    if type(job.get("ci_before_review", False)) is not bool:
        raise RecordError("jobs.jsonl: invalid ci_before_review")
    if job.get("merge_method", "squash") not in MERGE_METHODS:
        raise RecordError("jobs.jsonl: invalid merge_method")
    fixes = job.get("ci_fix_max", 2)
    if type(fixes) is not int or not 0 <= fixes <= MAX_CI_FIXES:
        raise RecordError("jobs.jsonl: invalid ci_fix_max")
    predecessor = job.get("base_predecessor", "")
    if not isinstance(predecessor, str) or (
        predecessor and re.fullmatch(r"[0-9a-f]{32}", predecessor) is None
    ):
        raise RecordError("jobs.jsonl: invalid base_predecessor")


def _validate_public_text(job: dict) -> None:
    units = job.get("public_text", [])
    if not isinstance(job.get("texts", {}), dict):
        raise RecordError("jobs.jsonl: invalid texts")
    if not isinstance(units, list) or any(
        not isinstance(unit, dict)
        or unit.keys() - {BLANK_SQUASH_BODY} != {"id", "base", "head"}
        or unit.get(BLANK_SQUASH_BODY, True) is not True
        or any(
            not isinstance(value, str) or not value
            for key, value in unit.items()
            if key != BLANK_SQUASH_BODY
        )
        for unit in units
    ):
        raise RecordError("jobs.jsonl: invalid public_text")


def _validate_review_target(job: dict) -> None:
    target = job["review_target"]
    if not isinstance(target, dict) or len(target) != 1:
        raise RecordError("jobs.jsonl: invalid review target")
    if "commit" in target:
        valid = isinstance(target["commit"], str) and re.fullmatch(
            r"[0-9a-f]{40}", target["commit"]
        )
    else:
        valid = target.get("files") == job["outputs"] and bool(job["outputs"])
    if not valid:
        raise RecordError("jobs.jsonl: invalid review target")


def _validate_budget(job: dict) -> None:
    """The review budget and the check budget: older fields, or the current ones, never both."""
    maximum = job.get("max_checks", DEFAULT_MAX_CHECKS)
    if type(maximum) is not int or maximum < 1:
        raise RecordError("jobs.jsonl: invalid max_checks")
    start = job.get("check_cycle_start", len(job["checks"]))
    if type(start) is not int or not 0 <= start <= len(job["checks"]):
        raise RecordError("jobs.jsonl: invalid check_cycle_start")
    if "reviews_used" not in job:
        if type(job.get("fix_rounds", 0)) is not int or job.get("fix_rounds", 0) < 0:
            raise RecordError("jobs.jsonl: invalid fix_rounds")
        return
    if "fix_rounds" in job:
        raise RecordError("jobs.jsonl: fix_rounds beside reviews_used")
    maximum = job.get("max_reviews", DEFAULT_MAX_REVIEWS)
    if type(maximum) is not int or not MIN_REVIEWS <= maximum <= MAX_REVIEWS:
        raise RecordError("jobs.jsonl: invalid max_reviews")
    # An overcount is conservative, so `reviews_used` has no upper bound here.
    counts = {
        "reviews_used": None,
        "review_cycle_start": len(job["reviews"]),
        "review_inflight": None,
    }
    for key, limit in counts.items():
        value = job.get(key, 0)
        if type(value) is not int or value < 0 or (limit is not None and value > limit):
            raise RecordError(f"jobs.jsonl: invalid {key}")
    deadline = job.get("retry_not_before", 0.0)
    if type(deadline) not in {int, float} or not math.isfinite(deadline) or deadline < 0:
        raise RecordError("jobs.jsonl: invalid retry_not_before")


def _validate_modes(job: dict) -> None:
    for key in ("worker_mode", "review_mode"):
        if job.get(key, "") not in ("", "rpc", "print"):
            raise RecordError(f"jobs.jsonl: invalid {key}")


def _validate_controls(job: dict) -> None:
    for key in ("approval_required", "stall_suspected"):
        if type(job.get(key)) is not bool:
            raise RecordError(f"jobs.jsonl: invalid {key}")
    for key in (
        "wait_reason",
        "unit",
        "boot_id",
        "session_path",
        "session_dir",
        "workspace",
        "progress_hash",
        "fingerprint",
        "basis",
        "error",
        "resume_stage",
    ):
        if not isinstance(job.get(key), str):
            raise RecordError(f"jobs.jsonl: invalid {key}")
    for key in ("base", "base_note", "branch", "workspace_state", "branch_state", "deep_cleanup"):
        if not isinstance(job.get(key, ""), str):
            raise RecordError(f"jobs.jsonl: invalid {key}")
    if job.get("spec_mode", "full") not in SPEC_MODES:
        raise RecordError("jobs.jsonl: invalid spec_mode")
    role = job.get("worker_role", "")
    if not isinstance(role, str) or (role and not WORKER_ROLE.fullmatch(role)):
        raise RecordError("jobs.jsonl: invalid worker_role")
    _validate_modes(job)
    if job["resume_stage"] not in STAGES:
        raise RecordError("jobs.jsonl: invalid resume stage")
    if type(job.get("expected_wait_seconds")) is not int or job["expected_wait_seconds"] < 0:
        raise RecordError("jobs.jsonl: invalid expected wait")
    review_only = job.get("review_target") is not None
    try:
        for key in ("outputs", "check_command", "predecessors"):
            _strings(job[key], key, nonempty=key == "outputs" and not review_only)
        for relative in [
            *job["outputs"],
            *([] if review_only else [job["checklist"], job["progress"]]),
        ]:
            _relative(relative, "job file")
    except ValueError as exc:
        raise RecordError(f"jobs.jsonl: {exc}") from exc


def _validate_manifest(job: dict) -> None:
    inputs = job.get("inputs")
    if not isinstance(inputs, dict) or inputs.keys() - {"work", "review"}:
        raise RecordError("jobs.jsonl: invalid role inputs")
    expected = {job["intent"], job["spec"]}
    for role, paths in inputs.items():
        try:
            _strings(paths, role)
        except ValueError as exc:
            raise RecordError(f"jobs.jsonl: {exc}") from exc
        expected.update(paths)
    hashes = job["input_hashes"]
    if hashes.keys() != expected or any(
        not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None
        for value in hashes.values()
    ):
        raise RecordError("jobs.jsonl: incomplete input hash manifest")


def progress_fingerprint(job: JobState, workspace: Path, folder: Path) -> str:
    """Hash progress and outputs, never growing session or command logs.

    The progress record lives in the job folder; outputs live in the workspace.
    """
    digest = hashlib.sha256()
    for base, relative in [(folder, job.progress), *((workspace, item) for item in job.outputs)]:
        base = base.resolve()
        path = (base / relative).resolve()
        inside = not Path(relative).is_absolute() and path.is_relative_to(base)
        data = path.read_bytes() if inside and path.is_file() else b""
        digest.update(hashlib.sha256(data).digest())
    return digest.hexdigest()
