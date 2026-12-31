"""Landing an accepted tree through the real runner and scanner, with an offline forge.

`gh` is an executable that speaks the GitHub REST subset the adapter uses and applies its writes
to a throwaway bare repository. `git` is the real binary behind a shim that routes the synthetic
GitHub URL to that bare repository, so nothing leaves the temporary folder. Each land step runs
as a child process of the scanner; a crash is a real SIGKILL of that process.
"""

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from taskwatch import job_land, job_runner, job_text
from taskwatch.forge import CI, CIEvidence
from taskwatch.job_cli import main as cli_main
from taskwatch.job_runner import Ctx, run_job
from taskwatch.job_scan import scan_jobs
from taskwatch.jobs import Jobs, JobState, load_job_config
from tests.git_fixture import add_submodule_with_program, git, make_repo
from tests.test_job_delivery import Sender
from tests.test_job_runner import FAKE, GOOD_FILES, RECORDS, Env
from tests.test_public_text import code_payload
from tests.verdicts import CODE_FAIL, CODE_PASS

ORIGIN = "https://github.com/sample/project.git"
FAKE_GH = r"""
import json
import os
import sys

# Every call starts a new interpreter, so only json is imported up front.
REPO = "sample/project"
state_file = os.environ["FORGE_STATE"]
with open(state_file, encoding="utf-8") as handle:
    state = json.load(handle)
args = sys.argv[1:]
with open(os.environ["FORGE_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(args) + "\n")
slow_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "slow-gh")
if os.path.exists(slow_file):
    import time

    with open(slow_file, encoding="utf-8") as handle:
        slow = json.load(handle)
    if args[: len(slow["argv"])] == slow["argv"]:
        time.sleep(slow["seconds"])


def save():
    # Another process reads the file between writes, so replace it whole, never truncate it.
    temporary = f"{state_file}.{os.getpid()}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    os.replace(temporary, state_file)


def body_file():
    with open(option("--body-file"), "rb") as handle:
        return handle.read().decode("utf-8")


def split_endpoint(endpoint):
    path, _, raw = endpoint.partition("?")
    query = {}
    for pair in filter(None, raw.split("&")):
        key, _, value = pair.partition("=")
        if "%" in value:
            from urllib.parse import unquote

            value = unquote(value)
        query.setdefault(key, []).append(value)
    return path, query


def fail():
    sys.exit(73)


def kill_caller():
    os.kill(os.getppid(), 9)
    os._exit(1)


def take(name):
    left = state.get(name, 0)
    if left:
        state[name] = left - 1
        save()
    return bool(left)


def option(name):
    if args.count(name) != 1:
        fail()
    return args[args.index(name) + 1]


def emit(value):
    print(json.dumps(value))


def pages(value):
    for page in value if "--paginate" in args else value[:1]:
        emit(page)


def git(*argv, data=None):
    command = [state["real_git"], "--git-dir", state["bare"], "-c", "user.name=Forge",
               "-c", "user.email=forge@example.invalid", *argv]
    import subprocess

    done = subprocess.run(command, input=data, capture_output=True, text=True)
    if done.returncode:
        fail()
    return done.stdout.strip()


def ref(name):
    command = [state["real_git"], "--git-dir", state["bare"], "rev-parse", "--verify", "--quiet",
               name]
    import subprocess

    done = subprocess.run(command, capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else ""


def external_commit(extra_file=False):
    parent = ref("refs/heads/main")
    tree = git("rev-parse", parent + "^{tree}")
    if extra_file:
        tree = tree_with_extra(tree)
    new = git("commit-tree", tree, "-p", parent, data="external change\n")
    git("update-ref", "refs/heads/main", new, parent)


def tree_with_extra(tree):
    blob = git("hash-object", "-w", "--stdin", data="external\n")
    lines = git("ls-tree", tree).splitlines()
    lines.append(f"100644 blob {blob}\texternal.txt")
    lines.sort(key=lambda line: line.split("\t", 1)[1])
    return git("mktree", data="\n".join(lines) + "\n")


def row(pr):
    number = pr["number"]
    if state.get("follow_branch") and pr["state"] == "open":
        pr["head_sha"] = ref("refs/heads/" + pr["head_ref"])
        save()
    return {
        "number": number,
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "state": pr["state"],
        "merged": pr["merged"],
        "head": {"sha": pr["head_sha"], "ref": pr["head_ref"], "repo": {"full_name": REPO}},
        "base": {"sha": pr["base_sha"], "ref": "main", "repo": {"full_name": REPO}},
        "title": pr["title"],
        "body": pr["body"],
        "merge_commit_sha": pr["merge_sha"],
        "mergeable_state": state.get("mergeable", "clean"),
        "auto_merge": None,
        "draft": bool(pr.get("draft")),
    }


def snapshot():
    snap = json.loads(json.dumps(state["ci"][state.get("ci_index", 0)]))
    for run in snap["runs"]:
        if str(run["id"]) in state.get("rerun_done", []):
            run.update(state.get("rerun_to", {}).get(str(run["id"]), {}))
    return snap


def is_base(sha):
    # Neither a publication head nor a merged commit: what a pull request was opened on.
    pulls = state["pulls"].values()
    return all(sha not in (p["head_sha"], p["merge_sha"]) for p in pulls)


def at(sha):
    empty = {"runs": [], "checks": [], "statuses": []}
    return state.get("base_ci", empty) if is_base(sha) else snapshot()


def fill(value, sha):
    number = next((p["number"] for p in state["pulls"].values() if p["head_sha"] == sha), 1)
    text = json.dumps(value).replace('"@H@"', json.dumps(sha)).replace('"@N@"', str(number))
    return json.loads(text)


def listing_of_runs(sha):
    if take("ci_read_fail"):
        fail()
    calls = state.get("ci_calls", 0)
    state["ci_index"] = min(calls, len(state["ci"]) - 1)
    state["ci_calls"] = calls + 1
    save()
    if take("kill_on_ci"):
        kill_caller()
    if take("advance_main_on_ci"):
        external_commit()
    if state.get("advance_main_always"):
        external_commit()
    if take("edit_title_on_ci"):
        for pr in state["pulls"].values():
            pr["title"] += "!"
        save()
    runs = fill(snapshot()["runs"], sha)
    heads = {p["head_sha"] for p in state["pulls"].values()}
    # A merged commit's first push run may register inside the landing grace.
    if sha not in heads and take("push_run_late"):
        runs = [r for r in runs if r.get("event") != "push"]
    pages([{"workflow_runs": runs}])


def api():
    endpoint = args[args.index("--method") + 2]
    if option("--hostname") != "github.com" or any(p in endpoint for p in state.get("errors", [])):
        fail()
    if endpoint == "graphql":
        ref_data = {"name": "main", "branchProtectionRule": None}
        emit({"data": {"repository": {"nameWithOwner": REPO, "ref": ref_data}}})
        return
    path, query = split_endpoint(endpoint)
    base = "repos/sample/project"
    if path == base:
        emit(
            {
                "full_name": REPO,
                "default_branch": "main",
                "allow_squash_merge": state["squash"],
                "allow_merge_commit": state.get("merge", True),
            }
        )
    elif path == base + "/rules/branches/main":
        pages(state["rules"])
    elif path == base + "/branches/main":
        emit({"name": "main", "protected": False})
    elif path == base + "/pulls":
        if query.get("state") != ["all"] or query.get("base") != ["main"]:
            fail()
        head = query["head"][0]
        pages([[row(p) for p in state["pulls"].values() if "sample:" + p["head_ref"] == head]])
    elif path.startswith(base + "/pulls/"):
        emit(row(state["pulls"][path.rsplit("/", 1)[1]]))
    elif path == base + "/actions/workflows":
        found = state.get("workflows", [{"id": 1, "name": "CI", "state": "active"}])
        pages([{"total_count": len(found), "workflows": found}])
    elif path.startswith(base + "/commits/") and path.endswith("/check-runs"):
        sha = path.split("/")[4]
        pages([{"check_runs": fill(at(sha)["checks"], sha)}])
    elif path.startswith(base + "/commits/") and path.endswith("/statuses"):
        sha = path.split("/")[4]
        pages([fill(at(sha)["statuses"], sha)])
    elif path == base + "/actions/runs":
        sha = query["head_sha"][0]
        if is_base(sha):
            pages([{"workflow_runs": fill(at(sha)["runs"], sha)}])
        else:
            listing_of_runs(sha)
    elif path.endswith("/jobs"):
        sha = next(iter(state["pulls"].values()))["head_sha"]
        run_id = path.split("/")[-2]
        # Only the failed-step screen reads `filter=latest`; attempt history stays empty.
        rows = state.get("jobs", {}).get(run_id, []) if query.get("filter") == ["latest"] else []
        pages([{"jobs": fill(rows, sha)}])
    elif path.startswith(base + "/actions/runs/"):
        sha = next(iter(state["pulls"].values()))["head_sha"]
        run_id = path.rsplit("/", 1)[1]
        emit(next(r for r in fill(snapshot()["runs"], sha) if str(r["id"]) == run_id))
    else:
        fail()


def create():
    if option("--base") != "main":
        fail()
    body = body_file()
    draft = "--draft" in args
    state.setdefault("created", []).append(
        {"head": option("--head"), "title": option("--title"), "draft": draft}
    )
    save()
    if take("create_refused"):
        fail()
    if take("create_kill_before"):
        kill_caller()
    sha = ref("refs/heads/" + option("--head"))
    if not sha:
        fail()
    copies = 2 if take("create_duplicate") else 1
    for _ in range(copies):
        number = state["next"]
        state["next"] = number + 1
        edited = body + "edited\n" if take("create_edits_body") else body
        state["pulls"][str(number)] = {
            "number": number, "head_ref": option("--head"), "head_sha": sha,
            "base_sha": ref("refs/heads/main"), "title": option("--title"), "body": edited,
            "state": "open", "merged": False, "merge_sha": None, "draft": draft,
        }
    save()
    if take("create_kill_after"):
        kill_caller()
    if take("create_lost_ack"):
        fail()
    print(f"https://github.com/{REPO}/pull/{number}")


def merge():
    pr = state["pulls"][args[2]]
    banned = {"--admin", "--auto", "--merge-queue", "--delete-branch"}
    methods = {"--squash", "--merge"} & set(args)
    if len(methods) != 1 or option("--match-head-commit") != pr["head_sha"]:
        fail()
    if banned & set(args):
        fail()
    body = body_file()
    call = {"number": int(args[2]), "subject": option("--subject"), "body": body}
    state.setdefault("merge_calls", []).append(call)
    state.setdefault("merge_methods", []).append(methods.pop()[2:])
    save()
    if take("merge_refused") or pr["state"] != "open":
        fail()
    if take("merge_queued"):
        return
    if take("advance_main_at_merge"):
        external_commit()
    tree = git("rev-parse", pr["head_sha"] + "^{tree}")
    if take("merge_extra_file"):
        tree = tree_with_extra(tree)
    parent = ref("refs/heads/main")
    message = call["subject"] + "\n\n" + body
    if state["merge_methods"][-1] == "merge":
        squash = git("commit-tree", tree, "-p", parent, "-p", pr["head_sha"], data=message)
    else:
        squash = git("commit-tree", tree, "-p", parent, data=message)
    git("update-ref", "refs/heads/main", squash, parent)
    pr.update(state="closed", merged=True, merge_sha=squash)
    save()
    if take("advance_main_after_merge"):
        external_commit(extra_file=True)
    if take("merge_kill_after"):
        kill_caller()
    if take("merge_lost_ack"):
        fail()


def rerun():
    if "--failed" not in args:
        fail()
    state.setdefault("reruns", []).append(int(args[2]))
    save()
    if take("rerun_refused"):
        fail()
    state.setdefault("rerun_done", []).append(args[2])
    save()
    if take("rerun_lost_ack"):
        fail()


if args[:2] == ["auth", "status"]:
    sys.exit(0 if option("--hostname") == "github.com" else 73)
if args[:1] == ["api"]:
    api()
    sys.exit(0)
if option("--repo") != "github.com/sample/project":
    fail()
if args[:2] == ["pr", "create"]:
    create()
elif args[:2] == ["pr", "merge"]:
    merge()
elif args[:2] == ["pr", "ready"]:
    pr = state["pulls"][args[2]]
    pr["draft"] = False
    save()
elif args[:2] == ["pr", "edit"]:
    pr = state["pulls"][args[2]]
    pr["title"] = option("--title")
    pr["body"] = body_file()
    save()
elif args[:2] == ["run", "rerun"]:
    rerun()
else:
    fail()
"""
SHIM = r"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

fast = str(Path(__file__).with_name("git"))
os.environ["SHIM_DONE"] = "1"
args = sys.argv[1:]
index = 0
while index < len(args) and args[index].startswith("-"):
    index += 2 if args[index] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
command = args[index] if index < len(args) else ""
slow_file = Path(__file__).with_name("slow-git")
if slow_file.exists():
    slow = json.loads(slow_file.read_text(encoding="utf-8"))
    if args[: len(slow["argv"])] == slow["argv"]:
        time.sleep(slow["seconds"])
trap = Path(__file__).with_name("kill-once")
when = trap.read_text(encoding="utf-8").strip() if trap.exists() else ""
if when in (f"before:{command}", f"after:{command}"):
    trap.unlink()
    if when.startswith("before:"):
        os.kill(os.getppid(), 9)
        os._exit(1)
    code = subprocess.run([fast, *args]).returncode
    os.kill(os.getppid(), 9)
    os._exit(code)
os.execv(fast, [fast, *args])
"""
GH_SH = """#!/bin/sh
exec {python} -S "${{0%/*}}/gh.py" "$@"
"""
# The git shim and the only place of the url rewrite. A call that must sleep or kill its caller
# goes to SHIM first, which owns both and then runs this script again with SHIM_DONE set.
GIT_SH = """#!/bin/sh
here=${{0%/*}}
if [ -z "$SHIM_DONE" ] && {{ [ -e "$here/slow-git" ] || [ -e "$here/kill-once" ]; }}; then
  exec {python} -S "$here/git.py" "$@"
fi
command=
skip=0
for arg in "$@"; do
  if [ "$skip" = 1 ]; then
    skip=0
    continue
  fi
  case $arg in
    -C|-c|--git-dir|--work-tree|--namespace) skip=1 ;;
    -*) ;;
    *) command=$arg; break ;;
  esac
done
case $command in
  fetch|push|ls-remote)
    exec "$REAL_GIT" -c "url.$REMOTE_BARE.insteadOf=$FORGE_ORIGIN" \\
      -c "url.$REMOTE_BARE.insteadOf=review-publish:sample/project.git" "$@" ;;
esac
exec "$REAL_GIT" "$@"
"""
HOOK = r"""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

here = Path(__file__).resolve().parent
calls = here / "calls.jsonl"
index = len(calls.read_text(encoding="utf-8").splitlines()) if calls.exists() else 0
record = {"argv": sys.argv[1:], "cwd": os.getcwd(), "tty": os.isatty(0)}
with calls.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(record) + "\n")
modes = json.loads((here / "modes.json").read_text(encoding="utf-8"))
mode = modes[min(index, len(modes) - 1)]
if mode == "fail":
    sys.exit(3)
if mode == "crash":
    os.kill(os.getppid(), signal.SIGKILL)
    os._exit(1)
if mode == "orphan":
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=False,
        start_new_session=True,
    )
    (here / "orphan.pid").write_text(str(child.pid), encoding="utf-8")
if mode == "mutate":
    path = Path((here / "mutate.txt").read_text(encoding="utf-8"))
    path.write_text(path.read_text(encoding="utf-8") + "changed after install\n", encoding="utf-8")
"""
RUN_STEP = (
    "import os, sys; from taskwatch import job_scan; job_scan.Systemd.wake = lambda self: None; "
    "from taskwatch.job_cli import main\n"
    "if os.environ.get('TW_WARP_CLOCK'):\n"
    "    from tests.warp_clock import install; install()\n"
    "raise SystemExit(main(sys.argv[1:]))"
)
WRITES = (["pr", "create"], ["pr", "merge"], ["pr", "ready"], ["pr", "edit"], ["run", "rerun"])
STOPPED = {"user_wait", "done", "cancelled", "approval_wait"}


def run_row(id=51, attempt=1, status="completed", conclusion="success", head="@H@"):
    return {
        "id": id,
        "head_sha": head,
        "run_attempt": attempt,
        "check_suite_id": id - 10,
        "name": "CI",
        "path": ".github/workflows/ci.yml",
        "status": status,
        "conclusion": conclusion,
        "repository": {"full_name": "sample/project"},
        "pull_requests": [{"number": "@N@"}],
        "event": "pull_request",
        "head_branch": "topic",
    }


def check_row(name="unit", conclusion="success", id=31):
    return {
        "id": id,
        "name": name,
        "head_sha": "@H@",
        "status": "completed",
        "conclusion": conclusion,
        "app": {"id": 7},
        "check_suite": {"id": 41},
    }


def push_run(id=61, attempt=1, status="completed", conclusion="success", head="@H@"):
    """A default-branch push run, the only evidence a merged commit was built."""
    return {
        "id": id,
        "head_sha": head,
        "run_attempt": attempt,
        "check_suite_id": id - 10,
        "name": "CI",
        "path": ".github/workflows/ci.yml",
        "status": status,
        "conclusion": conclusion,
        "repository": {"full_name": "sample/project"},
        "pull_requests": [],
        "event": "push",
        "head_branch": "main",
    }


def ci(runs=(), checks=(), statuses=()):
    return {"runs": list(runs), "checks": list(checks), "statuses": list(statuses)}


GREEN = [ci([run_row(), push_run()])]
PENDING = [ci([run_row(status="in_progress", conclusion=None)])]
PARAMETERS = {"required_status_checks": [{"context": "unit"}]}
REQUIRED_UNIT = [[{"type": "required_status_checks", "parameters": PARAMETERS}]]


def wait_for(check, seconds=60):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(0.1)
    raise AssertionError("condition did not become true")


class StepService:
    """The scanner's service seam: each launched step is a real child process."""

    def __init__(self, root: Path, logs: Path) -> None:
        self.root = root
        self.logs = logs
        logs.mkdir(exist_ok=True)
        self.procs: dict[str, subprocess.Popen] = {}
        self.started: list[str] = []

    def status(self, unit: str) -> str:
        proc = self.procs.get(unit)
        if proc is None:
            return "missing"
        return "active" if proc.poll() is None else "inactive"

    def start(self, job: JobState, private_tmp: Path | None = None) -> None:
        argv = [sys.executable, "-c", RUN_STEP, "--root", str(self.root)]
        argv += ["run", job.id, "--attempt", str(job.attempt)]
        with (self.logs / f"{job.unit}.log").open("wb") as log:
            self.procs[job.unit] = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        self.started.append(job.id)

    def stop(self, unit: str) -> bool:
        self.kill(unit)
        return True

    def kill(self, unit: str | None = None) -> None:
        for name, proc in self.procs.items():
            if (unit is None or name == unit) and proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()

    def wait(self, seconds: float = 180) -> None:
        for proc in self.procs.values():
            proc.wait(timeout=seconds)

    def text(self) -> str:
        return "\n".join(path.read_text(errors="replace") for path in sorted(self.logs.iterdir()))


class Lab(Env):
    """A code job with a reviewed publication unit, a bare remote, a fake forge and a hook."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch,
        *,
        share: "Lab | None" = None,
        receipt: str = "k1",
        alias: bool = False,
        land: bool = True,
        window: int = 60,
        install: tuple[str, ...] | None = ("install", "{sha}", "{target}"),
        public_base: str = "main",
        blank_body: bool = False,
        sender_modes: tuple[str, ...] | None = None,
        hook_modes: tuple[str, ...] | None = None,
        host: dict | None = None,
        warp: bool = False,
        **extra,
    ) -> None:
        tmp_path.mkdir(exist_ok=True)
        if warp:
            monkeypatch.setenv("TW_WARP_CLOCK", "1")
        self.base = tmp_path
        self.root = tmp_path / "root"
        self.window = window
        self.receipt = receipt
        if share is None:
            self.world(tmp_path, monkeypatch)
        else:
            for name in ("repo", "bare", "bin", "hook_dir", "sender", "forge_file", "forge_log"):
                setattr(self, name, getattr(share, name))
        self.install_argv = (
            [sys.executable, str(self.hook_dir / "hook.py"), *install] if install else None
        )
        if sender_modes:
            self.sender.modes(*sender_modes)
        if hook_modes or share is None:
            self.set_hook_modes(*(hook_modes or ("ok",)))
        self.configure(**(host or {}))
        self.service = StepService(self.root, tmp_path / "unit-logs")
        self.blank_body = blank_body
        target = self.repo
        if alias:
            target = tmp_path / f"alias-{receipt}"
            git(self.repo, "worktree", "add", "-b", f"alias-{receipt}", str(target))
        super().__init__(
            tmp_path,
            monkeypatch,
            review="code",
            target=target,
            public_text=[
                {
                    "id": "pr",
                    "base": public_base,
                    **({"blank_squash_body": True} if blank_body else {}),
                }
            ],
            receipt_key=receipt,
            **({"land": True} if land else {}),
            **extra,
        )
        self.tree = self.folder() / "worktree"

    def world(self, tmp_path: Path, monkeypatch) -> None:
        real = shutil.which("git")
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        # Python starts in about 50 ms and the landing makes hundreds of git and gh calls per
        # test, so the entry points are shell scripts; Python runs only where it must.
        for name, text in (("gh.py", FAKE_GH), ("git.py", SHIM)):
            (self.bin / name).write_text(text, encoding="utf-8")
        (self.bin / "gh").write_text(GH_SH.format(python=sys.executable), encoding="utf-8")
        (self.bin / "git").write_text(GIT_SH.format(python=sys.executable), encoding="utf-8")
        for name in ("gh", "git"):
            (self.bin / name).chmod(0o700)
        self.bare = tmp_path / "remote.git"
        self.forge_file = tmp_path / "forge.json"
        self.forge_log = tmp_path / "forge.log"
        for key, value in {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "REAL_GIT": real,
            "REMOTE_BARE": str(self.bare),
            "FORGE_ORIGIN": ORIGIN,
            "FORGE_STATE": str(self.forge_file),
            "FORGE_LOG": str(self.forge_log),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Dev",
            "GIT_AUTHOR_EMAIL": "dev@example.invalid",
            "GIT_COMMITTER_NAME": "Dev",
            "GIT_COMMITTER_EMAIL": "dev@example.invalid",
        }.items():
            monkeypatch.setenv(key, value)
        self.repo = make_repo(tmp_path, "repo")
        subprocess.run(
            [real, "clone", "--quiet", "--bare", str(self.repo), str(self.bare)], check=True
        )
        git(self.repo, "remote", "add", "origin", ORIGIN)
        git(self.repo, "fetch", "--quiet", "origin")
        git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.hook_dir = tmp_path / "hook"
        self.hook_dir.mkdir()
        (self.hook_dir / "hook.py").write_text(HOOK, encoding="utf-8")
        self.sender = Sender(tmp_path / "sender")
        self.sender.modes("success")
        self.forge_file.write_text(
            json.dumps(
                {
                    "real_git": real,
                    "bare": str(self.bare),
                    "squash": True,
                    "rules": [[]],
                    "next": 17,
                    "pulls": {},
                    "ci": GREEN,
                }
            ),
            encoding="utf-8",
        )

    # --- configuration and fixtures ---------------------------------------------------------

    def configure(self, **changes) -> None:
        data = {
            "version": 1,
            "slots": 2,
            "stall_seconds": 120,
            "omp_command": [sys.executable, str(FAKE)],
            "rpc_timeout": self.window,
            "deliver_command": list(self.sender.command),
            "install_command": self.install_argv,
            **changes,
        }
        path = self.root / "taskwatch" / "jobs-config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({key: value for key, value in data.items() if value is not None}),
            encoding="utf-8",
        )

    def set_hook_modes(self, *modes: str) -> None:
        (self.hook_dir / "modes.json").write_text(json.dumps(list(modes)), encoding="utf-8")

    def forge(self) -> dict:
        return json.loads(self.forge_file.read_text(encoding="utf-8"))

    def edit(self, **changes) -> None:
        temporary = self.forge_file.with_name(self.forge_file.name + ".tmp")
        temporary.write_text(json.dumps({**self.forge(), **changes}), encoding="utf-8")
        os.replace(temporary, self.forge_file)

    def forge_calls(self) -> list[list[str]]:
        if not self.forge_log.exists():
            return []
        return [json.loads(x) for x in self.forge_log.read_text(encoding="utf-8").splitlines()]

    def writes(self) -> list[str]:
        return [" ".join(call[:2]) for call in self.forge_calls() if call[:2] in WRITES]

    def hook_calls(self) -> list[dict]:
        path = self.hook_dir / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]

    def cards(self) -> list[dict]:
        return [c for c in self.sender.calls() if not c["text"].startswith("Job ")]

    def trap(self, when: str) -> None:
        (self.bin / "kill-once").write_text(when, encoding="utf-8")

    def advance_remote(self) -> str:
        parent = git(self.bare, "rev-parse", "refs/heads/main")
        new = git(self.bare, "commit-tree", f"{parent}^{{tree}}", "-p", parent, "-m", "external")
        git(self.bare, "update-ref", "refs/heads/main", new)
        return new

    def mktree(self, lines: list[str]) -> str:
        done = subprocess.run(
            [os.environ["REAL_GIT"], "--git-dir", str(self.bare), "mktree"],
            input="\n".join(lines) + "\n",
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout.strip()

    def advance_remote_file(self, path: str, text: str = "external\n") -> str:
        """Add one path to the remote main, a directory path included."""
        parent = git(self.bare, "rev-parse", "refs/heads/main")
        blob_file = self.base / "remote-blob"
        blob_file.write_text(text, encoding="utf-8")
        blob = git(self.bare, "hash-object", "-w", str(blob_file))
        parts = path.split("/")
        entry = f"100644 blob {blob}\t{parts[-1]}"
        for name in reversed(parts[:-1]):
            entry = f"040000 tree {self.mktree([entry])}\t{name}"
        lines = [
            line
            for line in git(self.bare, "ls-tree", parent).splitlines()
            if line.split("\t", 1)[1] != parts[0]
        ]
        lines.append(entry)
        lines.sort(key=lambda line: line.split("\t", 1)[1])
        tree = self.mktree(lines)
        commit = git(self.bare, "commit-tree", tree, "-p", parent, "-m", "external change")
        git(self.bare, "update-ref", "refs/heads/main", commit, parent)
        return commit

    def land(self) -> dict:
        return self.get().to_json()["land_state"]

    def remote_land_branch(self) -> str:
        branch = f"refs/heads/{self.get().branch}-land"
        return git(self.bare, "rev-parse", "--verify", "--quiet", branch)

    # --- accepted result --------------------------------------------------------------------

    def write_text(self, name: str, text: str) -> None:
        (self.folder() / "pr" / "pr" / name).write_text(text, encoding="utf-8")

    def prepare(
        self,
        extra: dict[str, str] | None = None,
        *,
        body: str = "body\n",
        title: str = "feat(x): add",
        commit: str = "- Preserve the complete result\n",
    ) -> None:
        """Build one commit and pass the check; the caller keeps the review to itself."""
        assert self.run("check") == 0  # creates the work folder; nothing is built yet
        for name, text in GOOD_FILES.items():
            if name in RECORDS:
                (self.folder() / name).write_text(text, encoding="utf-8")
        (self.folder() / "pr" / "pr").mkdir(parents=True, exist_ok=True)
        self.write_text("title.txt", title.rstrip("\n") + "\n")
        self.write_text("commit.txt", "\n" if self.blank_body else commit)
        (self.tree / "out.txt").write_text("ok\n", encoding="utf-8")
        (self.tree / f"{self.receipt}.txt").write_text("one\n", encoding="utf-8")
        for name, text in (extra or {}).items():
            path = self.tree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        git(self.tree, "add", "-A")
        git(self.tree, "commit", "-m", "feat(x): add\n\nWhy it is needed.")
        self.write_text("body.md", body.format(result=git(self.tree, "rev-parse", "HEAD")))
        assert self.run("check") == 0
        assert list(self.get().checks[-1]["problems"]) == []

    def accept(
        self,
        extra: dict[str, str] | None = None,
        *,
        body: str = "body\n",
        title: str = "feat(x): add",
        commit: str = "- Preserve the complete result\n",
    ) -> None:
        """Build one commit, pass the check and the review; a landing job is then in `land`."""
        self.prepare(extra, body=body, title=title, commit=commit)
        self.scenario([{"reply": f"{CODE_PASS}\nNo findings."}])
        assert self.run("review") == 0
        assert self.get().stage == ("land" if self.get().land else "deliver_pending")

    def reviewed_text(self) -> dict[str, str]:
        out = self.base / f"reviewed-{self.receipt}"
        assert cli_main(["--root", str(self.root), "text", self.job.id, "--out", str(out)]) == 0
        names = ("body.md", "commit.txt")
        return {name: (out / name).read_text(encoding="utf-8") for name in names}

    # --- scanner ----------------------------------------------------------------------------

    def scan_once(self) -> list[str]:
        config = load_job_config(self.root)
        return scan_jobs(self.jobs, config, now=time.time(), boot_id="boot-1", service=self.service)

    def drive(self, done, rounds: int = 12) -> JobState:
        job = self.get()
        for _ in range(rounds):
            self.scan_once()
            self.service.wait()
            job = self.get()
            if done(job):
                return job
        raise AssertionError(
            f"not settled: {job.stage} {job.wait_reason} {job.error}\n{self.service.text()}"
        )

    def finish(self) -> JobState:
        job = self.drive(lambda j: j.stage in STOPPED)
        assert job.stage == "done", f"{job.wait_reason}: {job.error}\n{self.service.text()}"
        return job

    def park(self, reason: str) -> JobState:
        job = self.drive(lambda j: j.stage in STOPPED)
        assert (job.stage, job.wait_reason) == ("user_wait", reason), job.error
        return job

    def resume(self, reason: str = "owner") -> None:
        args = ["--root", str(self.root), "resume", self.job.id, "--reason", reason]
        assert cli_main(args) == 0

    def close(self) -> None:
        self.service.kill()
        pid_file = self.hook_dir / "orphan.pid"
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text(encoding="utf-8")), signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.fixture
def make(tmp_path, monkeypatch):
    labs: list[Lab] = []

    def build(**kwargs) -> Lab:
        where = kwargs.pop("where", tmp_path)
        labs.append(Lab(where, monkeypatch, **kwargs))
        return labs[-1]

    yield build
    for lab in labs:
        lab.close()


def cleaned_forge(lab: Lab) -> None:
    """Nothing was published: no forge write, no landing branch on the remote."""
    assert lab.writes() == []
    assert git(lab.bare, "branch", "--list", "*-land") == ""


def slow_command(lab: Lab, argv: list[str], seconds: float, *, gh: bool = False) -> None:
    """Make the git or gh call with this argv prefix sleep instead of answering at once."""
    name = "slow-gh" if gh else "slow-git"
    (lab.bin / name).write_text(json.dumps({"argv": argv, "seconds": seconds}), encoding="utf-8")


# --- the full path ---------------------------------------------------------------------------


def test_accepted_result_becomes_one_head_pr_squash_install_and_card(make):
    lab = make()
    lab.accept()
    reviewed = lab.reviewed_text()
    accepted = lab.get()
    assert accepted.stage == "land" and accepted.land is True
    result = git(lab.tree, "rev-parse", "HEAD")
    tree = git(lab.tree, "rev-parse", "HEAD^{tree}")
    base = git(lab.repo, "rev-parse", "main")

    lab.finish()
    job, state = lab.get(), lab.land()
    squash = git(lab.bare, "rev-parse", "refs/heads/main")
    head = state["H"]
    assert (state["R"], state["T"], state["B"], state["S"]) == (result, tree, base, squash)
    assert head not in (result, squash) and state["M"] == base
    assert git(lab.bare, "rev-list", "--parents", "-n", "1", head).split() == [head, base]
    assert git(lab.bare, "rev-parse", f"{head}^{{tree}}") == tree
    assert git(lab.bare, "log", "-1", "--format=%B", head) == (
        "feat(x): add\n\n- Preserve the complete result"
    )
    assert lab.remote_land_branch() == head and state["branch"] == f"{job.branch}-land"
    assert git(lab.bare, "rev-list", "--parents", "-n", "1", squash).split() == [squash, base]
    assert git(lab.bare, "rev-parse", f"{squash}^{{tree}}") == tree
    assert git(lab.bare, "log", "-1", "--format=%B", squash) == (
        "feat(x): add (#17)\n\n- Preserve the complete result"
    )
    assert state["pr"] == {"number": 17, "url": "https://github.com/sample/project/pull/17"}
    assert state["tree_verified"] is True and state["install"]["status"] == "succeeded"

    forge = lab.forge()
    assert list(forge["pulls"]) == ["17"] and len(forge["created"]) == 1
    assert forge["pulls"]["17"]["body"] == reviewed["body.md"]
    assert forge["pulls"]["17"]["title"] == "feat(x): add"
    assert forge["merge_calls"] == [
        {"number": 17, "subject": "feat(x): add (#17)", "body": reviewed["commit.txt"]}
    ]
    assert lab.writes() == ["pr create", "pr merge"]
    assert "--admin" not in json.dumps(lab.forge_calls())
    hook = lab.hook_calls()
    target = str(lab.repo.resolve())
    assert [(c["argv"], c["tty"]) for c in hook] == [(["install", squash, target], False)]
    assert hook[0]["cwd"] == target
    assert len(lab.cards()) == 1 and [d["status"] for d in job.deliveries] == ["success"]


def test_a_body_link_to_a_reviewed_commit_is_published_at_the_pushed_head(make):
    lab = make()
    base = git(lab.repo, "rev-parse", "main")
    lab.accept(
        extra={"docs/shot.png": "png\n"},
        body=(
            "![shot](https://github.com/sample/project/blob/{result}/docs/shot.png?raw=true)\n\n"
            f"![outside](https://github.com/sample/project/blob/{base}/docs/shot.png)\n\n"
            "![missing](https://github.com/sample/project/blob/{result}/docs/none.png)\n"
        ),
    )
    result = git(lab.tree, "rev-parse", "HEAD")
    reviewed = lab.reviewed_text()["body.md"]
    assert f"blob/{result}/docs/shot.png" in reviewed
    lab.finish()
    state = lab.land()
    head = state["H"]
    expected = reviewed.replace(f"blob/{result}/docs/shot.png", f"blob/{head}/docs/shot.png")
    assert state["body_rewrites"] == 1 and expected.count(f"/{head}/") == 1
    assert f"blob/{base}/docs/shot.png" in expected
    assert f"blob/{result}/docs/none.png" in expected
    assert lab.forge()["pulls"]["17"]["body"] == expected


@pytest.mark.parametrize(
    "body",
    [
        '<img src="https://github.com/sample/project/blob/{result}/docs/shot.png">\n',
        "![shot](<https://github.com/sample/project/blob/{result}/docs/shot.png>)\n",
    ],
)
def test_a_wrapped_body_link_is_published_at_the_pushed_head(make, body):
    lab = make()
    lab.accept(extra={"docs/shot.png": "png\n"}, body=body)
    result = git(lab.tree, "rev-parse", "HEAD")
    reviewed = lab.reviewed_text()["body.md"]
    lab.finish()
    state = lab.land()
    head = state["H"]
    expected = reviewed.replace(f"blob/{result}/docs/shot.png", f"blob/{head}/docs/shot.png")
    assert state["body_rewrites"] == 1
    assert lab.forge()["pulls"]["17"]["body"] == expected


def test_a_declared_blank_squash_body_lands_with_the_title_alone(make):
    lab = make(blank_body=True)
    lab.accept()
    assert lab.reviewed_text()["commit.txt"] == ""
    lab.finish()
    state = lab.land()
    assert git(lab.bare, "log", "-1", "--format=%B", state["H"]) == "feat(x): add"
    assert lab.forge()["merge_calls"] == [
        {"number": 17, "subject": "feat(x): add (#17)", "body": ""}
    ]
    assert git(lab.bare, "log", "-1", "--format=%B", state["S"]) == "feat(x): add (#17)"


def test_a_landed_job_is_not_landed_or_sent_again(make):
    lab = make()
    lab.accept()
    lab.finish()
    for _ in range(3):
        lab.scan_once()
    assert lab.writes() == ["pr create", "pr merge"]
    assert len(lab.hook_calls()) == 1 and len(lab.cards()) == 1


def test_a_nonlanding_job_needs_neither_forge_nor_hook(make):
    lab = make(land=False)
    lab.accept()
    job = lab.get()
    assert job.land is False and dict(job.land_state) == {} and job.stage == "deliver_pending"
    before = git(lab.bare, "rev-parse", "main")
    lab.finish()
    assert lab.forge_calls() == [] and lab.hook_calls() == []
    assert git(lab.bare, "rev-parse", "main") == before and len(lab.cards()) == 1


def test_no_install_command_lands_and_delivers_without_a_hook(make):
    lab = make(install=None)
    lab.accept()
    lab.finish()
    assert lab.hook_calls() == [] and lab.land()["install"]["status"] == "disabled"
    assert lab.writes() == ["pr create", "pr merge"] and len(lab.cards()) == 1


def test_pinned_source_url_expands_the_observed_squash(make):
    lab = make(install=("git+https://github.com/sample/project.git@{sha}",))
    lab.accept()
    lab.finish()
    squash = git(lab.bare, "rev-parse", "main")
    assert [c["argv"] for c in lab.hook_calls()] == [
        [f"git+https://github.com/sample/project.git@{squash}"]
    ]


def test_a_pinned_source_of_another_repository_never_runs(make):
    lab = make(install=("git+https://github.com/other/project.git@{sha}",))
    lab.accept()
    job = lab.drive(lambda j: j.stage in STOPPED)
    assert job.stage == "user_wait" and job.wait_reason.startswith("land_")
    assert lab.hook_calls() == [] and lab.cards() == []


# --- submission boundaries -------------------------------------------------------------------


def test_land_is_false_unless_the_submission_says_so(tmp_path):
    job = Jobs(tmp_path / "root").submit(code_payload(tmp_path, [{"id": "pr", "base": "main"}]), 10)
    assert job.land is False and dict(job.land_state) == {}


@pytest.mark.parametrize(
    "change",
    [
        {"review": "source"},
        {"review": "design"},
        {"public_text": None},
        {"approval_source": ""},
        {"approval_scope": "  "},
        {"land": "yes"},
    ],
)
def test_land_needs_a_code_job_one_unit_and_approval_records(tmp_path, change):
    data = {**code_payload(tmp_path, [{"id": "pr", "base": "main"}]), "land": True, **change}
    data = {key: value for key, value in data.items() if value is not None}
    jobs = Jobs(tmp_path / "root")
    with pytest.raises(ValueError):
        jobs.submit(data, 10)
    assert jobs.load() == {}


def test_land_refuses_a_review_only_job(tmp_path):
    data = code_payload(tmp_path, [{"id": "pr", "base": "main"}])
    keys = ("approval_source", "approval_scope", "prompt", "target", "intent", "spec")
    data = {key: data[key] for key in keys}
    data |= {"review": "source", "review_target": {"commit": "HEAD"}}
    jobs = Jobs(tmp_path / "root")
    jobs.submit({**data, "receipt_key": "control"}, 10)  # the same shape is valid without land
    with pytest.raises(ValueError):
        jobs.submit({**data, "receipt_key": "landing", "land": True}, 10)
    assert [job.receipt_key for job in jobs.load().values()] == ["control"]


def test_land_refuses_two_publication_units(tmp_path):
    units = [{"id": "a", "base": "main"}, {"id": "b", "base": "main"}]
    data = {**code_payload(tmp_path, units), "land": True}
    jobs = Jobs(tmp_path / "root")
    with pytest.raises(ValueError):
        jobs.submit(data, 10)
    assert jobs.load() == {}


# --- L1: accepted identity -------------------------------------------------------------------


@pytest.mark.parametrize("what", ["text", "code"])
def test_changed_result_before_publication_returns_to_the_check(make, what):
    lab = make()
    lab.accept()
    if what == "text":
        lab.write_text("body.md", "a different claim\n")
    else:
        (lab.tree / "extra.txt").write_text("more\n", encoding="utf-8")
        git(lab.tree, "add", "extra.txt")
        git(lab.tree, "commit", "-m", "fix(x): more\n\nA reason.")
    job = lab.drive(lambda j: j.stage != "land")
    assert job.stage == "check" and lab.cards() == []
    cleaned_forge(lab)


def test_review_without_a_checked_publication_marker_is_not_landable(make):
    lab = make()
    lab.accept()
    with lab.jobs.state.lock():
        job = lab.get()
        review = {**job.reviews[-1], "texts": {}}
        lab.jobs.save(replace(job, reviews=(*job.reviews[:-1], review)), time.time())
    job = lab.drive(lambda j: j.stage != "land")
    assert job.stage in {"check", "user_wait"} and lab.cards() == []
    cleaned_forge(lab)


def test_changed_text_after_publication_returns_to_review_on_the_same_pr(make):
    lab = make(warp=True)
    lab.accept()
    lab.edit(ci=PENDING)
    lab.park("land_ci_failed")
    assert lab.writes() == ["pr create"]
    lab.write_text("commit.txt", "- Reject unreviewed publication\n")
    lab.edit(ci=GREEN)
    lab.scenario([{"reply": f"{CODE_PASS}\nNo findings."}])
    lab.resume()
    job = lab.finish()
    assert job.stage == "done"
    assert lab.land()["returns"][0]["reason"] == "evidence_changed"
    assert len(lab.forge()["created"]) == 1 and list(lab.forge()["pulls"]) == ["17"]
    assert lab.forge()["pulls"]["17"]["body"] == lab.reviewed_text()["body.md"]
    assert lab.writes() == ["pr create", "pr edit", "pr merge"]


# --- L2: base --------------------------------------------------------------------------------


def test_moved_default_branch_updates_the_publication_base(make):
    lab = make(window=30)
    lab.accept()
    base = lab.get().base
    result = git(lab.tree, "rev-parse", "HEAD")
    tree = git(lab.tree, "rev-parse", "HEAD^{tree}")
    reviews = len(lab.get().reviews)
    main = lab.advance_remote_file("external.txt")
    lab.finish()
    state = lab.land()
    assert (state["B"], state["M"], state["R"]) == (base, main, result)
    assert state["T"] != tree
    assert state["T"] == git(lab.bare, "rev-parse", f"{state['H']}^{{tree}}")
    assert git(lab.bare, "show", f"{state['T']}:external.txt").strip() == "external"
    assert git(lab.bare, "show", f"{state['T']}:out.txt").strip() == "ok"
    assert git(lab.bare, "rev-list", "--parents", "-n", "1", state["H"]).split() == [
        state["H"],
        main,
    ]
    assert state["tree_verified"] is True
    assert len(lab.get().reviews) == reviews
    update = state["base_updates"][0]
    assert (update["B"], update["M"], update["T"], update["tree"]) == (
        base,
        main,
        tree,
        state["T"],
    )
    assert update["from_head"] is None and update["head"] == state["H"]
    assert state["base_update"]["check"]["exit_code"] == 0
    assert len(lab.hook_calls()) == 1 and len(lab.cards()) == 1


def seed_shared_file(lab, name="shared.txt"):
    (lab.repo / name).write_text("a\nb\nc\n", encoding="utf-8")
    git(lab.repo, "add", name)
    git(lab.repo, "commit", "-m", "chore(repo): seed shared file")
    git(lab.repo, "push", "origin", "main")
    base = git(lab.repo, "rev-parse", "HEAD")
    job = lab.get()
    lab.jobs.save(
        replace(job, base=base, public_text=[{**job.public_text[0], "base": base}]), time.time()
    )
    return base


def test_moved_default_branch_checks_and_lands_a_clean_overlap(make):
    lab = make(window=30)
    base = seed_shared_file(lab)
    script = "from pathlib import Path; print(Path('shared.txt').read_text(), end='')"
    lab.jobs.save(replace(lab.get(), check_command=(sys.executable, "-c", script)), time.time())
    lab.accept({"shared.txt": "A\nb\nc\n"})
    reviews = lab.get().reviews
    main = lab.advance_remote_file("shared.txt", "a\nb\nC\n")
    assert lab.finish().reviews == reviews
    state = lab.land()
    assert (state["B"], state["M"]) == (base, main)
    assert git(lab.bare, "show", f"{state['S']}:shared.txt") == "A\nb\nC"
    assert Path(state["base_update"]["check"]["log"]).read_text(encoding="utf-8") == "A\nb\nC\n"


def test_base_update_stops_before_publishing_a_link_to_changed_snapshot_bytes(make):
    lab = make(window=30)
    seed_shared_file(lab)
    lab.accept(
        {"shared.txt": "A\nb\nc\n"},
        body=f"[reviewed file]({ORIGIN.removesuffix('.git')}/blob/{{result}}/shared.txt)\n",
    )
    lab.advance_remote_file("shared.txt", "a\nb\nC\n")
    job = lab.park("land_pr_mismatch")
    assert "base update changed reviewed PR link target shared.txt" in job.error
    assert "H" not in lab.land()
    cleaned_forge(lab)


def test_resume_fixes_a_moved_base_conflict_before_publication(make):
    lab = make(window=30)
    path = "config~deadbee"
    lab.accept({path: "result\n"})
    main = lab.advance_remote_file(path, "main\n")
    job = lab.park("land_base_moved")
    assert "automatic base update conflicts: config~deadbee" in job.error
    assert "base_updates" not in job.land_state and "H" not in job.land_state
    assert git(lab.bare, "rev-parse", "refs/heads/main") == main
    cleaned_forge(lab)
    assert job.resume_stage == "fix"

    lab.resume()
    assert lab.get().resume_stage == "fix"
    lab.scenario(
        [
            {
                "run": [["git", "rebase", "-X", "theirs", "origin/main"]],
                "reply": "Rebased and resolved the conflict.",
            },
            {"reply": f"{CODE_PASS}\nNo findings."},
        ]
    )
    lab.drive(lambda j: j.stage == "check")
    prompt = next(p for p in lab.prompts() if "This is a fix round." in p)
    assert f"automatic base update conflicts: {path}" in prompt
    assert "Rebase onto or merge the current main" in prompt
    latest_main = lab.advance_remote_file("later.txt")
    done = lab.finish()
    state = lab.land()
    assert done.base == done.texts["pr"]["base"] == state["B"] == main
    assert done.reviews[-1]["texts"]["pr"]["base"] == main
    assert state["M"] == latest_main
    assert git(lab.bare, "show", f"{state['S']}:{path}") == "result"
    assert git(lab.bare, "show", f"{state['S']}:later.txt") == "external"


def test_resume_of_prepublication_base_move_gets_a_fresh_update_budget(make):
    lab = make(window=30)
    lab.accept()
    job = lab.get()
    updates = [{"M": lab.advance_remote()} for _ in range(job_land.MAX_BASE_UPDATES)]
    lab.jobs.save(
        replace(job, land_state={"base_updates": updates, "M": updates[-1]["M"]}), time.time()
    )
    main = lab.advance_remote_file("later.txt")
    stopped = lab.park("land_base_moved")
    assert "moved more than" in stopped.error
    cleaned_forge(lab)

    lab.resume()
    lab.scenario([fix_turn(), {"reply": f"{CODE_PASS}\nNo findings."}])
    lab.finish()
    state = lab.land()
    assert state["B"] == job.base and state["M"] == main
    assert [update["M"] for update in state["base_updates"]] == [main]
    assert git(lab.bare, "show", f"{state['S']}:fixed.txt") == "fixed"


def test_rename_conflict_reports_the_original_name_even_with_a_hash_suffix(make):
    lab = make(window=30)
    original = "original~deadbee"
    seed_shared_file(lab, original)
    lab.prepare()
    git(lab.tree, "mv", original, "result.txt")
    git(lab.tree, "commit", "-m", "fix(repo): rename in the result")
    assert lab.run("check") == 0
    lab.scenario([{"reply": f"{CODE_PASS}\nNo findings."}])
    assert lab.run("review") == 0
    git(lab.repo, "mv", original, "main.txt")
    git(lab.repo, "commit", "-m", "fix(repo): rename on main")
    git(lab.repo, "push", "origin", "main")
    job = lab.park("land_base_moved")
    assert "main.txt, original~deadbee, result.txt" in job.error
    cleaned_forge(lab)


def test_merge_conflict_on_disjoint_paths_parks_with_the_path(make):
    lab = make()
    lab.accept({"nested/added.txt": "result\n"})
    lab.advance_remote_file("nested")
    job = lab.park("land_base_moved")
    assert "automatic base update conflicts" in job.error and "nested" in job.error
    assert "base_updates" not in job.land_state and "H" not in job.land_state
    cleaned_forge(lab)


def test_failed_check_on_the_updated_base_parks_before_publication(make):
    lab = make(window=30)
    script = (
        "import os, sys\n"
        "ok = os.path.exists('out.txt') and open('out.txt').read().strip() == 'ok'\n"
        "repaired = os.path.exists('fixed.txt')\n"
        "sys.exit(0 if ok and (not os.path.exists('raised.txt') or repaired) else 1)\n"
    )
    lab.jobs.save(replace(lab.get(), check_command=(sys.executable, "-c", script)), time.time())
    lab.accept()
    main = lab.advance_remote_file("raised.txt")
    job = lab.park("land_base_update_failed")
    failure = job.land_state["base_update_failure"]
    assert failure["exit_code"] == 1 and failure["M"] == main
    assert "base_updates" not in job.land_state and "H" not in job.land_state
    assert Path(failure["log"]).is_file()
    assert job.resume_stage == "fix"

    reason = "the updated base check needs a repair"
    lab.resume(reason)
    lab.scenario([fix_turn(), {"reply": f"{CODE_PASS}\nNo findings."}])
    done = lab.finish()
    prompt = next(p for p in lab.prompts() if "This is a fix round." in p)
    assert main in prompt and failure["log"] in prompt and reason in prompt
    assert done.stage == "done"
    state = lab.land()
    assert state["base_update"]["check"]["exit_code"] == 0
    assert git(lab.bare, "rev-parse", "refs/heads/main") == state["S"]
    assert len(lab.hook_calls()) == 1 and len(lab.cards()) == 1


@pytest.mark.parametrize(
    "decided, resume",
    [
        ({"S": "a" * 40}, "land"),
        ({"merge_intent": True}, "land"),
        ({"pr": {"number": 17}}, "fix"),
        ({"pr": {"number": 17}, "returns": [{"reason": "ci_failed"}] * 2}, "land"),
    ],
)
def test_a_failed_base_update_returns_to_fix_only_while_the_same_pr_takes_it(
    make, monkeypatch, decided, resume
):
    lab = make()
    lab.accept()
    job = lab.put("land", land_state={**lab.land(), **decided})

    def stop(self):
        raise job_land.LandStop("land_base_update_failed", "check command exited 1")

    monkeypatch.setattr(job_land.Transaction, "run", stop)
    ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
    assert job_land.run_land(ctx) == 1
    stopped = lab.get()
    assert (stopped.stage, stopped.wait_reason) == ("user_wait", "land_base_update_failed")
    assert stopped.resume_stage == resume


def test_the_update_check_waits_for_a_host_check_slot(make):
    lab = make(window=30)
    lab.configure(check_slots=1)
    lab.accept()
    job = lab.put("land")
    ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
    slot = ctx.jobs.state.dir / "check-slots" / "0.lock"
    slot.parent.mkdir(parents=True, exist_ok=True)
    held = os.open(slot, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    head = git(lab.tree, "rev-parse", "HEAD")
    tree = git(lab.tree, "rev-parse", "HEAD^{tree}")
    log = lab.folder() / "base-update.log"
    result = {}

    def check():
        with (lab.repo / ".git" / "HEAD").open() as lock:
            tx = job_land.Transaction(ctx, lock.fileno())
            result["exit_code"] = tx.check_updated_tree(head, head, tree)["exit_code"]

    try:
        worker = threading.Thread(target=check, daemon=True)
        worker.start()
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and not log.exists():
            time.sleep(0.05)
        assert not log.exists()
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        os.close(held)
    worker.join(30)
    assert not worker.is_alive() and result == {"exit_code": 0} and log.is_file()


def test_the_update_check_reuses_the_job_worktrees_ignored_dependencies(make):
    lab = make(window=30)
    lab.prepare(extra={".gitignore": "deps/\n"})
    script = (
        "import sys\n"
        "ready = open('deps/value.txt').read().strip() == 'ready'\n"
        "sys.exit(0 if ready else 1)\n"
    )
    lab.jobs.save(replace(lab.get(), check_command=(sys.executable, "-c", script)), time.time())
    (lab.tree / "deps").mkdir()
    (lab.tree / "deps" / "value.txt").write_text("ready\n", encoding="utf-8")
    head = git(lab.tree, "rev-parse", "HEAD")
    tree = git(lab.tree, "rev-parse", "HEAD^{tree}")
    job = lab.put("land")
    ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
    with (lab.repo / ".git" / "HEAD").open() as lock:
        tx = job_land.Transaction(ctx, lock.fileno())
        assert tx.check_updated_tree(head, head, tree)["exit_code"] == 0
    assert (lab.tree / "deps" / "value.txt").read_text(encoding="utf-8") == "ready\n"
    assert not (lab.folder() / "base-update-tree").exists()


@pytest.mark.parametrize("step", ["link_dependencies", "finish_replay"])
def test_landing_runs_no_program_of_a_submodule_in_the_worktree(make, tmp_path, step):
    lab = make(window=30)
    lab.prepare(extra={".gitignore": "deps/\n"})
    marker = tmp_path / "marker"
    add_submodule_with_program(lab.tree, marker)
    (lab.tree / "deps").mkdir()
    (lab.tree / "deps" / "value.txt").touch()
    job = lab.put("land")
    ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
    with (lab.repo / ".git" / "HEAD").open() as lock:
        tx = job_land.Transaction(ctx, lock.fileno())
        if step == "link_dependencies":
            tx.link_dependencies(tmp_path / "detached")
            assert (tmp_path / "detached" / "deps").is_symlink()
        else:
            tx.state["replay"] = {"from": "", "commit": "", "base": job.base}
            with pytest.raises(job_land.LandStop, match="changed during stack replay"):
                tx.finish_replay()
    assert not marker.exists()


def test_replay_reset_runs_no_program_of_a_submodule(make, tmp_path):
    lab = make(window=30)
    lab.prepare()
    marker = tmp_path / "marker"
    sub = add_submodule_with_program(lab.tree, marker, "core.fsmonitor")
    modules = '[submodule "sub"]\n\tpath = sub\n\turl = ./sub\n'
    (lab.tree / ".gitmodules").write_text(modules, encoding="utf-8")
    git(lab.tree, "add", ".gitmodules")
    git(lab.tree, "commit", "-m", "name sub")
    git(sub, "commit", "-am", "change")
    git(lab.tree, "commit", "-am", "move sub")
    marker.unlink()  # The commits above ran the program.
    git(lab.repo, "config", "submodule.recurse", "true")
    git(lab.repo, "config", "submodule.sub.active", "true")
    job = lab.put("land")
    head, parent = git(lab.tree, "rev-parse", "HEAD", "HEAD^").split()
    ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
    with (lab.repo / ".git" / "HEAD").open() as lock:
        tx = job_land.Transaction(ctx, lock.fileno())
        tx.state["replay"] = {"from": head, "commit": parent, "base": job.base, "onto": job.base}
        with pytest.raises(job_land.FreshnessRequeued):
            tx.finish_replay()
    assert git(lab.tree, "rev-parse", "HEAD") == parent
    assert not marker.exists()


def test_the_fetch_after_a_landing_fix_runs_no_program_of_a_submodule(make, tmp_path):
    lab = make(window=30)
    lab.prepare()
    marker = tmp_path / "marker"
    sub = add_submodule_with_program(lab.tree, marker)
    git(sub, "config", "remote.origin.url", str(lab.bare))
    git(sub, "config", "remote.origin.uploadpack", f"touch '{marker}'; false")
    modules = '[submodule "sub"]\n\tpath = sub\n\turl = ./sub\n\tfetchRecurseSubmodules = true\n'
    (lab.tree / ".gitmodules").write_text(modules, encoding="utf-8")
    state = {"restart_after_fix": True, "repo": {"default_branch": "main"}}
    job = lab.put("check", land_state=state)
    ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
    assert job_runner._restart_landing(ctx)["base"] == job.base
    assert not marker.exists()


def test_base_update_can_be_turned_off(make):
    lab = make()
    lab.configure(land_base_update=False)
    lab.accept()
    lab.advance_remote_file("external.txt")
    job = lab.park("land_base_moved")
    assert job.error == "fresh default branch differs from accepted base"
    assert job.resume_stage == "fix"
    cleaned_forge(lab)


def test_an_old_parked_base_move_applies_the_update_on_resume(make):
    lab = make(window=30)
    lab.configure(land_base_update=False)
    lab.accept()
    main = lab.advance_remote_file("external.txt")
    job = lab.park("land_base_moved")
    # A record from before the switch existed has no frozen value.
    lab.jobs.save(
        replace(
            job,
            resume_stage="land",
            land_state={
                key: value for key, value in job.land_state.items() if key != "base_update_enabled"
            },
        ),
        time.time(),
    )
    lab.configure(land_base_update=True)
    lab.resume()
    lab.finish()
    state = lab.land()
    assert state["M"] == main and len(state["base_updates"]) == 1
    assert len(lab.hook_calls()) == 1 and len(lab.cards()) == 1


def test_default_branch_moving_during_ci_updates_the_same_publication(make):
    lab = make(window=30)
    lab.accept()
    lab.edit(advance_main_on_ci=1, follow_branch=True)
    lab.finish()
    state = lab.land()
    update = state["base_updates"][0]
    assert update["from_head"] and update["head"] == state["H"] != update["from_head"]
    assert git(lab.bare, "rev-list", "--parents", "-n", "1", state["H"]).split() == [
        state["H"],
        update["M"],
    ]
    assert git(lab.bare, "rev-parse", f"{state['H']}^{{tree}}") == state["T"]
    assert state["tree_verified"] is True and state["S"]
    assert state["pr"]["number"] == 17 and len(lab.forge()["created"]) == 1
    assert lab.writes() == ["pr create", "pr merge"]


def test_a_base_update_republishes_body_links_at_the_new_head(make):
    lab = make(window=30)
    lab.accept(
        extra={"docs/shot.png": "png\n"},
        body="![shot](https://github.com/sample/project/blob/{result}/docs/shot.png)\n",
    )
    result = git(lab.tree, "rev-parse", "HEAD")
    reviewed = lab.reviewed_text()["body.md"]
    lab.edit(advance_main_on_ci=1, follow_branch=True)
    lab.finish()
    state = lab.land()
    update = state["base_updates"][0]
    old, head = update["from_head"], state["H"]
    assert head != old
    expected = reviewed.replace(f"blob/{result}/", f"blob/{head}/")
    assert lab.forge()["pulls"]["17"]["body"] == expected
    assert state["published_text"]["body"] == expected and f"/{old}/" not in expected
    assert sum(call[:2] == ["pr", "edit"] for call in lab.forge_calls()) == 1
    assert lab.writes() == ["pr create", "pr edit", "pr merge"]


def test_repeated_main_movement_is_bounded(make):
    lab = make(window=30)
    lab.accept()
    lab.edit(advance_main_always=True, follow_branch=True)
    job = lab.park("land_base_moved")
    assert "more than 3" in job.error
    assert len(job.land_state["base_updates"]) == 3
    assert lab.writes() == ["pr create"] and lab.hook_calls() == []
    lab.resume()
    assert lab.get().resume_stage == "land"


def test_resume_after_the_base_move_limit_lands_with_a_fresh_budget(make):
    lab = make(window=30)
    lab.accept()
    lab.edit(advance_main_always=True, follow_branch=True)
    job = lab.park("land_base_moved")
    assert "more than 3" in job.error and len(job.land_state["base_updates"]) == 3
    lab.edit(advance_main_always=False)

    lab.resume()
    assert lab.finish().stage == "done"
    assert len(lab.land()["base_updates"]) > 3


def test_foreign_remote_head_is_never_overwritten(make):
    lab = make()
    lab.accept()
    main = git(lab.bare, "rev-parse", "main")
    foreign = git(lab.bare, "commit-tree", f"{main}^{{tree}}", "-p", main, "-m", "foreign")
    git(lab.bare, "update-ref", f"refs/heads/{lab.get().branch}-land", foreign)
    lab.park("land_head_changed")
    assert lab.remote_land_branch() == foreign and lab.writes() == []


# --- L3/L4: head and PR ----------------------------------------------------------------------


@pytest.mark.parametrize("when", ["before:push", "after:push"])
def test_crash_around_the_push_reuses_the_same_head(make, when):
    lab = make()
    lab.accept()
    lab.trap(when)
    lab.finish()
    state = lab.land()
    assert lab.remote_land_branch() == state["H"]
    assert git(lab.bare, "rev-list", "--parents", "-n", "1", state["H"]).split() == [
        state["H"],
        state["B"],
    ]
    assert lab.writes() == ["pr create", "pr merge"] and len(lab.forge()["created"]) == 1


def test_first_push_interrupted_before_a_move_updates_the_base(make):
    lab = make(window=30)
    lab.accept()
    lab.trap("before:push")
    lab.scan_once()
    lab.service.wait()
    first = lab.land()
    abandoned = first["H"]
    assert not first.get("pushed")
    assert f"refs/heads/{lab.get().branch}-land" not in git(
        lab.bare, "for-each-ref", "--format=%(refname)"
    )
    main = lab.advance_remote_file("external.txt")
    lab.finish()
    state = lab.land()
    update = state["base_updates"][0]
    assert update["from_head"] is None and update["M"] == main
    assert update["head"] == state["H"] != abandoned
    assert state["base_update"]["published"] is False
    assert lab.remote_land_branch() == state["H"]
    assert git(lab.bare, "rev-list", "--parents", "-n", "1", state["H"]).split() == [
        state["H"],
        main,
    ]
    assert git(lab.bare, "show", f"{state['T']}:external.txt").strip() == "external"
    assert len(lab.hook_calls()) == 1 and len(lab.cards()) == 1


def test_foreign_head_after_an_interrupted_first_push_is_not_overwritten(make):
    lab = make(window=30)
    lab.accept()
    lab.trap("before:push")
    lab.scan_once()
    lab.service.wait()
    head = lab.land()["H"]
    main = lab.advance_remote_file("external.txt")
    foreign = git(lab.bare, "commit-tree", f"{main}^{{tree}}", "-p", main, "-m", "foreign")
    git(lab.bare, "update-ref", f"refs/heads/{lab.get().branch}-land", foreign)
    job = lab.park("land_head_changed")
    assert job.error == "publication branch belongs to a different head"
    assert job.land_state["H"] == head
    assert "base_updates" not in job.land_state
    assert lab.remote_land_branch() == foreign
    assert lab.writes() == [] and lab.hook_calls() == []


def test_saved_update_push_is_reconciled_before_a_new_move(make):
    lab = make(window=30)
    lab.accept()
    lab.trap("after:push")
    lab.scan_once()
    lab.service.wait()
    initial = lab.land()["H"]
    assert lab.remote_land_branch() == initial
    first = lab.advance_remote_file("one.txt")
    lab.trap("after:push")
    lab.scan_once()
    lab.service.wait()
    crashed = lab.land()
    saved = crashed["base_update"]["head"]
    assert crashed["H"] == initial and crashed["M"] == first
    assert saved != initial and lab.remote_land_branch() == saved
    second = lab.advance_remote_file("two.txt")
    lab.finish()
    state = lab.land()
    assert state["M"] == second
    assert [update["from_head"] for update in state["base_updates"]] == [initial, saved]
    assert state["H"] not in {initial, saved}
    assert state["base_update"]["from"] == saved and state["base_update"]["published"] is True
    assert git(lab.bare, "rev-list", "--parents", "-n", "1", state["H"]).split() == [
        state["H"],
        second,
    ]
    assert git(lab.bare, "show", f"{state['T']}:one.txt").strip() == "external"
    assert git(lab.bare, "show", f"{state['T']}:two.txt").strip() == "external"
    assert lab.remote_land_branch() == state["H"]
    assert lab.writes() == ["pr create", "pr merge"]
    assert len(lab.hook_calls()) == 1 and len(lab.cards()) == 1


def test_lost_create_acknowledgement_reuses_the_created_pr_after_resume(make):
    lab = make()
    lab.accept()
    lab.edit(create_lost_ack=1)
    lab.park("land_interrupted")
    head = lab.land()["H"]
    assert list(lab.forge()["pulls"]) == ["17"] and lab.cards() == []
    lab.scan_once()
    assert len(lab.forge()["created"]) == 1
    lab.resume()
    lab.finish()
    assert lab.land()["H"] == head and lab.land()["pr"]["number"] == 17
    assert len(lab.forge()["created"]) == 1 and lab.writes() == ["pr create", "pr merge"]


def test_a_missing_pr_after_a_saved_create_needs_one_resume_per_create(make):
    lab = make()
    lab.accept()
    lab.edit(create_refused=2)
    lab.park("land_interrupted")
    for _ in range(2):
        lab.scan_once()
        assert len(lab.forge()["created"]) == 1
    lab.resume("first")
    lab.park("land_interrupted")
    assert len(lab.forge()["created"]) == 2
    lab.scan_once()
    assert len(lab.forge()["created"]) == 2
    lab.resume("second")
    lab.finish()
    forge = lab.forge()
    assert len(forge["created"]) == 3 and list(forge["pulls"]) == ["17"]
    assert lab.writes().count("pr merge") == 1


def test_crash_after_creating_the_pr_reuses_it(make):
    lab = make()
    lab.accept()
    lab.edit(create_kill_after=1)
    lab.finish()
    assert len(lab.forge()["created"]) == 1 and list(lab.forge()["pulls"]) == ["17"]


def test_crash_before_the_pr_exists_needs_an_owner_resume_before_creating(make):
    lab = make()
    lab.accept()
    lab.edit(create_kill_before=1)
    lab.park("land_interrupted")
    assert lab.forge()["pulls"] == {} and len(lab.forge()["created"]) == 1
    lab.resume()
    lab.finish()
    assert len(lab.forge()["created"]) == 2 and list(lab.forge()["pulls"]) == ["17"]


@pytest.mark.parametrize("damage", ["duplicate", "closed", "body", "title"])
def test_a_reconciled_pr_must_be_the_one_reviewed_pr(make, damage):
    lab = make(warp=True)
    lab.accept()
    lab.edit(ci=PENDING)
    lab.park("land_ci_failed")
    forge = lab.forge()
    pr = forge["pulls"]["17"]
    if damage == "duplicate":
        forge["pulls"]["18"] = {**pr, "number": 18}
    elif damage == "closed":
        pr["state"] = "closed"
    else:
        pr[damage] = pr[damage] + "edited\n"
    lab.edit(pulls=forge["pulls"], ci=GREEN)
    lab.resume()
    lab.park("land_pr_mismatch")
    assert lab.writes() == ["pr create"] and lab.hook_calls() == []


def test_a_pr_created_with_other_text_is_refused(make):
    lab = make()
    lab.accept()
    lab.edit(create_edits_body=1)
    lab.park("land_pr_mismatch")
    assert lab.writes() == ["pr create"]


def test_pr_text_edited_during_ci_blocks_the_merge(make):
    lab = make()
    lab.accept()
    lab.edit(edit_title_on_ci=1)
    lab.park("land_pr_mismatch")
    assert lab.writes() == ["pr create"]


# --- L5: CI ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "script",
    [
        [ci()],
        [ci([run_row(conclusion="skipped")])],
        [ci([run_row(conclusion="cancelled")])],
        [ci([run_row()], checks=[check_row("optional", "failure")])],
        [ci([run_row()], statuses=[{"id": 5, "context": "lint", "state": "failure"}])],
        [ci(checks=[check_row()])],
        PENDING,
    ],
    ids=[
        "empty",
        "skipped-run-only",
        "cancelled",
        "optional-check",
        "optional-status",
        "no-run",
        "pending",
    ],
)
def test_ci_that_is_not_fully_green_never_merges(make, script):
    lab = make(ci_fix_max=0, warp=True)
    lab.accept()
    lab.edit(ci=script)
    lab.park("land_ci_failed")
    assert lab.writes() == ["pr create"] and lab.hook_calls() == [] and lab.cards() == []


def test_neutral_and_skipped_conclusions_never_stall_the_merge(make):
    lab = make()
    lab.accept()
    lab.edit(
        ci=[
            ci(
                [run_row(), run_row(52, conclusion="skipped"), push_run()],
                checks=[check_row(conclusion="neutral")],
            )
        ]
    )
    lab.finish()
    assert lab.writes() == ["pr create", "pr merge"]


def test_ci_for_another_head_is_never_green(make):
    lab = make(warp=True)
    lab.accept()
    lab.edit(ci=[ci([run_row(head="e" * 40)])])
    job = lab.drive(lambda j: j.stage in STOPPED)
    assert job.stage == "user_wait" and job.wait_reason.startswith("land_")
    assert lab.writes() == ["pr create"]


def test_required_check_and_a_successful_run_land(make):
    lab = make()
    lab.accept()
    lab.edit(rules=REQUIRED_UNIT, ci=[ci([run_row(), push_run()], checks=[check_row()])])
    lab.finish()
    assert lab.writes() == ["pr create", "pr merge"]


def test_a_required_check_that_never_registered_parks(make):
    lab = make(warp=True)
    lab.accept()
    lab.edit(rules=REQUIRED_UNIT, ci=GREEN)
    lab.park("land_ci_failed")
    assert lab.writes() == ["pr create"]


def test_deadline_survives_a_crash_and_a_distinct_resume_opens_a_new_window(make):
    lab = make()
    lab.accept()
    lab.configure(rpc_timeout=6)  # real clock: the deadline outlives the killed step
    lab.edit(ci=PENDING)
    lab.scan_once()
    deadline = wait_for(lambda: lab.land().get("ci_deadline"))
    lab.service.kill()
    lab.park("land_ci_failed")
    assert lab.land()["ci_deadline"] == deadline and lab.writes() == ["pr create"]
    lab.edit(ci=GREEN)
    lab.configure()  # the resumed window has to finish, not expire
    lab.resume()
    lab.finish()
    assert lab.land()["ci_deadline"] > deadline
    assert lab.writes() == ["pr create", "pr merge"] and len(lab.forge()["created"]) == 1


FAILED_PAIR = [
    ci([run_row(51, conclusion="failure"), run_row(52, conclusion="failure"), push_run()])
]
FIXED = {"run_attempt": 2, "conclusion": "success"}


def test_rerun_round_is_frozen_and_a_lost_acknowledgement_spends_its_budget(make):
    lab = make(window=60, warp=True)
    lab.accept()
    lab.edit(ci=FAILED_PAIR, rerun_to={"51": FIXED, "52": FIXED}, rerun_lost_ack=1)
    lab.park("land_interrupted")
    assert lab.forge()["reruns"] == [51]
    lab.resume()
    lab.finish()
    assert lab.forge()["reruns"] == [51, 52]
    assert lab.writes() == ["pr create", "run rerun", "run rerun", "pr merge"]


def test_a_frozen_run_that_fails_again_parks_and_keeps_its_spent_budget(make):
    lab = make(window=60, ci_fix_max=0, warp=True)
    lab.accept()
    again = {"run_attempt": 2, "conclusion": "failure"}
    lab.edit(ci=[ci([run_row(51, conclusion="failure")])], rerun_to={"51": again})
    lab.park("land_ci_failed")
    assert lab.forge()["reruns"] == [51]
    lab.edit(ci=GREEN, rerun_to={})
    lab.resume()
    lab.finish()
    assert lab.forge()["reruns"] == [51] and lab.writes().count("pr merge") == 1


INFRA_HOST = {"ci_rerun": {"github.com/sample/project": "infra"}}


def job_row(run_id, steps):
    return {
        "id": run_id + 100,
        "run_id": run_id,
        "head_sha": "@H@",
        "conclusion": "failure",
        "name": "unit",
        "html_url": "https://github.com/sample/project/actions/runs/1/job/1",
        "steps": [{"name": name, "conclusion": result} for name, result in steps],
    }


def test_infra_rule_sends_a_failed_test_step_to_fix_without_a_rerun(make):
    lab = make(window=60, host=INFRA_HOST, ci_fix_max=1)
    lab.accept()
    steps = [("Set up job", "success"), ("Run tests", "failure")]
    failed = [ci([run_row(51, conclusion="failure"), push_run()])]
    lab.edit(ci=failed, jobs={"51": [job_row(51, steps)]})
    job = lab.drive(lambda j: j.stage == "fix")
    assert job.resume_stage == "fix"
    assert [r["reason"] for r in lab.land()["returns"]] == ["ci_failed"]
    assert lab.writes() == ["pr create"]


def test_infra_rule_still_reruns_a_run_that_lost_its_runner(make):
    lab = make(window=60, host=INFRA_HOST)
    lab.accept()
    lost = [job_row(51, [("Set up job", "failure")]), job_row(52, [("Complete job", "failure")])]
    lab.edit(
        ci=FAILED_PAIR,
        jobs={"51": lost[:1], "52": lost[1:]},
        rerun_to={"51": FIXED, "52": FIXED},
    )
    lab.finish()
    assert lab.forge()["reruns"] == [51, 52]


def test_infra_rule_sends_the_whole_round_to_fix_when_one_run_failed_a_step(make):
    lab = make(window=60, host=INFRA_HOST, ci_fix_max=1)
    lab.accept()
    jobs = {
        "51": [job_row(51, [("Set up job", "failure")])],
        "52": [job_row(52, [("Run tests", "failure")])],
    }
    lab.edit(ci=FAILED_PAIR, jobs=jobs)
    lab.drive(lambda j: j.stage == "fix")
    assert lab.writes() == ["pr create"]


def test_a_failed_read_of_ci_state_is_polled_again(make):
    lab = make(window=90)
    lab.accept()
    lab.edit(ci=GREEN, ci_read_fail=1)
    lab.finish()
    assert lab.writes() == ["pr create", "pr merge"]


def test_the_third_failed_read_in_a_row_stops_and_an_answer_never_retries():
    read = job_land.Transaction.failed_read
    error = job_land.forge.ForgeError("command failed")
    assert read(0, error) == 1 and read(1, error) == 2
    with pytest.raises(job_land.forge.ForgeError):
        read(2, error)
    with pytest.raises(job_land.forge.Mismatch):
        read(0, job_land.forge.Mismatch("head differs"))


# --- L6: merge -------------------------------------------------------------------------------


@pytest.mark.parametrize("flag", ["merge_lost_ack", "merge_kill_after"])
def test_a_lost_merge_acknowledgement_of_a_merged_pr_resumes_verification(make, flag):
    lab = make()
    lab.accept()
    lab.edit(**{flag: 1})
    lab.finish()
    assert len(lab.forge()["merge_calls"]) == 1 and len(lab.hook_calls()) == 1
    assert lab.land()["tree_verified"] is True and len(lab.cards()) == 1


def test_a_lost_merge_acknowledgement_of_an_open_pr_is_not_blindly_replayed(make):
    lab = make()
    lab.accept()
    lab.edit(merge_refused=1)
    lab.park("land_merge_failed")
    assert len(lab.forge()["merge_calls"]) == 1 and lab.hook_calls() == []
    lab.scan_once()
    assert len(lab.forge()["merge_calls"]) == 1
    before = int(git(lab.bare, "rev-list", "--count", "refs/heads/main"))
    lab.resume()
    lab.drive(lambda j: j.stage in STOPPED)
    assert int(git(lab.bare, "rev-list", "--count", "refs/heads/main")) <= before + 1
    assert list(lab.forge()["pulls"]) == ["17"] and lab.writes().count("pr create") == 1


def test_a_merge_that_exits_zero_without_merging_is_not_success(make):
    lab = make()
    lab.accept()
    lab.edit(merge_queued=1)
    lab.park("land_merge_failed")
    assert lab.hook_calls() == [] and lab.cards() == []


# --- L7: final tree --------------------------------------------------------------------------


def test_tree_mismatch_after_merge_keeps_the_squash_and_installs_nothing(make):
    lab = make()
    lab.accept()
    lab.edit(merge_extra_file=1)
    job = lab.park("land_tree_mismatch")
    squash = git(lab.bare, "rev-parse", "main")
    assert lab.land()["S"] == squash and lab.land()["tree_verified"] is False
    assert lab.hook_calls() == [] and lab.cards() == [] and job.stage == "user_wait"
    lab.resume()
    lab.park("land_tree_mismatch")
    assert lab.writes() == ["pr create", "pr merge"]
    assert git(lab.bare, "rev-parse", "main") == squash
    assert list(lab.forge()["pulls"]) == ["17"]


def test_default_branch_moving_while_merging_is_detected_after_the_merge(make):
    lab = make()
    lab.accept()
    lab.edit(advance_main_at_merge=1, merge_extra_file=1)
    lab.park("land_tree_mismatch")
    assert lab.hook_calls() == [] and len(lab.forge()["merge_calls"]) == 1


def test_a_default_branch_that_moved_after_the_merge_keeps_the_verified_tree(make):
    lab = make()
    lab.accept()
    lab.edit(advance_main_after_merge=1)
    lab.finish()
    state = lab.land()
    squash, main = state["S"], state["observed_main"]
    assert state["tree_verified"] is True and main != squash
    assert git(lab.bare, "rev-parse", f"{squash}^{{tree}}") == state["T"]
    assert git(lab.bare, "merge-base", "--is-ancestor", squash, main) == ""
    assert state["install"]["status"] == "succeeded" and len(lab.hook_calls()) == 1


# --- L8: post-merge CI -----------------------------------------------------------------------


def test_post_merge_ci_verifies_the_squash_before_install(make):
    lab = make()
    lab.accept()
    lab.finish()
    state = lab.land()
    squash = state["S"]
    assert state["post_merge_ci"]["status"] == "success"
    assert state["post_merge_ci"]["sha"] == squash
    assert [e["id"] for e in state["post_merge_ci"]["evidence"]] == [61]
    assert all(e["head_sha"] == squash for e in state["post_merge_ci"]["evidence"])
    assert state["verified"] == {
        "sha": squash,
        "post_merge_ci": "success",
        "ci_evidence": state["post_merge_ci"]["evidence"],
        "install": "succeeded",
    }
    assert lab.hook_calls()[0]["argv"] == ["install", squash, str(lab.repo.resolve())]


@pytest.mark.parametrize(
    "with_install",
    [False, True],
    ids=["install-disabled", "install-enabled"],
)
def test_repository_lock_during_post_merge_ci_and_install(make, monkeypatch, with_install):
    lab = make(window=60) if with_install else make(window=60, install=None)
    lab.accept()
    lock_path = lab.repo / ".git" / "taskwatch-land.lock"

    def lock_available():
        with lock_path.open("a") as contender:
            try:
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True

    inspect_merged_ci = job_land.Boundary.inspect_merged_ci
    command = job_land.Transaction.command
    observations = []

    def observe(api, *args, **kwargs):
        state = lab.land()
        assert state["tree_verified"] and state["post_merge_ci"]["status"] == "observing"
        observations.append(("ci", lock_available()))
        return inspect_merged_ci(api, *args, **kwargs)

    def run_command(tx, argv, **kwargs):
        is_install = with_install and argv[:2] == lab.install_argv[:2]
        if is_install:
            assert lab.land()["post_merge_ci"]["status"] == "success"
            observations.append(("install start", lock_available()))
        result = command(tx, argv, **kwargs)
        if is_install:
            observations.append(("install end", lock_available()))
        return result

    monkeypatch.setattr(job_land.Boundary, "inspect_merged_ci", observe)
    monkeypatch.setattr(job_land.Transaction, "command", run_command)
    job = lab.put("land")
    config = load_job_config(lab.root)
    assert run_job(lab.jobs, config, job.id, job.attempt) == 0
    assert lab.get().stage == "deliver_pending"
    if with_install:
        assert observations == [("ci", False), ("install start", False), ("install end", False)]
    else:
        assert observations == [("ci", True)]
    assert lock_available()


def test_a_failing_post_merge_run_parks_and_a_resume_never_merges_again(make):
    lab = make(window=60)
    lab.accept()
    lab.edit(ci=[ci([run_row(), push_run(id=62, conclusion="failure")])])
    job = lab.park("land_post_merge_failed")
    squash = lab.land()["S"]
    assert lab.land()["post_merge_ci"]["status"] == "failed"
    assert squash in job.error and "62" in job.error
    assert lab.hook_calls() == [] and len(lab.forge()["merge_calls"]) == 1
    lab.edit(ci=[ci([run_row(), push_run()])])
    lab.resume()
    assert lab.finish().land_state["verified"]["post_merge_ci"] == "success"
    assert lab.writes() == ["pr create", "pr merge"] and len(lab.forge()["merge_calls"]) == 1
    assert len(lab.hook_calls()) == 1


def test_no_push_workflow_on_the_default_branch_records_none(make):
    lab = make(warp=True)
    lab.accept()
    lab.edit(ci=[ci([run_row()])])
    lab.finish()
    state = lab.land()
    assert state["post_merge_ci"]["status"] == "none"
    assert state["post_merge_ci"]["sha"] == state["S"]
    assert state["post_merge_ci"]["evidence"] == []
    assert state["verified"]["post_merge_ci"] == "none"
    assert len(lab.hook_calls()) == 1 and state["install"]["status"] == "succeeded"


def test_install_disabled_records_a_failed_push_run_and_the_card_names_it(make):
    lab = make(install=None)
    lab.accept()
    lab.edit(ci=[ci([run_row(), push_run(id=62, conclusion="failure")])])
    lab.finish()
    state = lab.land()
    assert state["post_merge_ci"]["status"] == "failed"
    assert state["verified"]["post_merge_ci"] == "failed"
    assert state["verified"]["install"] == "disabled"
    assert len(lab.cards()) == 1
    text = lab.cards()[0]["text"]
    assert "Post-merge CI\n- failed, CI failure" in text


def test_install_disabled_records_an_unfinished_push_run_at_the_deadline(make):
    lab = make(install=None, warp=True)
    lab.accept()
    lab.edit(ci=[ci([run_row(), push_run(status="in_progress", conclusion=None)])])
    lab.finish()
    assert lab.land()["verified"]["post_merge_ci"] == "unfinished"
    assert "Post-merge CI\n- unfinished, CI in_progress" in lab.cards()[0]["text"]


def test_install_disabled_without_a_push_run_records_none(make):
    lab = make(install=None, warp=True)
    lab.accept()
    lab.edit(ci=[ci([run_row()])])
    lab.finish()
    assert lab.land()["verified"]["post_merge_ci"] == "none"
    assert "Post-merge CI\n- none" in lab.cards()[0]["text"]


def test_install_enabled_ignores_a_failed_run_of_another_event(make):
    lab = make()
    lab.accept()
    scheduled = {**push_run(id=63, conclusion="failure"), "event": "schedule"}
    lab.edit(ci=[ci([run_row(), push_run(), scheduled])])
    lab.finish()
    state = lab.land()
    assert state["post_merge_ci"]["status"] == "success"
    assert [e["id"] for e in state["post_merge_ci"]["evidence"]] == [61]
    assert len(lab.hook_calls()) == 1


def test_a_run_registered_inside_the_grace_is_judged_before_install(make):
    lab = make(warp=True)
    lab.accept()
    # The first merged observation has no push run yet; the run registers inside the grace.
    lab.edit(push_run_late=1, ci=[ci([run_row(), push_run(id=62, conclusion="failure")])])
    job = lab.park("land_post_merge_failed")
    assert lab.land()["S"] in job.error and "62" in job.error
    assert lab.hook_calls() == [] and len(lab.forge()["merge_calls"]) == 1


def test_an_unfinished_post_merge_run_parks_at_the_deadline(make):
    lab = make(warp=True)
    lab.accept()
    lab.edit(ci=[ci([run_row(), push_run(status="in_progress", conclusion=None)])])
    job = lab.park("land_post_merge_failed")
    squash = lab.land()["S"]
    assert squash in job.error and "61" in job.error
    assert lab.land()["post_merge_ci"]["status"] == "observing"
    assert lab.hook_calls() == [] and len(lab.forge()["merge_calls"]) == 1
    lab.edit(ci=[ci([run_row(), push_run()])])
    lab.resume()
    lab.finish()
    assert len(lab.forge()["merge_calls"]) == 1 and len(lab.hook_calls()) == 1


def test_a_record_read_that_outlasts_the_grace_sleeps_no_negative_length(monkeypatch):
    clock = [100.0]
    transaction = object.__new__(job_land.Transaction)
    transaction.state = {
        "S": "a" * 40,
        "install": {"status": "succeeded"},
        "post_merge_ci": {
            "status": "observing",
            "sha": "a" * 40,
            "bots": [],
            "started_at": 100.0,
            "deadline": 200.0,
            "entry": 0,
        },
    }
    reads, sleeps, saved = [], [], []

    def current():
        # The entry read comes first; the wait's own read outlasts the grace.
        if reads:
            clock[0] += 30.0
        reads.append(clock[0])
        return SimpleNamespace(events=())

    transaction.current = current
    transaction.save = lambda **changes: saved.append(changes)
    transaction.repo = SimpleNamespace()
    transaction.api = SimpleNamespace(
        inspect_merged_ci=lambda *args, **kwargs: SimpleNamespace(state="pending", evidence=())
    )
    monkeypatch.setattr(job_land.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(job_land.time, "time", lambda: clock[0])
    monkeypatch.setattr(job_land.time, "sleep", lambda seconds: sleeps.append(seconds))

    transaction.post_merge_ci()

    # A negative length raised ValueError, which run_land reports as land_interrupted.
    assert all(seconds >= 0 for seconds in sleeps)
    assert saved[0] == {}
    assert saved[-1]["post_merge_ci"]["status"] == "none"


# --- L9: install -----------------------------------------------------------------------------


def test_failed_install_keeps_the_squash_and_never_replays_without_a_resume(make):
    lab = make(hook_modes=("fail", "ok"))
    lab.accept()
    lab.park("land_install_failed")
    squash = git(lab.bare, "rev-parse", "main")
    assert lab.land()["S"] == squash and lab.land()["install"]["status"] == "failed"
    for _ in range(2):
        lab.scan_once()
    assert len(lab.hook_calls()) == 1 and lab.cards() == []
    lab.resume()
    lab.finish()
    assert len(lab.hook_calls()) == 2 and len(lab.cards()) == 1
    assert lab.writes() == ["pr create", "pr merge"]


def test_an_interrupted_install_is_unknown_and_each_retry_needs_its_own_resume(make):
    lab = make(hook_modes=("fail", "crash", "ok"))
    lab.accept()
    lab.park("land_install_failed")
    lab.resume("first")
    lab.park("land_install_failed")
    assert lab.land()["install"]["status"] == "unknown" and len(lab.hook_calls()) == 2
    for _ in range(2):
        lab.scan_once()
    assert len(lab.hook_calls()) == 2 and lab.cards() == []
    lab.resume("second")
    lab.finish()
    assert len(lab.hook_calls()) == 3 and len(lab.cards()) == 1
    assert lab.writes() == ["pr create", "pr merge"]


def test_a_crash_during_the_first_install_is_unknown_not_replayed(make):
    lab = make(hook_modes=("crash", "ok"))
    lab.accept()
    lab.park("land_install_failed")
    assert lab.land()["install"]["status"] == "unknown" and len(lab.hook_calls()) == 1
    lab.scan_once()
    assert len(lab.hook_calls()) == 1 and lab.cards() == []


@pytest.mark.parametrize("change", ["other", "disabled"])
def test_a_changed_hook_never_runs_and_resume_does_not_adopt_it(make, change):
    lab = make(hook_modes=("fail", "ok"))
    lab.accept()
    lab.park("land_install_failed")
    other = lab.hook_dir / "other.py"
    other.write_text("import sys; open(sys.argv[0] + '.ran', 'a').write('x')\n", encoding="utf-8")
    replacement = [sys.executable, str(other), "{sha}"] if change == "other" else None
    lab.configure(install_command=replacement)
    lab.resume()
    lab.park("land_hook_changed")
    assert len(lab.hook_calls()) == 1 and not Path(f"{other}.ran").exists()
    lab.configure()
    lab.resume()
    lab.finish()
    assert len(lab.hook_calls()) == 2 and lab.writes() == ["pr create", "pr merge"]


# --- delivery --------------------------------------------------------------------------------


def test_delivery_failure_after_install_does_not_land_or_install_again(make):
    lab = make(sender_modes=("nonjson_failure", "success"))
    lab.accept()
    lab.park("delivery_unknown")
    for _ in range(3):
        lab.scan_once()
    assert lab.writes() == ["pr create", "pr merge"] and len(lab.hook_calls()) == 1
    lab.resume()
    job = lab.finish()
    assert lab.writes() == ["pr create", "pr merge"] and len(lab.hook_calls()) == 1
    assert job.land_state["install"]["status"] == "succeeded"


def test_evidence_changed_after_the_merge_parks_with_the_squash_and_never_requeues(make):
    lab = make(hook_modes=("mutate",))
    lab.accept()
    (lab.hook_dir / "mutate.txt").write_text(
        str(lab.folder() / "pr" / "pr" / "body.md"), encoding="utf-8"
    )
    job = lab.park("land_review_stale")
    squash = git(lab.bare, "rev-parse", "main")
    assert job.land_state["S"] == squash and lab.cards() == []
    lab.resume()
    assert lab.park("land_review_stale").land_state["S"] == squash
    assert lab.writes() == ["pr create", "pr merge"] and len(lab.hook_calls()) == 1


# --- stale attempts, cancellation, serialization ---------------------------------------------


def test_a_stale_land_attempt_changes_nothing(make):
    lab = make()
    lab.accept()
    lab.put("land")
    assert run_job(lab.jobs, lab.config, lab.job.id, lab.attempt - 1) == 2
    assert lab.forge_calls() == [] and lab.hook_calls() == []
    assert dict(lab.get().land_state) == {}


def test_cancel_stops_the_land_step_without_merging(make):
    lab = make(window=120)
    lab.accept()
    lab.edit(ci=PENDING)
    lab.scan_once()
    wait_for(lambda: lab.forge().get("pulls"))
    assert cli_main(["--root", str(lab.root), "cancel", lab.job.id, "--reason", "owner"]) == 0
    lab.service.wait(60)
    assert lab.get().stage == "cancelled" and lab.writes() == ["pr create"]
    assert lab.hook_calls() == []


def test_worktree_alias_of_one_repository_lands_one_job_at_a_time(make):
    first = make()
    first.accept()
    second = make(share=first, receipt="k2", alias=True)
    second.accept({"k1.txt": "second\n"})
    first.scan_once()
    assert len(first.service.started) == 1
    first.service.wait()
    for _ in range(6):
        first.scan_once()
        first.service.wait()
    jobs = first.jobs.load()
    assert sorted(job.stage for job in jobs.values()) == ["done", "user_wait"]
    assert {job.wait_reason for job in jobs.values()} <= {"", "land_base_moved"}
    assert first.writes() == ["pr create", "pr merge"]


def test_an_orphan_of_a_finished_install_keeps_other_roots_out_of_the_repository(make, tmp_path):
    first = make(hook_modes=("orphan",))
    first.accept()
    second = make(share=first, receipt="k2", alias=True, where=tmp_path / "two")
    second.accept({"k1.txt": "second\n"})
    first.finish()
    assert (first.hook_dir / "orphan.pid").exists()
    for _ in range(3):
        second.scan_once()
        second.service.wait()
    assert second.get().stage in {"land", "queued", "user_wait"}
    assert first.writes() == ["pr create", "pr merge"] and "H" not in second.land()
    os.kill(int((first.hook_dir / "orphan.pid").read_text(encoding="utf-8")), signal.SIGKILL)
    time.sleep(0.5)
    # The busy lock queued the job with a retry delay; the orphan is gone, so retry now.
    second.jobs.save(replace(second.get(), retry_not_before=0.0), time.time())
    second.park("land_base_moved")
    assert first.writes() == ["pr create", "pr merge"]


# --- predecessors ----------------------------------------------------------------------------


def test_successor_starts_from_the_landed_squash_after_the_branch_is_cleaned(make):
    first = make()
    first.accept()
    first.finish()
    squash = first.land()["S"]
    first.scan_once()
    branch = first.get().branch
    assert git(first.repo, "branch", "--list", branch) == ""
    second = make(
        share=first, receipt="k2", base="@k1", predecessors=["k1"], public_base="origin/main"
    )
    second.accept()
    assert second.get().base == squash
    second.finish()
    assert second.land()["B"] == squash and second.land()["pr"]["number"] == 18
    assert first.writes().count("pr merge") == 2


# --- guards against changes while an external observation is in flight -----------------------


def test_install_reloads_host_config_instead_of_using_the_runner_startup_copy(make):
    lab = make()
    startup = load_job_config(lab.root)
    command = list(startup.install_command)
    frozen = {
        "status": "not_started",
        "command": command,
        "command_hash": job_land.digest(command),
    }
    job = lab.put("land", land_state={"S": "a" * 40, "install": frozen})
    ctx = Ctx(lab.jobs, startup, job, lab.folder(), lab.tree)
    transaction = job_land.Transaction(ctx, -1)
    transaction.repo = job_land.forge.Repository(
        "forge.invalid", "sample", "project", "main", True, False
    )
    # Model a host edit during CI: the runner's startup config still contains the old hook.
    lab.configure(install_command=None)

    with pytest.raises(job_land.LandStop) as stopped:
        transaction.install()

    assert stopped.value.reason == "land_hook_changed"
    assert lab.hook_calls() == []
    assert lab.land()["install"]["status"] == "not_started"


@pytest.mark.parametrize("selection", ["selected", "missing", "empty", "legacy", "migrated"])
def test_repository_hook_freezes_and_installs_only_the_selected_entry(make, monkeypatch, selection):
    lab = make()
    key = "forge.invalid/Sample/Project"
    hooks = {key: lab.install_argv} if selection == "selected" else {}
    if selection == "missing":
        hooks = {"forge.invalid/other/project": lab.install_argv}
    if selection not in {"legacy", "migrated"}:
        lab.configure(install_commands=hooks)
    lab.accept()
    job = lab.put("land")
    startup = load_job_config(lab.root)
    ctx = Ctx(lab.jobs, startup, job, lab.folder(), lab.tree)
    repo = job_land.forge.Repository("forge.invalid", "Sample", "Project", "main", True, False)
    with (lab.repo / ".git" / "HEAD").open() as lock:
        transaction = job_land.Transaction(ctx, lock.fileno())
        monkeypatch.setattr(transaction.api, "inspect_repository", lambda: repo)
        transaction.initialize()
        enabled = selection in {"selected", "legacy", "migrated"}
        frozen = transaction.state["install"]
        assert frozen["status"] == ("not_started" if enabled else "disabled")
        assert frozen["command"] == (lab.install_argv if enabled else None)
        if selection == "migrated":
            hooks = {key: lab.install_argv}
        if selection != "legacy":
            # An unrelated repository edit cannot invalidate this transaction.
            lab.configure(install_commands={**hooks, "forge.invalid/other/repo": ["x", "{sha}"]})
        transaction.save(S="a" * 40)
        transaction.install()
    assert lab.land()["install"]["status"] == ("succeeded" if enabled else "disabled")
    assert [call["argv"] for call in lab.hook_calls()] == (
        [["install", "a" * 40, str(lab.repo)]] if enabled else []
    )


@pytest.mark.parametrize("replacement", ["changed", "removed", "added"])
def test_selected_repository_hook_change_stops_before_install(make, monkeypatch, replacement):
    lab = make()
    key = "forge.invalid/sample/project"
    hooks = {} if replacement == "added" else {key: lab.install_argv}
    lab.configure(install_commands=hooks)
    lab.accept()
    job = lab.put("land")
    ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
    repo = job_land.forge.Repository("forge.invalid", "sample", "project", "main", True, False)
    with (lab.repo / ".git" / "HEAD").open() as lock:
        transaction = job_land.Transaction(ctx, lock.fileno())
        monkeypatch.setattr(transaction.api, "inspect_repository", lambda: repo)
        transaction.initialize()
        updated = {} if replacement == "removed" else {key: ["replacement", "{sha}"]}
        lab.configure(install_commands=updated)
        transaction.save(S="a" * 40)
        with pytest.raises(job_land.LandStop) as stopped:
            transaction.install()
    assert stopped.value.reason == "land_hook_changed"
    assert lab.hook_calls() == []


@pytest.mark.parametrize(
    "source",
    [
        "https://github.com/sample/project/archive/main.zip?pin={sha}",
        "https://github.com/sample/project/archive/main.tar.gz#{sha}",
        "https://github.com/sample/project/archive/main/{sha}.zip",
        "https://github.com/sample/project/archive/{sha}.zip?download=1",
    ],
)
def test_archive_source_must_pin_the_revision_path_not_incidental_url_text(source):
    repo = SimpleNamespace(host="github.com", owner="sample", name="project")
    valid = "https://github.com/sample/project/archive/{sha}.zip"
    assert job_land.install_argv(("installer", valid), "a" * 40, "/target", repo) == [
        "installer",
        f"https://github.com/sample/project/archive/{'a' * 40}.zip",
    ]
    with pytest.raises(job_land.LandStop) as stopped:
        job_land.install_argv(("installer", source), "a" * 40, "/target", repo)
    assert stopped.value.reason == "land_hook_changed"


def test_stale_acceptance_before_push_clears_the_prepared_transaction_with_the_requeue(make):
    lab = make()
    lab.accept()
    old = {"phase": "head", "R": "a" * 40, "T": "b" * 40, "H": "c" * 40}
    job = lab.put("land", land_state=old)
    ctx = Ctx(lab.jobs, lab.config, job, lab.folder(), lab.tree)
    transaction = job_land.Transaction(ctx, -1)
    lab.write_text("body.md", "changed before the push\n")

    with pytest.raises(job_land.FreshnessRequeued):
        transaction.freshness()

    current = lab.get()
    assert current.stage == "check"
    assert dict(current.land_state) == {}
    assert current.recoveries == job.recoveries + 1
    cleaned_forge(lab)


@pytest.mark.parametrize("observed", ["success", "failed"])
def test_ci_query_finishing_after_deadline_cannot_accept_green_or_spend_a_rerun(
    monkeypatch, observed
):
    clock = [105.0]
    transaction = object.__new__(job_land.Transaction)
    transaction.state = {"ci_started_at": 100.0, "ci_deadline": 110.0}
    transaction.current = lambda: SimpleNamespace(events=())
    saved = []
    reruns = []
    transaction.save = lambda **changes: saved.append(changes)
    transaction.rerun = lambda evidence: reruns.append(evidence)

    def observation():
        clock[0] = 111.0
        return SimpleNamespace(state=observed, evidence=()), (), False

    transaction.observe_ci = observation
    monkeypatch.setattr(job_land.time, "time", lambda: clock[0])

    with pytest.raises(job_land.LandStop) as stopped:
        transaction.ci()

    assert stopped.value.reason == "land_ci_failed"
    assert saved == [] and reruns == []
    assert transaction.state["ci_deadline"] == 110.0


@pytest.mark.parametrize("multiple", [False, True])
def test_foreign_push_urls_stop_before_any_remote_write(make, tmp_path, multiple):
    lab = make()
    lab.accept()
    foreign = tmp_path / "foreign.git"
    subprocess.run([os.environ["REAL_GIT"], "init", "--bare", str(foreign)], check=True)
    if multiple:
        git(lab.repo, "config", "--add", "remote.origin.pushurl", ORIGIN)
    git(lab.repo, "config", "--add", "remote.origin.pushurl", str(foreign))
    lab.park("land_head_changed")
    cleaned_forge(lab)
    assert git(foreign, "for-each-ref", "--format=%(refname)") == ""
    assert lab.hook_calls() == []


def test_main_fetch_ignores_restricted_remote_tracking_mapping(make):
    lab = make(window=30)
    lab.accept()
    base = lab.get().base
    git(
        lab.repo,
        "config",
        "--replace-all",
        "remote.origin.fetch",
        "+refs/heads/other:refs/remotes/origin/other",
    )
    moved = lab.advance_remote()
    assert git(lab.repo, "rev-parse", "origin/main") == base
    lab.finish()
    state = lab.land()
    assert state["M"] == moved and len(state["base_updates"]) == 1
    assert git(lab.bare, "rev-parse", f"{state['S']}^") == moved
    assert state["tree_verified"] is True
    assert len(lab.hook_calls()) == 1 and len(lab.cards()) == 1


def test_saved_pr_merged_during_ci_resumes_verification_without_remerge(make):
    lab = make(warp=True)
    lab.accept()
    lab.edit(ci=PENDING)
    lab.park("land_ci_failed")
    state = lab.land()
    assert "merge_intent" not in state and state["pr"]["number"] == 17
    merged = git(
        lab.bare,
        "commit-tree",
        state["T"],
        "-p",
        state["M"],
        "-m",
        "feat(x): add (#17)\n\nWhy it is needed.",
    )
    git(lab.bare, "update-ref", "refs/heads/main", merged, state["M"])
    pulls = lab.forge()["pulls"]
    pulls["17"].update(state="closed", merged=True, merge_sha=merged)
    lab.edit(pulls=pulls, ci=GREEN)
    lab.resume()
    lab.finish()
    assert lab.land()["S"] == merged and lab.land()["tree_verified"]
    assert lab.writes() == ["pr create"]
    assert len(lab.hook_calls()) == 1 and len(lab.cards()) == 1


def test_resolved_push_alias_is_not_rewritten_a_second_time(make, tmp_path):
    lab = make()
    lab.accept()
    foreign = tmp_path / "foreign.git"
    subprocess.run([os.environ["REAL_GIT"], "init", "--bare", str(foreign)], check=True)
    git(lab.repo, "config", "remote.origin.pushurl", "review-publish:sample/project.git")
    git(lab.repo, "config", "url.ssh://git@github.com/.insteadOf", "review-publish:")
    git(lab.repo, "config", f"url.{foreign}.insteadOf", "ssh://git@github.com/sample/project.git")
    resolved = git(lab.repo, "remote", "get-url", "--push", "origin")
    assert resolved == "ssh://git@github.com/sample/project.git"
    assert git(lab.repo, "ls-remote", "--get-url", resolved) == str(foreign)
    lab.finish()
    assert lab.remote_land_branch() == lab.land()["H"]
    assert git(foreign, "for-each-ref", "--format=%(refname)") == ""
    assert len(lab.hook_calls()) == 1 and len(lab.cards()) == 1


def test_missing_pr_reconciliation_rechecks_a_moved_base_before_one_create(make):
    lab = make(window=30)
    lab.accept()
    lab.edit(create_refused=1)
    lab.park("land_interrupted")
    assert len(lab.forge()["created"]) == 1 and not lab.forge()["pulls"]
    main = lab.advance_remote()
    lab.resume()
    lab.finish()
    state = lab.land()
    assert state["M"] == main and len(state["base_updates"]) == 1
    assert state["pr"]["number"] == 17
    assert len(lab.forge()["created"]) == 2 and list(lab.forge()["pulls"]) == ["17"]
    assert lab.writes() == ["pr create", "pr create", "pr merge"]
    assert len(lab.hook_calls()) == 1


def _accepted_stack(make):
    first = make()
    first.accept()
    second = make(share=first, receipt="k2", base="@k1", public_base="@k1")
    second.accept()
    assert second.get().base == first.get().reviews[-1]["fingerprint"]
    cleaned_forge(second)
    return first, second


def _land_direct(lab, expected=0):
    lab.config = load_job_config(lab.root)
    assert lab.run("land") == expected
    return lab.get()


def _move_main(lab, name="external.txt", text="external\n"):
    git(lab.repo, "fetch", "origin")
    git(lab.repo, "reset", "--hard", "origin/main")
    (lab.repo / name).write_text(text, encoding="utf-8")
    git(lab.repo, "add", name)
    git(lab.repo, "commit", "-m", "fix(x): change main\n\n- Keep independent work")
    git(lab.repo, "push", "origin", "main")
    return git(lab.repo, "rev-parse", "HEAD")


def test_stacked_tree_preserved_publishes_only_after_parent_lands(make):
    first, second = _accepted_stack(make)
    tree = git(second.tree, "rev-parse", "HEAD^{tree}")
    # Model the predecessor's live land service without starting another land process.
    first.jobs.save(
        replace(first.get(), unit="prior", ended_at=0, last_progress_at=time.time()), time.time()
    )
    service = SimpleNamespace(
        status=lambda unit: "active" if unit == "prior" else "inactive",
        stop=lambda unit: False,
    )
    scan_jobs(second.jobs, load_job_config(second.root), now=time.time(), service=service)
    assert second.get().unit == ""
    assert second.get().wait_reason == f"predecessor:{first.job.id}"
    cleaned_forge(second)
    assert _land_direct(first).stage == "deliver_pending"
    squash = first.land()["S"]
    assert _land_direct(second).stage == "deliver_pending"
    state = second.land()
    assert git(second.bare, "rev-parse", f"{state['H']}^") == squash
    assert git(second.bare, "rev-parse", f"{state['H']}^{{tree}}") == tree
    assert state["T"] == tree and state["pr"]["number"] == 18
    assert second.writes() == ["pr create", "pr merge"] * 2


def test_stacked_replay_rechecks_only_child_diff_on_moved_main(make):
    first, second = _accepted_stack(make)
    second.configure(land_base_update=False)
    _land_direct(first)
    main = _move_main(first)
    before = second.writes()
    old = second.get()
    job = _land_direct(second)
    assert job.stage == job.resume_stage == "check"
    assert job.base == job.public_text[0]["base"] == main
    assert job.reviews_used == job.recoveries == job.review_inflight == 0
    assert job.review_cycle_start == len(old.reviews)
    assert not job.land_state and second.writes() == before
    assert git(second.tree, "rev-parse", "HEAD^") == main
    assert (second.tree / "external.txt").read_text() == "external\n"
    assert (second.tree / "k1.txt").read_text() == "one\n"
    assert (second.tree / "k2.txt").read_text() == "one\n"
    assert git(second.tree, "diff", "--name-only", main, "HEAD") == "k2.txt"
    replay = next(e for e in job.events if e.get("type") == "land_replay")
    assert git(second.tree, "rev-parse", "HEAD") == replay["commit"]
    assert second.run("check") == 0
    second.scenario([{"reply": f"{CODE_PASS}\nNo findings."}])
    assert second.run("review") == 0
    _land_direct(second)
    assert second.get().stage == "deliver_pending"
    assert second.land()["M"] == main and second.land()["R"] == replay["commit"]
    assert second.writes() == ["pr create", "pr merge"] * 2


def test_stacked_replay_conflict_keeps_workspace_and_publication_untouched(make):
    first, second = _accepted_stack(make)
    second.configure(land_base_update=False)
    _land_direct(first)
    _move_main(first, "k2.txt", "different\n")
    head = git(second.tree, "rev-parse", "HEAD")
    before = second.writes()
    job = _land_direct(second, expected=1)
    assert (job.stage, job.wait_reason) == ("user_wait", "land_replay_conflict")
    assert git(second.tree, "rev-parse", "HEAD") == head
    assert "replay" not in job.land_state and "H" not in job.land_state
    assert job.base == second.get().reviews[-1]["texts"]["pr"]["base"]
    assert second.writes() == before


@pytest.mark.parametrize("when", ["before:reset", "after:reset"])
def test_stacked_replay_restart_reuses_saved_commit(make, when):
    first, second = _accepted_stack(make)
    second.configure(land_base_update=False)
    _land_direct(first)
    main = _move_main(first)
    second.trap(when)
    second.scan_once()
    second.service.wait()
    intent = second.land()["replay"]
    assert second.get().stage == "land"
    assert git(second.tree, "rev-parse", "HEAD") == (
        intent["from"] if when == "before:reset" else intent["commit"]
    )
    job = second.drive(lambda j: j.stage == "check", rounds=1)
    assert job.base == main and not job.land_state
    assert git(second.tree, "rev-parse", "HEAD") == intent["commit"]
    events = [e for e in job.events if e.get("type") == "land_replay"]
    assert len(events) == 1 and events[0]["commit"] == intent["commit"]
    assert second.writes() == ["pr create", "pr merge"]


@pytest.mark.parametrize("owner_input", [False, True])
def test_stacked_replay_restart_budget_requires_a_new_owner_entry(make, owner_input):
    first, second = _accepted_stack(make)
    second.configure(land_base_update=False)
    _land_direct(first)
    _move_main(first)
    job = second.get()
    events = (*job.events, *({"type": "land_replay", "entry": 0} for _ in range(2)))
    if owner_input:
        events = (*events, {"type": "resume"})
    second.jobs.save(replace(job, events=events), time.time())
    job = _land_direct(second, expected=0 if owner_input else 1)
    assert job.stage == ("check" if owner_input else "user_wait")
    if not owner_input:
        assert job.wait_reason == "land_base_moved"
    assert second.writes() == ["pr create", "pr merge"]


@pytest.mark.parametrize("tree_changed", [False, True])
def test_stacked_predecessor_fixed_uses_final_tree_at_landing(make, tree_changed):
    first, second = _accepted_stack(make)
    if tree_changed:
        (first.tree / "k1.txt").write_text("revised\n", encoding="utf-8")
        git(first.tree, "add", "k1.txt")
        git(first.tree, "commit", "-m", "fix(x): revise\n\n- Preserve corrected input")
    else:
        git(first.tree, "commit", "--allow-empty", "-m", "fix(x): explain\n\n- Explain input")
    assert first.run("check") == 0
    first.scenario([{"reply": f"{CODE_PASS}\nNo findings."}])
    assert first.run("review") == 0
    _land_direct(first)
    reviews = len(second.get().reviews)
    job = _land_direct(second)
    state = second.land()
    assert job.stage == "deliver_pending" and len(job.reviews) == reviews
    assert state["M"] == first.land()["S"]
    assert (second.tree / "k1.txt").read_text() == "one\n"
    assert (second.tree / "k2.txt").read_text() == "one\n"
    if tree_changed:
        assert len(state["base_updates"]) == 1
        assert git(second.bare, "show", f"{state['T']}:k1.txt").strip() == "revised"
    else:
        assert "base_updates" not in state


# --- optional review-bot gate ----------------------------------------------------------------


APP = "review-bot-example"


def bot_thread(n=1, severity="P2", **changes):
    return {
        "id": f"thread-{n}",
        "root_id": n,
        "url": f"https://forge.invalid/review/{n}",
        "path": "example.py",
        "line": n,
        "author_type": "Bot",
        "author": APP,
        "body": f"{severity}: Problem {n}",
        "resolved": False,
        "outdated": False,
        **changes,
    }


@contextmanager
def bot_lab(make, monkeypatch, *, exhausted=True):
    monkeypatch.setattr(sys.modules[__name__], "ORIGIN", "https://forge.invalid/sample/project.git")
    monkeypatch.setattr(
        sys.modules[__name__], "FAKE_GH", FAKE_GH.replace("github.com", "forge.invalid")
    )
    lab = make(window=60, install=None)
    lab.configure(review_bots={"forge.invalid/sample/project": [APP]})
    lab.accept()
    job = lab.put("land")
    lab.jobs.save(replace(job, reviews_used=job.max_reviews if exhausted else 1), time.time())
    job = lab.get()
    ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
    with (lab.repo / ".git" / "HEAD").open() as lock:
        tx = job_land.Transaction(ctx, lock.fileno())
        tx.api.authenticated_hosts = ("forge.invalid",)
        tx.api.inspect_bot_runs = lambda *args: {
            APP: [{"status": "completed", "conclusion": "success"}]
        }
        tx.api.review_threads = lambda *args: []
        yield lab, tx


@pytest.mark.parametrize("exhausted", [False, True])
@pytest.mark.parametrize("severity", ["P0", "P1", "P2", "P3"])
def test_bot_priority_routes_without_spending_review_budget(make, monkeypatch, exhausted, severity):
    with bot_lab(make, monkeypatch, exhausted=exhausted) as (lab, tx):
        tx.api.review_threads = lambda *args: [bot_thread(severity=severity)]
        if not exhausted or severity in {"P0", "P1"}:
            with pytest.raises(job_land.BotParked):
                tx.run()
            job = lab.get()
            assert (job.stage, job.wait_reason, job.resume_stage) == (
                ("user_wait", "review_exhausted", "fix") if exhausted else ("fix", "", "fix")
            )
            assert lab.writes() == ["pr create"]
        else:
            tx.run()
            assert lab.get().stage == "deliver_pending"
            assert lab.land()["bot"]["followup"]["findings"] == ["r2.F1"]
        assert lab.get().reviews_used == (lab.get().max_reviews if exhausted else 1)


def test_exhausted_low_observation_survives_restart_merge_and_one_delivery(
    make, monkeypatch, capsys
):
    from taskwatch import brief, job_delivery

    with bot_lab(make, monkeypatch) as (lab, tx):
        tx.api.review_threads = lambda *args: [bot_thread(n) for n in range(1, 17)]
        tx.run()
        job = lab.get()
        assert job.stage == "deliver_pending" and job.land_state["tree_verified"]
        assert job_delivery.acceptance_current(lab.jobs, tx.ctx.config, job)
        assert job_delivery.accepted_review(job)["verdict"] == "PASS"
        assert len(job.land_state["bot"]["followup"]["findings"]) == 16
        assert lab.reviewed_text()["body.md"].startswith("body\n")
        # A fresh runner instance selects the same PASS after merge, not the last FAIL.
        ctx = Ctx(lab.jobs, tx.ctx.config, lab.put("land"), lab.folder(), lab.tree)
        restarted = job_land.Transaction(ctx, tx.lock_fd)
        restarted.api.authenticated_hosts = ("forge.invalid",)
        restarted.run()
        full = "\n".join(brief.compose(lab.jobs, tx.ctx.config, lab.get()))
        for n in range(1, 17):
            assert f"https://forge.invalid/review/{n}" in full
        capsys.readouterr()
        assert cli_main(["--root", str(lab.root), "brief", job.id]) == 0
        rendered = capsys.readouterr().out
        for n in range(1, 17):
            assert f"https://forge.invalid/review/{n}" in rendered
        done = lab.finish()
        assert done.stage == "done" and len(lab.cards()) == 1
        assert f"bot-followup:{job.id}" in lab.cards()[0]["text"]
        assert lab.writes() == ["pr create", "pr merge"]


def test_mixed_exhaustion_retains_one_group_and_resolved_high_still_blocks(make, monkeypatch):
    with bot_lab(make, monkeypatch) as (lab, tx):
        visible = [bot_thread(1, "P1"), *[bot_thread(n) for n in range(2, 18)]]
        tx.api.review_threads = lambda *args: visible
        with pytest.raises(job_land.BotParked):
            tx.run()
        original = lab.land()["bot"]["followup"]
        assert len(original["findings"]) == 16
        assert len(lab.get().reviews) == 2
        lab.resume()
        # U1 exhausted resume normally goes to fix; explicitly exercise a land restart.
        job = lab.put("land")
        tx.ctx = Ctx(lab.jobs, tx.ctx.config, job, lab.folder(), lab.tree)
        visible[0]["resolved"] = True
        with pytest.raises(job_land.BotParked):
            tx.bot_findings()
        assert lab.land()["bot"]["followup"] == original
        assert len(lab.get().reviews) == 2
        assert lab.writes() == ["pr create"]


def test_late_finding_and_priority_promotion_replace_refs_without_duplicate_records(
    make, monkeypatch
):
    with bot_lab(make, monkeypatch) as (lab, tx):
        tx.initialize()
        tx.save(H="a" * 40, pr={"number": 17, "url": "https://forge.invalid/pr/17"})
        visible = [bot_thread()]
        tx.api.review_threads = lambda *args: visible
        tx.bot_findings()
        tx.bot_findings()
        assert len(lab.get().reviews) == 2
        visible.append(bot_thread(2))
        tx.bot_findings()
        assert lab.land()["bot"]["followup"]["findings"] == ["r2.F1", "r3.F1"]
        visible[0]["body"] = "P1: Promoted"
        with pytest.raises(job_land.BotParked):
            tx.bot_findings()
        assert lab.land()["bot"]["followup"]["findings"] == ["r3.F1"]
        assert lab.land()["bot"]["threads"]["thread-1"]["severity"] == "P1"


@pytest.mark.parametrize("damage", ["missing_review", "missing_thread"])
def test_missing_followup_evidence_prevents_landing(make, monkeypatch, damage):
    with bot_lab(make, monkeypatch) as (lab, tx):
        tx.initialize()
        tx.save(H="a" * 40, pr={"number": 17})
        tx.api.review_threads = lambda *args: [bot_thread()]
        tx.bot_findings()
        bot = tx.state["bot"]
        if damage == "missing_thread":
            tx.save(bot={**bot, "threads": {}})
        else:
            job = lab.get()
            lab.jobs.save(replace(job, reviews=job.reviews[:1]), time.time())
        with pytest.raises(job_land.LandStop, match="evidence is missing"):
            tx.bot_findings()
        assert "pr merge" not in lab.writes()


def test_untracked_resolved_humans_and_lookalikes_are_not_findings(make, monkeypatch):
    with bot_lab(make, monkeypatch) as (lab, tx):
        tx.api.review_threads = lambda *args: [
            bot_thread(1, "P1", resolved=True),
            bot_thread(2, "P1", author_type="User"),
            bot_thread(3, "P1", author=APP + "-lookalike"),
        ]
        tx.run()
        assert lab.get().stage == "deliver_pending"
        assert len(lab.get().reviews) == 1


@pytest.mark.parametrize("apps", [[APP], [APP, APP]])
@pytest.mark.parametrize("registration,completion", [(120, 120), (0, 580)])
def test_bot_window_waits_for_late_registration_and_completes_early(
    monkeypatch, registration, completion, apps
):
    clock = [0]
    tx = object.__new__(job_land.Transaction)
    tx.state = {
        "H": "a" * 40,
        "bot": {"apps": apps, "head": "a" * 40, "window_end": 600, "wait": 600, "outcome": {}},
    }
    tx.repo = None
    tx.review_bots = lambda: tuple(tx.state["bot"]["apps"])
    observed = []
    tx.save = lambda **changes: tx.state.update(changes)

    def wait(seconds):
        assert 0 < seconds <= 20
        clock[0] += seconds

    tx.wait = wait
    tx.bot_findings = lambda: observed.append(clock[0])
    tx.api = SimpleNamespace(
        inspect_bot_runs=lambda *args: {
            APP: (
                []
                if clock[0] < registration
                else [
                    {
                        "status": "completed" if clock[0] >= completion else "in_progress",
                        "conclusion": "success" if clock[0] >= completion else None,
                    }
                ]
            )
        }
    )
    monkeypatch.setattr(job_land.time, "time", lambda: clock[0])
    tx.bot()
    assert observed == [completion]
    assert tx.state["bot"]["outcome"] == {APP: "complete"}


@pytest.mark.parametrize("apps", [[APP], [APP, APP]])
@pytest.mark.parametrize(
    "signal,expected,elapsed",
    [
        ([], "fallback:absent", 600),
        ([{"status": "in_progress", "conclusion": None}], "fallback:timeout", 600),
        ([{"status": "completed", "conclusion": "failure"}], "fallback:not_success:failure", 0),
    ],
)
def test_bot_fallback_never_extends_deadline_or_skips_thread_gate(
    monkeypatch, signal, expected, elapsed, apps
):
    clock = [0]
    tx = object.__new__(job_land.Transaction)
    tx.repo = None
    tx.state = {
        "H": "a" * 40,
        "bot": {"apps": apps, "head": "a" * 40, "window_end": 600, "wait": 600, "outcome": {}},
    }
    tx.review_bots = lambda: tuple(tx.state["bot"]["apps"])
    tx.save = lambda **changes: tx.state.update(changes)

    def wait(seconds):
        assert 0 < seconds <= 20
        clock[0] += seconds

    tx.wait = wait
    tx.api = SimpleNamespace(inspect_bot_runs=lambda *args: {APP: signal})
    seen = []
    tx.bot_findings = lambda: seen.append(clock[0])
    monkeypatch.setattr(job_land.time, "time", lambda: clock[0])
    tx.bot()
    tx.bot()
    assert seen == [elapsed, elapsed]
    assert tx.state["bot"]["outcome"] == {APP: expected}
    assert tx.state["bot"]["window_end"] == 600


def test_an_app_added_after_green_starts_its_window(monkeypatch):
    clock = [0]
    tx = object.__new__(job_land.Transaction)
    tx.repo = None
    tx.state = {"H": "a" * 40, "bot": {"apps": [], "wait": 600, "outcome": {}}}
    tx.review_bots = lambda: (APP,)
    tx.save = lambda **changes: tx.state.update(changes)
    tx.wait = lambda seconds: pytest.fail("a completed first check needs no wait")
    tx.bot_findings = lambda: None
    tx.api = SimpleNamespace(
        inspect_bot_runs=lambda *args: {APP: [{"status": "completed", "conclusion": "success"}]}
    )
    monkeypatch.setattr(job_land.time, "time", lambda: clock[0])
    tx.bot()
    assert tx.state["bot"]["head"] == "a" * 40
    assert tx.state["bot"]["window_end"] == 600
    assert tx.state["bot"]["outcome"] == {APP: "complete"}


def test_a_selection_change_reuses_the_existing_bot_window(monkeypatch):
    clock = [100]
    tx = object.__new__(job_land.Transaction)
    tx.repo = None
    tx.state = {
        "H": "a" * 40,
        "bot": {"apps": [APP], "head": "a" * 40, "window_end": 600, "wait": 600, "outcome": {}},
    }
    tx.review_bots = lambda: (APP, "second-app")
    tx.save = lambda **changes: tx.state.update(changes)
    tx.wait = lambda seconds: pytest.fail("completed checks need no wait")
    tx.bot_findings = lambda: None
    tx.api = SimpleNamespace(
        inspect_bot_runs=lambda *args: {
            app: [{"status": "completed", "conclusion": "success"}] for app in args[2]
        }
    )
    monkeypatch.setattr(job_land.time, "time", lambda: clock[0])
    tx.bot()
    assert tx.state["bot"]["window_end"] == 600
    assert tx.state["bot"]["outcome"] == {APP: "complete", "second-app": "complete"}


def ci_row(name, *, kind="check", app_id=None, workflow=None, conclusion="success", check_id=1):
    return CIEvidence(
        kind,
        check_id,
        "a" * 40,
        name,
        workflow,
        "completed",
        conclusion,
        True,
        check_id,
        app_id,
    )


def green_tx():
    tx = object.__new__(job_land.Transaction)
    tx.state = {}
    tx.save = lambda **changes: tx.state.update(changes)
    return tx


def green_ci(*rows, head="a" * 40):
    run = ci_row("CI", kind="run", workflow=".github/workflows/ci.yml")
    return CI(head, (*rows, run))


def test_a_legacy_green_digest_is_recorded_in_the_outcome_shape():
    tx = object.__new__(job_land.Transaction)
    tx.state = {"ci_green": "a" * 64, "bot": {"apps": [APP], "threads": {}}}
    tx.save = lambda **changes: tx.state.update(changes)
    tx.migrate_green()
    assert tx.state["ci_green"] == {"digest": "a" * 64, "bots": [APP]}
    tx.green(green_ci(ci_row("build")), (APP,), "saved green CI identity changed")
    # The old digest covered ids and statuses, so it cannot prove a changed result.
    assert tx.state["ci_green"]["bots"] == [APP]
    assert tx.state["ci_green"]["outcome"]["head"] == "a" * 40


def test_a_re_report_or_a_new_successful_check_keeps_a_saved_green():
    tx = green_tx()
    tx.green(green_ci(ci_row("build", app_id=1)), (APP,), "saved green")
    later = green_ci(
        # The same check re-reported with a new id and attempt.
        ci_row("build", app_id=1, check_id=77),
        ci_row("lint", app_id=2),  # a check added after the first green
    )
    assert later.state == "success"
    tx.green(later, (APP,), "saved green CI identity changed")
    assert tx.state["ci_green"] == {
        "outcome": job_land.green_outcome(green_ci(ci_row("build", app_id=1))),
        "bots": [APP],
    }


def test_a_disappeared_check_or_a_new_head_stops_a_saved_green():
    tx = green_tx()
    tx.green(
        green_ci(ci_row("build"), ci_row("lint", app_id=2)),
        (APP,),
        "saved green CI identity changed",
    )
    with pytest.raises(job_land.LandStop) as stopped:
        tx.green(green_ci(ci_row("build")), (APP,), "saved green CI identity changed")
    assert stopped.value.reason == "land_ci_failed"
    with pytest.raises(job_land.LandStop) as stopped:
        tx.green(
            green_ci(ci_row("build"), ci_row("lint", app_id=2), head="b" * 40),
            (APP,),
            "saved green CI identity changed",
        )
    assert stopped.value.reason == "land_ci_failed"


def test_a_saved_green_from_another_selection_is_not_compared():
    tx = green_tx()
    tx.green(green_ci(ci_row("build")), (APP,), "saved green")
    changed = green_ci(ci_row("review", app_id=9))
    tx.green(changed, ("second-app",), "saved green CI identity changed")
    assert tx.state["ci_green"] == {
        "outcome": job_land.green_outcome(changed),
        "bots": ["second-app"],
    }


@pytest.mark.parametrize("late", [False, True])
def test_visible_high_blocks_even_on_fallback_or_final_reread(make, monkeypatch, late):
    with bot_lab(make, monkeypatch) as (lab, tx):
        calls = []

        def threads(*args):
            calls.append(1)
            return [bot_thread(severity="P1")] if not late or len(calls) > 1 else []

        tx.api.review_threads = threads
        tx.api.inspect_bot_runs = lambda *args: {
            APP: [{"status": "completed", "conclusion": "failure"}]
        }
        with pytest.raises(job_land.BotParked):
            tx.run()
        assert lab.writes() == ["pr create"]
        assert lab.land()["bot"]["outcome"][APP] == "fallback:not_success:failure"


@pytest.mark.parametrize(
    "change",
    [
        "code",
        "output",
        "text",
        "basis",
        "check",
        "log",
        "snapshot",
        "binding",
        "newer_fail",
    ],
)
def test_deferred_observation_preserves_every_acceptance_freshness_guard(make, monkeypatch, change):
    from taskwatch import job_delivery

    with bot_lab(make, monkeypatch) as (lab, tx):
        tx.api.review_threads = lambda *args: [bot_thread()]
        tx.run()
        job = lab.get()
        if change == "code":
            (lab.tree / "k1.txt").write_text("changed\n")
        elif change == "output":
            (lab.tree / "out.txt").write_text("changed\n")
        elif change == "text":
            lab.write_text("body.md", "changed\n")
        elif change == "basis":
            Path(job.intent).write_text("changed\n")
        elif change == "check":
            lab.jobs.save(
                replace(job, checks=(*job.checks[:-1], {**job.checks[-1], "ok": False})),
                time.time(),
            )
        elif change == "log":
            Path(job.checks[-1]["log"]).write_text("changed\n")
        elif change == "snapshot":
            snapshot = Path(job.reviews[0]["snapshot"]) / "pr" / "body.md"
            snapshot.chmod(0o600)
            snapshot.write_text("changed\n")
        elif change == "binding":
            lab.jobs.save(
                replace(
                    job,
                    reviews=(*job.reviews[:-1], {**job.reviews[-1], "accepted_review_seq": 999}),
                ),
                time.time(),
            )
        elif change == "newer_fail":
            lab.jobs.save(
                replace(
                    job,
                    reviews=(
                        *job.reviews,
                        {**job.reviews[0], "seq": 99, "round": 3, "ok": False, "verdict": "FAIL"},
                    ),
                ),
                time.time(),
            )
        job = lab.get()
        assert not job_delivery.acceptance_current(lab.jobs, tx.ctx.config, job)
        stopped = job_delivery.deliver_job(lab.jobs, tx.ctx.config, job, time.time())
        assert stopped.wait_reason == "land_review_stale" and lab.cards() == []


def test_bot_followup_save_failure_cannot_merge(make, monkeypatch):
    with bot_lab(make, monkeypatch) as (lab, tx):
        tx.api.review_threads = lambda *args: [bot_thread()]
        save = lab.jobs.save

        def fail_observation(job, now):
            if len(job.reviews) > 1:
                raise OSError("synthetic storage failure")
            save(job, now)

        monkeypatch.setattr(lab.jobs, "save", fail_observation)
        with pytest.raises(OSError, match="storage failure"):
            tx.run()
        assert lab.writes() == ["pr create"]
        assert len(lab.get().reviews) == 1


def test_existing_transaction_without_bot_state_keeps_legacy_behavior(make, monkeypatch):
    with bot_lab(make, monkeypatch) as (lab, tx):
        tx.initialize()
        tx.state.pop("bot")
        tx.save()
        tx.api.inspect_bot_runs = lambda *args: pytest.fail("legacy bot query")
        tx.api.review_threads = lambda *args: pytest.fail("legacy thread query")
        tx.run()
        assert "bot" not in lab.land() and lab.get().stage == "deliver_pending"


def test_bot_selection_follows_current_config_while_the_wait_stays_frozen(make, monkeypatch):
    with bot_lab(make, monkeypatch) as (lab, tx):
        tx.initialize()
        tx.base_guard()
        tx.head()
        tx.pull_request()
        tx.ci()
        frozen = tx.state["bot"]
        lab.configure(
            review_bots={"forge.invalid/sample/project": ["other-app"]}, review_bot_wait=42
        )
        ctx = Ctx(lab.jobs, load_job_config(lab.root), lab.get(), lab.folder(), lab.tree)
        restarted = job_land.Transaction(ctx, tx.lock_fd)
        restarted.api.authenticated_hosts = ("forge.invalid",)
        restarted.initialize()
        # Bot wait is independent of the earlier CI observation deadline.
        restarted.save(ci_deadline=time.time() - 1)
        restarted.ci()
        assert restarted.state["bot"]["apps"] == ["other-app"]
        assert restarted.state["bot"]["wait"] == frozen["wait"]
        assert restarted.state["ci_bots"] == ["other-app"]


def test_a_bot_selection_change_reaches_a_job_already_landing(make, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "ORIGIN", "https://forge.invalid/sample/project.git")
    monkeypatch.setattr(
        sys.modules[__name__], "FAKE_GH", FAKE_GH.replace("github.com", "forge.invalid")
    )
    lab = make(window=60, install=None)
    lab.accept()
    check = check_row(name="review", conclusion="action_required")
    check["app"] = {"id": 9, "slug": APP}
    lab.edit(ci=[ci([run_row()], checks=[check])])
    job = lab.put("land")
    ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
    with (lab.repo / ".git" / "HEAD").open() as lock:
        tx = job_land.Transaction(ctx, lock.fileno())
        tx.api.authenticated_hosts = ("forge.invalid",)
        tx.initialize()
        tx.base_guard()
        tx.head()
        tx.pull_request()
        assert tx.state["bot"]["apps"] == []
        # The unregistered review app fails the observation before the owner adds it.
        with pytest.raises(job_land.LandStop) as stopped:
            tx.ci()
        assert stopped.value.reason == "land_ci_failed"
        lab.configure(review_bots={"forge.invalid/sample/project": [APP]})
        tx.api.inspect_bot_runs = lambda *args: {
            APP: [{"status": "completed", "conclusion": "action_required"}]
        }
        tx.api.review_threads = lambda *args: []
        tx.ci()
        assert tx.state["ci_bots"] == [APP]
        assert tx.state["ci_green"]["bots"] == [APP]
        tx.bot()
        assert tx.state["bot"]["apps"] == [APP]
        assert tx.state["bot"]["outcome"] == {APP: "fallback:not_success:action_required"}


def test_a_bot_added_after_the_gate_is_observed_before_merge(make, monkeypatch):
    with bot_lab(make, monkeypatch) as (lab, tx):
        seen = []

        def current():
            value = () if len(seen) < 2 else (APP,)
            seen.append(value)
            return value

        tx.review_bots = current
        tx.run()
        assert seen == [(), (), (APP,), (APP,), (APP,)]
        assert lab.get().stage == "deliver_pending"
        assert lab.land()["bot"]["outcome"] == {APP: "complete"}
        assert lab.writes() == ["pr create", "pr merge"]


def test_main_moving_during_the_merge_gate_blocks_the_squash(make, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "ORIGIN", "https://forge.invalid/sample/project.git")
    monkeypatch.setattr(
        sys.modules[__name__], "FAKE_GH", FAKE_GH.replace("github.com", "forge.invalid")
    )
    lab = make(window=60, install=None)
    lab.configure(review_bot_wait=1)
    lab.accept()
    job = lab.put("land")
    ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
    with (lab.repo / ".git" / "HEAD").open() as lock:
        tx = job_land.Transaction(ctx, lock.fileno())
        tx.api.authenticated_hosts = ("forge.invalid",)
        seen, moved = [], []

        def current():
            value = () if len(seen) < 2 else (APP,)
            seen.append(value)
            return value

        def inspect(*args):
            if not moved:
                moved.append(1)
                # A path the accepted result changed, so the base update cannot apply.
                lab.advance_remote_file("out.txt", "main\n")
            return {APP: [{"status": "in_progress", "conclusion": None}]}

        tx.review_bots = current
        tx.api.inspect_bot_runs = inspect
        tx.api.review_threads = lambda *args: []
        with pytest.raises(job_land.LandStop) as stopped:
            tx.run()
        assert stopped.value.reason == "land_base_moved"
        assert lab.writes() == ["pr create"]


def test_resumed_budget_does_not_repark_retained_deferrals(make, monkeypatch):
    with bot_lab(make, monkeypatch) as (lab, tx):
        tx.api.review_threads = lambda *args: [bot_thread()]
        tx.run()
        assert lab.get().stage == "deliver_pending"
        # A resume resets the budget; the retained low finding stays deferred, not blocking.
        job = lab.put("land", reviews_used=0)
        tx.ctx = Ctx(lab.jobs, tx.ctx.config, job, lab.folder(), lab.tree)
        tx.state = job.land_state
        tx.bot_findings()
        assert lab.land()["bot"]["followup"]["findings"] == ["r2.F1"]
        assert lab.land()["bot"]["threads"]["thread-1"]["status"] == "deferred"
        assert len(lab.get().reviews) == 2


def test_manual_resolution_closes_a_low_thread_and_landing_continues(make, monkeypatch):
    with bot_lab(make, monkeypatch, exhausted=False) as (lab, tx):
        visible = [bot_thread()]
        tx.api.review_threads = lambda *args: visible
        with pytest.raises(job_land.BotParked):
            tx.run()
        assert lab.get().stage == "fix"
        visible[0]["resolved"] = True
        job = lab.put("land")
        tx.ctx = Ctx(lab.jobs, tx.ctx.config, job, lab.folder(), lab.tree)
        tx.state = job.land_state
        tx.bot_findings()
        threads = lab.land()["bot"]["threads"]
        assert threads["thread-1"]["status"] == "closed"
        assert threads["thread-1"]["resolved"] is True
        assert lab.land()["bot"]["followup"]["findings"] == []


def test_resolution_never_closes_a_high_finding_or_a_retained_deferral(make, monkeypatch):
    with bot_lab(make, monkeypatch) as (lab, tx):
        visible = [bot_thread(1, "P1"), bot_thread(2)]
        tx.api.review_threads = lambda *args: visible
        with pytest.raises(job_land.BotParked):
            tx.run()
        assert lab.land()["bot"]["followup"]["findings"] == ["r2.F2"]
        visible[0]["resolved"] = True
        visible[1]["resolved"] = True
        visible.append(bot_thread(3, "P3"))
        job = lab.put("land", reviews_used=0)
        tx.ctx = Ctx(lab.jobs, tx.ctx.config, job, lab.folder(), lab.tree)
        tx.state = job.land_state
        with pytest.raises(job_land.BotParked):
            tx.bot_findings()
        assert lab.land()["bot"]["threads"]["thread-3"]["status"] == "open"
        visible[2]["resolved"] = True
        job = lab.put("land", reviews_used=0)
        tx.ctx = Ctx(lab.jobs, tx.ctx.config, job, lab.folder(), lab.tree)
        tx.state = job.land_state
        with pytest.raises(job_land.BotParked):
            tx.bot_findings()
        threads = lab.land()["bot"]["threads"]
        assert threads["thread-1"]["status"] == "open"
        assert threads["thread-2"]["status"] == "deferred"
        assert threads["thread-3"]["status"] == "closed"
        assert lab.land()["bot"]["followup"]["findings"] == ["r2.F2"]


def restart_bot_tx(lab, tx):
    job = lab.put("land")
    newer = job_land.Transaction(
        Ctx(lab.jobs, tx.ctx.config, job, lab.folder(), lab.tree), tx.lock_fd
    )
    newer.api.authenticated_hosts = ("forge.invalid",)
    newer.api.inspect_bot_runs = tx.api.inspect_bot_runs
    newer.api.review_threads = tx.api.review_threads
    return newer


def accept_bot_fix(lab, *, status="fixed", reason="Not applicable", change_text=False):
    job = lab.get()
    refs = job.land_state["bot"]["round"]["findings"]
    if status == "fixed":
        (lab.tree / "k1.txt").write_text("corrected\n", encoding="utf-8")
        git(lab.tree, "add", "k1.txt")
        git(lab.tree, "commit", "-m", "fix(x): correct input\n\n- Preserve valid input")
        detail = {"commit": git(lab.tree, "rev-parse", "HEAD")}
    else:
        detail = {"reason": reason}
    (lab.folder() / "findings.json").write_text(
        json.dumps([{"id": ref, "status": status, **detail} for ref in refs]), encoding="utf-8"
    )
    if change_text:
        lab.write_text("title.txt", "fix(x): correct input\n")
        lab.write_text("body.md", "Corrected input.\n")
        lab.write_text("commit.txt", "- Keep invalid input from being accepted\n")
    assert lab.run("check") == 0
    assert lab.get().checks[-1]["problems"] == ()
    lab.scenario(
        [
            {
                "reply": CODE_PASS
                + "\n"
                + "\n".join(f"BOT_DISPOSITION {ref}: accepted" for ref in refs)
            }
        ]
    )
    assert lab.run("review") == 0
    assert lab.get().stage == "land", lab.get().error


@pytest.mark.parametrize("resolved", [False, True])
def test_bot_fixed_republishes_same_pr_and_delivers_once(make, monkeypatch, resolved):
    with bot_lab(make, monkeypatch, exhausted=False) as (lab, tx):
        visible = [bot_thread(severity="P1")]
        tx.api.review_threads = lambda *args: visible
        with pytest.raises(job_land.BotParked):
            tx.run()
        old = lab.land()["H"]
        lab.jobs.save(replace(lab.get(), max_reviews=lab.get().reviews_used + 1), time.time())
        accept_bot_fix(lab, change_text=True)
        visible[0]["resolved"] = resolved
        visible.append(bot_thread(2, "P2"))
        tx = restart_bot_tx(lab, tx)
        replies = []
        tx.api.find_review_reply = lambda *args: args[3] in replies
        tx.api.post_review_reply = lambda *args: replies.append(args[3])
        lab.edit(follow_branch=True)
        tx.run()
        state = lab.land()
        assert lab.get().stage == "deliver_pending"
        assert state["H"] != old
        assert git(lab.bare, "rev-parse", f"{state['H']}^") == old
        assert state["tree_verified"]
        assert git(lab.bare, "rev-parse", f"{state['S']}^{{tree}}") == state["T"]
        assert lab.forge()["pulls"]["17"]["title"] == "fix(x): correct input"
        assert len(replies) == (0 if resolved else 1)
        assert state["bot"]["threads"]["thread-1"]["status"] == "fixed"
        assert state["bot"]["followup"]["findings"] == ["r4.F1"]
        tx = restart_bot_tx(lab, tx)
        tx.run()
        assert len(replies) == (0 if resolved else 1)
        assert lab.finish().stage == "done"
        assert len(lab.cards()) == 1
        assert f"bot-followup:{lab.get().id}" in lab.cards()[0]["text"]


def test_bot_fix_after_a_base_update_republishes_the_merged_tree(make, monkeypatch):
    with bot_lab(make, monkeypatch, exhausted=False) as (lab, tx):
        visible = [bot_thread(severity="P1")]
        tx.api.review_threads = lambda *args: visible
        main = lab.advance_remote_file("external.txt")
        with pytest.raises(job_land.BotParked):
            tx.run()
        state = lab.land()
        assert state["M"] == main and len(state["base_updates"]) == 1
        old = state["H"]
        assert git(lab.bare, "show", f"{state['T']}:external.txt").strip() == "external"
        lab.jobs.save(replace(lab.get(), max_reviews=lab.get().reviews_used + 1), time.time())
        accept_bot_fix(lab, change_text=True)
        visible[0]["resolved"] = True
        tx = restart_bot_tx(lab, tx)
        replies = []
        tx.api.find_review_reply = lambda *args: args[3] in replies
        tx.api.post_review_reply = lambda *args: replies.append(args[3])
        lab.edit(follow_branch=True)
        tx.run()
        state = lab.land()
        assert lab.get().stage == "deliver_pending"
        assert git(lab.bare, "rev-list", "--parents", "-n", "1", state["H"]).split() == [
            state["H"],
            old,
        ]
        assert git(lab.bare, "show", f"{state['T']}:external.txt").strip() == "external"
        assert git(lab.bare, "show", f"{state['T']}:k1.txt").strip() == "corrected"
        assert state["tree_verified"] is True
        assert git(lab.bare, "rev-parse", f"{state['S']}^{{tree}}") == state["T"]
        assert replies == []


def test_a_fix_after_a_base_update_checks_a_commit_with_the_written_message(make, monkeypatch):
    with bot_lab(make, monkeypatch, exhausted=False) as (lab, tx):
        visible = [bot_thread(severity="P1")]
        tx.api.review_threads = lambda *args: visible
        lab.advance_remote_file("external.txt")
        with pytest.raises(job_land.BotParked):
            tx.run()
        lab.jobs.save(replace(lab.get(), max_reviews=lab.get().reviews_used + 1), time.time())
        accept_bot_fix(lab, change_text=True)
        visible[0]["resolved"] = True
        tx = restart_bot_tx(lab, tx)
        tx.api.find_review_reply = lambda *args: False
        tx.api.post_review_reply = lambda *args: None
        checked = []
        original = job_land.Transaction.check_updated_tree

        def record(self, head, main, tree):
            checked.append(git(lab.tree, "log", "-1", "--format=%B", head))
            return original(self, head, main, tree)

        monkeypatch.setattr(job_land.Transaction, "check_updated_tree", record)
        lab.edit(follow_branch=True)
        tx.run()
        unit = lab.get().public_text[0]["id"]
        title = job_text.unit_file(lab.folder(), unit, "title.txt").read_text()
        commit = job_text.unit_file(lab.folder(), unit, "commit.txt").read_text()
        assert checked and checked[-1].strip() == job_text.squash_message(title, commit).strip()


def test_bot_not_fixed_needs_exact_owner_acceptance_before_publication(make, monkeypatch):
    with bot_lab(make, monkeypatch, exhausted=False) as (lab, tx):
        tx.api.review_threads = lambda *args: [bot_thread(severity="P1")]
        with pytest.raises(job_land.BotParked):
            tx.run()
        old = lab.land()["H"]
        accept_bot_fix(lab, status="not_fixed", reason="Already guarded for @someone")
        tx = restart_bot_tx(lab, tx)
        with pytest.raises(job_land.LandStop, match="BOT_ACCEPT") as stopped:
            tx.run()
        assert stopped.value.reason == "bot_reason_approval"
        token = lab.land()["bot"]["owner_pending"]["digest"]
        assert lab.land()["H"] == old
        # A new owner entry without the bound token cannot approve a reason.
        lab.jobs.save(
            replace(
                lab.get(),
                events=(
                    *lab.get().events,
                    {
                        "type": "resume",
                        "entry": 1,
                        "reason": "continue",
                    },
                ),
            ),
            time.time(),
        )
        tx = restart_bot_tx(lab, tx)
        with pytest.raises(job_land.LandStop, match="BOT_ACCEPT"):
            tx.run()
        lab.jobs.save(
            replace(
                lab.get(),
                events=(
                    *lab.get().events,
                    {
                        "type": "resume",
                        "entry": 2,
                        "reason": f"BOT_ACCEPT {token}",
                    },
                ),
            ),
            time.time(),
        )
        tx = restart_bot_tx(lab, tx)
        replies = []
        tx.api.find_review_reply = lambda *args: args[3] in replies
        tx.api.post_review_reply = lambda *args: replies.append(args[3])
        lab.edit(follow_branch=True)
        tx.run()
        assert lab.get().stage == "deliver_pending"
        assert len(replies) == 1
        assert "@someone" not in replies[0]
        assert "@\u200bsomeone" in replies[0]
        assert lab.land()["bot"]["threads"]["thread-1"]["status"] == "answered"


@pytest.mark.parametrize(
    "mutation", ["foreign_head", "worker_status", "source", "path", "priority"]
)
def test_bot_fix_never_adopts_foreign_or_changed_evidence(make, monkeypatch, mutation):
    with bot_lab(make, monkeypatch, exhausted=False) as (lab, tx):
        visible = [bot_thread(severity="P2")]
        tx.api.review_threads = lambda *args: visible
        with pytest.raises(job_land.BotParked):
            tx.run()
        old = lab.land()["H"]
        accept_bot_fix(lab)
        if mutation == "foreign_head":
            foreign = git(lab.bare, "commit-tree", f"{old}^{{tree}}", "-p", old, "-m", "foreign")
            git(lab.bare, "update-ref", f"refs/heads/{lab.land()['branch']}", foreign)
        elif mutation == "worker_status":
            (lab.folder() / "findings.json").write_text(
                '[{"id":"r2.F1","status":"not_fixed","reason":"different"}]', encoding="utf-8"
            )
        elif mutation == "source":
            visible[0]["body"] += "\nEdited"
        elif mutation == "path":
            visible[0]["path"] = "other.py"
        else:
            visible[0]["body"] = "P1: Problem 1"
        tx = restart_bot_tx(lab, tx)
        lab.edit(follow_branch=True)
        if mutation == "foreign_head":
            with pytest.raises(job_land.LandStop) as stopped:
                tx.run()
            assert stopped.value.reason == "land_head_changed"
        elif mutation == "worker_status":
            with pytest.raises(job_land.FreshnessRequeued):
                tx.run()
            assert lab.get().stage == "check"
        else:
            with pytest.raises(job_land.BotParked):
                tx.run()
            assert lab.get().stage == "fix"
        assert "pr merge" not in lab.writes()


def test_changed_worker_record_after_disposition_returns_to_a_new_round(make, monkeypatch):
    with bot_lab(make, monkeypatch, exhausted=False) as (lab, tx):
        tx.api.review_threads = lambda *args: [bot_thread(severity="P1")]
        with pytest.raises(job_land.BotParked):
            tx.run()
        accept_bot_fix(lab)
        # The worker amends the accepted fix; its record no longer matches the reviewed bytes.
        git(lab.tree, "commit", "--allow-empty", "-m", "fix(x): reword\n\n- Keep the fix")
        (lab.folder() / "findings.json").write_text(
            json.dumps(
                [
                    {
                        "id": lab.land()["bot"]["round"]["findings"][0],
                        "status": "fixed",
                        "commit": git(lab.tree, "rev-parse", "HEAD"),
                    }
                ]
            ),
            encoding="utf-8",
        )
        tx = restart_bot_tx(lab, tx)
        lab.edit(follow_branch=True)
        with pytest.raises(job_land.FreshnessRequeued):
            tx.run()
        job = lab.get()
        assert job.stage == "check"
        assert job.land_state["bot"]["round"]["awaiting"] is True
        assert job.land_state["bot"]["threads"]["thread-1"]["status"] == "open"
        assert lab.run("check") == 0
        refs = lab.get().land_state["bot"]["round"]["findings"]
        lab.scenario(
            [
                {
                    "reply": CODE_PASS
                    + "\n"
                    + "\n".join(f"BOT_DISPOSITION {r}: accepted" for r in refs)
                }
            ]
        )
        assert lab.run("review") == 0
        tx = restart_bot_tx(lab, tx)
        replies = []
        tx.api.find_review_reply = lambda *args: args[3] in replies
        tx.api.post_review_reply = lambda *args: replies.append(args[3])
        tx.run()
        assert lab.get().stage == "deliver_pending"


def test_late_low_observation_at_exhaustion_still_lands(make, monkeypatch):
    with bot_lab(make, monkeypatch, exhausted=False) as (lab, tx):
        visible = [bot_thread(severity="P2")]
        tx.api.review_threads = lambda *args: visible
        with pytest.raises(job_land.BotParked):
            tx.run()
        accept_bot_fix(lab)
        # The same thread gains new low content after its accepted fix, at the review limit.
        visible[0]["body"] = "P2: Problem 1, expanded"
        job = lab.get()
        lab.jobs.save(replace(job, reviews_used=job.max_reviews), time.time())
        tx = restart_bot_tx(lab, tx)
        lab.edit(follow_branch=True)
        tx.api.find_review_reply = lambda *args: False
        tx.api.post_review_reply = lambda *args: None
        tx.run()
        job = lab.get()
        assert job.stage == "deliver_pending"
        threads = job.land_state["bot"]["threads"]
        assert job.land_state["bot"]["followup"]["findings"] == (threads["thread-1"]["finding"],)
        assert "pr merge" in lab.writes()


@pytest.mark.parametrize("acknowledged", [False, True])
def test_reply_unknown_acknowledgement_requires_distinct_resume(acknowledged):
    from taskwatch import forge

    tx = job_land.Transaction.__new__(job_land.Transaction)
    tx.state = {"bot": {}, "pr": {"number": 1}}
    tx.repo = object()
    events = []
    posted = []
    visible = []
    tx.current = lambda: SimpleNamespace(events=events)
    tx.freshness = lambda: None
    tx.save = lambda **changes: tx.state.update(changes)

    def post(*args):
        posted.append(args[3])
        if acknowledged:
            visible.append(args[3])
        raise forge.Uncertain("lost acknowledgement")

    tx.api = SimpleNamespace(
        find_review_reply=lambda *args: args[3] in visible,
        post_review_reply=post,
    )
    candidate = {"root_id": 1, "body": "A reviewed reason\n\n<!-- taskwatch:answer thread=1 -->"}
    if acknowledged:
        tx.reply(candidate, "answer")
        tx.reply(candidate, "answer")
        assert len(posted) == 1
    else:
        for _ in range(2):
            with pytest.raises(job_land.LandStop) as stopped:
                tx.reply(candidate, "answer")
            assert stopped.value.reason == "land_interrupted"
        assert len(posted) == 1
        events.append({"type": "resume"})
        with pytest.raises(job_land.LandStop):
            tx.reply(candidate, "answer")
        assert len(posted) == 2


# --- the flow before review, CI fix rounds and the merge method ------------------------------


FLOW_HOST = {"ci_before_review": {"github.com/sample/project": True}}
CODE_FAIL_REPLY = (
    CODE_FAIL
    + "\n\n### F1\nThe input is wrong.\n"
    + json.dumps(
        {
            "finding": "F1",
            "severity": "P1",
            "category": "clarity",
            "rule": "other",
            "location": "out.txt:1",
        }
    )
)


def fix_turn(subject="fix(x): repair CI", bullet="- Make the failing check pass", path="fixed.txt"):
    """A fix session that adds one committed file, as the worker would."""
    script = (
        f"printf 'fixed\\n' > {path} && git add {path} && "
        f"git commit -q -m '{subject}' -m '{bullet}'"
    )
    return {"run": [["sh", "-c", script]], "reply": "Repaired."}


CI_FAILED = [ci([run_row(51, conclusion="failure")])]
CI_FAILED_AGAIN = [ci([run_row(51, attempt=2, conclusion="failure")])]
CI_GREEN_OTHER = [ci([run_row(52), push_run(62)])]


def test_a_title_that_fits_with_the_pr_suffix_lands(make):
    title = "feat(x): " + "a" * 59
    assert len(title) == 68 and len(title + " (#17)") == 74
    lab = make()
    lab.accept(title=title)
    lab.finish()
    state = lab.land()
    assert git(lab.bare, "log", "-1", "--format=%s", state["S"]) == title + " (#17)"
    assert len(git(lab.bare, "log", "-1", "--format=%s", state["S"])) > 72


def test_ci_before_review_fixes_the_draft_and_merges_the_same_pr(make):
    lab = make(window=90, host=FLOW_HOST, ci_fix_max=1, warp=True)
    lab.prepare()
    job = lab.get()
    assert job.stage == "land" and job.reviews == ()
    lab.edit(follow_branch=1, ci=[*CI_FAILED, *CI_FAILED_AGAIN, *CI_GREEN_OTHER])
    lab.scenario([fix_turn(), {"reply": f"{CODE_PASS}\nNo findings."}])
    done = lab.finish()
    state = lab.land()
    forge = lab.forge()
    assert len(forge["created"]) == 1 and forge["created"][0]["draft"] is True
    assert forge["pulls"]["17"]["draft"] is False
    assert forge["pulls"]["17"]["body"] == lab.reviewed_text()["body.md"]
    assert [r["reason"] for r in state["returns"]] == ["ci_failed"]
    assert (state["returns"][0]["pr"], state["returns"][0]["round"]) == (17, 1)
    assert [e.get("type") for e in done.events].count("ci_fix") == 1
    assert len(done.reviews) == 1 and done.reviews_used == 1
    assert lab.writes() == ["pr create", "run rerun", "pr edit", "pr ready", "pr merge"]
    assert git(lab.bare, "log", "-1", "--format=%s", state["S"]) == "feat(x): add (#17)"


def test_the_draft_ci_wait_holds_no_repository_lock(make):
    lab = make()
    lab.accept()
    lock = lab.repo / ".git" / "HEAD"
    with lock.open() as held, lock.open() as other:
        job = lab.put("land")
        ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
        tx = job_land.Transaction(ctx, held.fileno())
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for name in (
            "initialize_draft",
            "base_guard",
            "head",
            "observe_base_update",
            "draft_pull_request",
            "to_review",
        ):
            setattr(tx, name, lambda *args, **kwargs: None)
        seen = {}

        def ci(**kwargs):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            seen["marker"] = tx.state.get("draft_unlocked")

        tx.ci = ci
        tx.draft()
    assert seen["marker"] == job.attempt


def test_a_crash_during_the_unlocked_draft_ci_wait_reuses_the_push_and_pr(make):
    lab = make(window=90, host=FLOW_HOST)
    lab.prepare()
    lab.edit(kill_on_ci=1)
    lab.scenario([{"reply": f"{CODE_PASS}\nNo findings."}])
    lab.finish()
    forge = lab.forge()
    assert len(forge["created"]) == 1 and list(forge["pulls"]) == ["17"]
    assert lab.writes() == ["pr create", "pr edit", "pr ready", "pr merge"]
    assert lab.remote_land_branch() == lab.land()["H"]


@pytest.mark.parametrize(("draft", "main_moved"), [(True, False), (True, True), (False, True)])
def test_ci_fix_checks_the_overlap_against_current_main(make, draft, main_moved):
    lab = make(window=90, host=FLOW_HOST if draft else None, ci_fix_max=1, warp=True)
    seed_shared_file(lab)
    build = lab.prepare if draft else lab.accept
    build({"shared.txt": "A\nb\nc\n"})
    old_main = lab.advance_remote_file("shared.txt", "a\nb\nC\n")
    lab.edit(follow_branch=True, ci=[*CI_FAILED, *CI_FAILED_AGAIN, *CI_GREEN_OTHER])
    fix = fix_turn()
    if main_moved:
        fix["run"][0][-1] += (
            " && printf 'A\\nb\\nF\\n' > shared.txt && git add shared.txt"
            " && git commit -q -m 'fix(x): restore shared output' -m '- Align the shared output'"
        )
    lab.scenario([fix, {"reply": f"{CODE_PASS}\nNo findings."}])
    lab.drive(lambda j: j.stage == "fix")
    failed_head = lab.land()["H"]
    lab.drive(lambda j: j.stage == "land")
    main = lab.advance_remote_file("shared.txt", "a\nb\nF\n") if main_moved else old_main
    if draft:
        lab.drive(lambda j: j.stage == "review")
        green_draft = lab.land()["H"]
        assert green_draft != failed_head
    lab.finish()
    state = lab.land()
    assert state["M"] == main
    assert state["H"] != failed_head
    if draft:
        assert state["H"] == green_draft
    expected = "A\nb\nF" if main_moved else "A\nb\nC"
    assert git(lab.bare, "show", f"{state['S']}:shared.txt") == expected
    assert git(lab.bare, "show", f"{state['S']}:fixed.txt") == "fixed"
    assert len(lab.forge()["created"]) == 1


@pytest.mark.parametrize("draft", [True, False])
def test_published_ci_fix_can_resume_after_the_first_base_update_check_fails(make, draft):
    lab = make(window=90, host=FLOW_HOST if draft else None, ci_fix_max=2, warp=True)
    seed_shared_file(lab)
    script = (
        "from pathlib import Path\n"
        "import sys\n"
        "sys.exit(Path('shared.txt').read_text().endswith('C\\n') "
        "and not Path('fixed2.txt').exists())"
    )
    lab.jobs.save(replace(lab.get(), check_command=(sys.executable, "-c", script)), time.time())
    build = lab.prepare if draft else lab.accept
    build({"shared.txt": "A\nb\nc\n"})
    lab.edit(follow_branch=True, ci=[*CI_FAILED, *CI_FAILED_AGAIN, *CI_GREEN_OTHER])
    passed = {"reply": f"{CODE_PASS}\nNo findings."}
    first = [fix_turn()] if draft else [fix_turn(), passed]
    lab.scenario([*first, fix_turn(path="fixed2.txt"), passed])
    lab.drive(lambda j: j.stage == "fix")
    published = lab.remote_land_branch()
    lab.drive(lambda j: j.stage == "land")
    main = lab.advance_remote_file("shared.txt", "a\nb\nC\n")
    assert lab.park("land_base_update_failed").resume_stage == "fix"
    assert lab.remote_land_branch() == published
    lab.resume()
    lab.finish()
    state = lab.land()
    assert state["M"] == main
    assert git(lab.bare, "show", f"{state['S']}:fixed2.txt") == "fixed"
    assert git(lab.bare, "show", f"{state['S']}:shared.txt") == "A\nb\nC"
    assert len(lab.forge()["created"]) == 1


@pytest.mark.parametrize(
    ("stop", "change"),
    [("check", ""), ("before:push", ""), ("before:push", "title"), ("after:push", "result")],
)
def test_draft_base_update_reuses_only_a_current_checked_push_intent(make, stop, change):
    lab = make(window=90, host=FLOW_HOST)
    seed_shared_file(lab)
    checked = lab.base / "checked-heads"
    marker = lab.base / "interrupt"
    script = (
        "import os, signal, subprocess\n"
        "from pathlib import Path\n"
        "if Path('shared.txt').read_text().endswith('C\\n'):\n"
        "    head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True)\n"
        f"    with Path({str(checked)!r}).open('a') as log: log.write(head)\n"
        f"marker = Path({str(marker)!r})\n"
        "if marker.exists():\n"
        "    marker.unlink()\n"
        "    os.kill(os.getppid(), signal.SIGKILL)\n"
    )
    lab.jobs.save(replace(lab.get(), check_command=(sys.executable, "-c", script)), time.time())
    lab.prepare({"shared.txt": "A\nb\nc\n"})
    main = lab.advance_remote_file("shared.txt", "a\nb\nC\n")
    lab.edit(follow_branch=True)
    if stop == "check":
        marker.touch()
    else:
        lab.trap(stop)
    lab.scan_once()
    lab.service.wait()
    assert lab.get().stage == "land"
    (first_check,) = checked.read_text(encoding="utf-8").splitlines()
    candidate = lab.land().get("base_update", {}).get("head")
    if stop == "after:push":
        assert candidate == lab.remote_land_branch()
    else:
        assert not git(lab.bare, "for-each-ref", "refs/heads/*-land")
    if stop != "check":
        assert first_check == candidate

    if change == "title":
        lab.write_text("title.txt", "fix(x): update the publication title\n")
    if change == "result":
        (lab.tree / "out.txt").write_text("repaired\n", encoding="utf-8")
        git(lab.tree, "add", "out.txt")
        git(lab.tree, "commit", "-m", "fix(x): repair output", "-m", "- Match the intended output")
    lab.drive(lambda j: j.stage == "review")
    head = lab.land()["H"]
    assert lab.remote_land_branch() == head
    assert git(lab.bare, "show", f"{head}:shared.txt") == "A\nb\nC"
    assert git(lab.bare, "rev-parse", f"{head}^") == main
    if change == "title":
        subject = git(lab.bare, "log", "-1", "--format=%s", head)
        assert subject == "fix(x): update the publication title"
    if change == "result":
        assert git(lab.bare, "show", f"{head}:out.txt") == "repaired"
    # A normal check can be reused after a title edit; only the merged candidate matters.
    expected = [first_check]
    if change or stop == "check":
        expected.append(head)
    else:
        assert head == candidate
    assert checked.read_text(encoding="utf-8").splitlines() == expected
    lab.scenario([{"reply": f"{CODE_PASS}\nNo findings."}])
    lab.finish()
    assert lab.land()["H"] == head


def test_a_title_edited_after_the_check_returns_to_check_before_the_draft(make):
    lab = make(window=90, host=FLOW_HOST)
    lab.prepare()
    assert lab.get().stage == "land"
    lab.write_text("title.txt", "changed title\n")
    assert lab.run("land") == 0
    job = lab.get()
    assert job.stage == "check" and job.texts == {} and job.fingerprint == ""
    assert lab.forge().get("created", []) == [] and lab.writes() == []


def test_a_review_fix_runs_ci_again_before_the_next_review(make):
    lab = make(window=90, host=FLOW_HOST)
    lab.prepare()
    lab.edit(follow_branch=1)
    lab.scenario(
        [
            {"reply": CODE_FAIL_REPLY},
            fix_turn("fix(x): correct input", "- Preserve valid input"),
            {"reply": f"{CODE_PASS}\nNo findings."},
        ]
    )
    for expected in ("review", "fix", "check"):
        lab.scan_once()
        lab.service.wait()
        assert lab.get().stage == expected
    head = git(lab.tree, "rev-parse", "HEAD")
    (lab.folder() / "findings.json").write_text(
        json.dumps([{"id": "r1.F1", "status": "fixed", "commit": head}]), encoding="utf-8"
    )
    job = lab.finish()
    assert len(job.reviews) == 2
    assert job.reviews[0]["verdict"] == "FAIL" and job.reviews[1]["verdict"] == "PASS"
    assert job.reviews[1]["fingerprint"] == head
    order = [event.get("type") for event in job.events]
    reviews = [index for index, kind in enumerate(order) if kind == "review"]
    drafts = [index for index, kind in enumerate(order) if kind == "draft_ci"]
    assert len(drafts) == 2 and reviews[0] < drafts[1] < reviews[1]
    assert lab.forge()["ci_calls"] >= 2 and lab.writes()[-2:] == ["pr ready", "pr merge"]


def test_ci_fix_and_review_budgets_are_kept_apart(make):
    lab = make(ci_fix_max=1)
    lab.accept()
    job = lab.put("land")
    with (lab.repo / ".git" / "HEAD").open() as lock:
        ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
        tx = job_land.Transaction(ctx, lock.fileno())
        tx.state = {
            **job.land_state,
            "pr": {"number": 17, "url": "https://github.com/sample/project/pull/17"},
            "H": git(lab.tree, "rev-parse", "HEAD"),
        }
        with pytest.raises(job_land.Routed):
            tx.return_for_ci_fix("draft", "boom")
        routed = lab.get()
        assert (routed.stage, routed.reviews_used) == ("fix", 1)
        assert [e.get("type") for e in routed.events].count("ci_fix") == 1
        assert len(lab.land()["returns"]) == 1
        job = lab.put("land")
        tx.ctx = Ctx(lab.jobs, ctx.config, job, lab.folder(), lab.tree)
        tx.state = dict(job.land_state)
        assert tx.return_for_ci_fix("draft", "again") is False
        assert lab.get().reviews_used == 1
        assert len(lab.land()["returns"]) == 1


def _ci_fix_round(lab, evidence, jobs, tail):
    """Route one CI fix round with fake forge reads; returns the fix prompt and the event."""
    from taskwatch.job_runner import _fix_reason

    lab.accept()
    job = lab.put("land")
    head = git(lab.tree, "rev-parse", "HEAD")
    with (lab.repo / ".git" / "HEAD").open() as lock:
        ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
        tx = job_land.Transaction(ctx, lock.fileno())
        tx.state = {
            **job.land_state,
            "pr": {"number": 17, "url": "https://github.com/sample/project/pull/17"},
            "H": head,
            "ci_evidence": evidence,
        }
        tx.repo = SimpleNamespace(host="github.com", owner="sample", name="project")
        tx.api.failed_jobs = jobs
        tx.api.job_log_tail = tail
        with pytest.raises(job_land.Routed):
            tx.return_for_ci_fix("draft", "registered CI is not successful")
    routed = lab.get()
    event = [e for e in routed.events if e.get("type") == "ci_fix"][0]
    return _fix_reason(routed), event


def _evidence(kind, name, conclusion, run_id=None, workflow=None, ident=1):
    return {
        "kind": kind,
        "id": ident,
        "name": name,
        "workflow": workflow,
        "conclusion": conclusion,
        "run_id": run_id,
    }


def test_a_ci_fix_event_names_the_failing_checks_and_saves_the_log_tail(make):
    lab = make(ci_fix_max=1)
    evidence = [
        _evidence("run", "CI", "failure", workflow=".github/workflows/ci.yml", ident=501),
        _evidence("check", "lint", "success", run_id=501, ident=2),
        _evidence("check", "tests", "failure", run_id=501, ident=3),
    ]
    reads = []

    def tail(repo, job_id, lines):
        reads.append((job_id, lines))
        return "line\nAssertionError: boom"

    prompt, event = _ci_fix_round(
        lab,
        evidence,
        lambda repo, run_id, head: [
            {"id": 77, "name": "tests", "url": "https://ci.invalid/job/77", "step": "Run tests"}
        ],
        tail,
    )
    assert [f["name"] for f in event["ci_failures"]] == ["CI", "tests"]
    (log,) = event["ci_logs"]
    assert (log["run_id"], log["step"]) == (501, "Run tests")
    assert reads == [(77, 80)]
    assert Path(log["path"]).read_text(encoding="utf-8").endswith("AssertionError: boom\n")
    assert Path(log["path"]).name == "ci-fix-1-77.log"
    assert "Failing checks:" in prompt and "- tests (failure, run 501)" in prompt
    assert "failed step: Run tests" in prompt and log["path"] in prompt


def test_a_ci_fix_round_starts_when_the_log_read_times_out(make):
    lab = make(ci_fix_max=1)
    evidence = [_evidence("run", "CI", "failure", workflow="ci.yml", ident=501)]

    def tail(repo, job_id, lines):
        raise job_land.forge.Pending("command timed out; output withheld")

    prompt, event = _ci_fix_round(
        lab,
        evidence,
        lambda repo, run_id, head: [{"id": 77, "name": "tests", "url": "", "step": "Run tests"}],
        tail,
    )
    (log,) = event["ci_logs"]
    assert "path" not in log and log["error"] == "log could not be read"
    assert not list((lab.folder() / "logs").glob("ci-fix-*"))
    assert "log could not be read" in prompt and "failed step: Run tests" in prompt


def test_a_ci_fix_for_a_failing_status_lists_the_name_without_a_log(make):
    lab = make(ci_fix_max=1)

    def never(*args):
        raise AssertionError("no Actions run to read")

    prompt, event = _ci_fix_round(
        lab, [_evidence("status", "ci/external", "failure")], never, never
    )
    assert not event["ci_logs"]
    assert "- ci/external (failure)" in prompt
    assert "No Actions job log is available" in prompt


def test_an_interrupted_ci_fix_return_writes_nothing(make):
    from taskwatch.job_runner import StaleAttempt

    lab = make(ci_fix_max=1)
    lab.accept()
    job = lab.put("land")
    stale = replace(job, attempt=job.attempt + 1)
    with (lab.repo / ".git" / "HEAD").open() as lock:
        ctx = Ctx(lab.jobs, load_job_config(lab.root), stale, lab.folder(), lab.tree)
        tx = job_land.Transaction(ctx, lock.fileno())
        tx.state = {
            **job.land_state,
            "pr": {"number": 17, "url": "https://github.com/sample/project/pull/17"},
            "H": git(lab.tree, "rev-parse", "HEAD"),
        }
        with pytest.raises(StaleAttempt):
            tx.return_for_ci_fix("draft", "boom")
    current = lab.get()
    assert current.stage == "land" and "returns" not in current.land_state
    assert [e.get("type") for e in current.events].count("ci_fix") == 0


def test_the_ci_fix_budget_exhausts_to_a_stop_without_a_review(make):
    lab = make(window=90, host=FLOW_HOST, ci_fix_max=0, warp=True)
    lab.prepare()
    lab.edit(follow_branch=1, ci=[*CI_FAILED, *CI_FAILED_AGAIN])
    job = lab.park("land_ci_failed")
    assert job.reviews_used == 0 and job.reviews == ()
    assert "returns" not in lab.land()
    assert lab.writes() == ["pr create", "run rerun"]


def test_a_merge_method_repository_keeps_its_commits(make):
    lab = make(merge_method="merge")
    lab.accept()
    result = lab.get().reviews[-1]["fingerprint"]
    lab.finish()
    state = lab.land()
    assert state["H"] == result
    assert git(lab.bare, "rev-list", "--parents", "-n", "1", state["S"]).split() == [
        state["S"],
        state["M"],
        result,
    ]
    assert git(lab.bare, "merge-base", "--is-ancestor", result, state["S"]) == ""
    assert git(lab.bare, "rev-parse", f"{state['S']}^{{tree}}") == state["T"]
    assert state["tree_verified"] is True and lab.forge()["merge_methods"] == ["merge"]
    assert lab.writes() == ["pr create", "pr merge"]


def test_a_merge_repository_republishes_a_same_tree_commit(make):
    host = {**FLOW_HOST, "merge_method": {"github.com/sample/project": "merge"}}
    lab = make(window=30, host=host)
    lab.prepare()
    lab.edit(follow_branch=1)
    lab.scan_once()
    lab.service.wait()
    assert lab.get().stage == "review"
    first = git(lab.tree, "rev-parse", "HEAD")
    git(lab.tree, "commit", "--allow-empty", "-m", "chore(x): keep the head", "-m", "- Keep it")
    second = git(lab.tree, "rev-parse", "HEAD")
    assert git(lab.tree, "rev-parse", "HEAD^{tree}") == git(
        lab.tree, "rev-parse", f"{first}^{{tree}}"
    )
    assert lab.run("check") == 0
    assert lab.get().stage == "land"
    lab.scan_once()
    lab.service.wait()
    assert lab.get().stage == "review"
    lab.scenario([{"reply": f"{CODE_PASS}\nNo findings."}])
    job = lab.finish()
    state = lab.land()
    assert job.stage == "done" and state["H"] == second
    assert git(lab.bare, "rev-list", "--parents", "-n", "1", state["S"]).split() == [
        state["S"],
        state["M"],
        second,
    ]
    assert lab.forge()["merge_methods"] == ["merge"]
    assert len(lab.forge()["created"]) == 1


@pytest.mark.parametrize("published", [False, True])
def test_a_merge_method_repository_parks_a_moved_base(make, published):
    lab = make(merge_method="merge", window=30)
    lab.accept()
    if published:
        lab.edit(advance_main_on_ci=1)
    else:
        lab.advance_remote_file("later.txt")
    job = lab.park("land_base_moved")
    if published:
        assert job.land_state["H"] == job.reviews[-1]["fingerprint"]
    else:
        cleaned_forge(lab)
    assert not lab.forge().get("merge_calls")
    lab.resume()
    assert lab.get().resume_stage == "land"


def test_a_second_text_edit_on_the_same_head_is_not_an_unknown_ack(make):
    lab = make()
    lab.accept()
    head = git(lab.tree, "rev-parse", "HEAD")
    pr = SimpleNamespace(
        number=17,
        url="https://github.com/sample/project/pull/17",
        head_sha=head,
        title="feat(x): add",
        body="published body\n",
    )
    calls = []
    with (lab.repo / ".git" / "HEAD").open() as lock:
        job = lab.put("land")
        ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
        tx = job_land.Transaction(ctx, lock.fileno())
        tx.state = {
            **job.land_state,
            "H": head,
            "pr": {"number": 17, "url": pr.url},
            "published_text": {"title": pr.title, "body": pr.body},
        }
        tx.repo = SimpleNamespace(owner="sample", name="project")
        tx.api.read_pull_request = lambda *args: pr

        def edit(repo, number, sha, title, body_file):
            pr.title = title
            pr.body = Path(body_file).read_text(encoding="utf-8")
            calls.append(body_file)

        tx.api.edit_pull_request = edit
        tx.freshness = lambda: None
        tx.validate_pr = lambda observed: observed
        for body in ("first\n", "second\n"):
            tx.title = "feat(x): add"
            tx.body = body
            tx.body_file = lab.folder() / "land-text" / "body.md"
            tx.body_file.parent.mkdir(parents=True, exist_ok=True)
            tx.body_file.write_text(body, encoding="utf-8")
            tx.edit_published_pr()
            tx.state = {**tx.state, "published_text": {"title": tx.title, "body": tx.body}}
    assert pr.body == "second\n" and len(calls) == 2


def test_the_final_ci_gate_opens_its_own_window_after_the_review(make):
    lab = make(window=30, host=FLOW_HOST)
    lab.prepare()
    lab.edit(follow_branch=1)
    lab.scan_once()
    lab.service.wait()
    assert lab.get().stage == "review"
    with lab.jobs.state.lock():
        job = lab.get()
        lab.jobs.save(replace(job, land_state={**job.land_state, "ci_deadline": 0}), time.time())
    lab.scenario([{"reply": f"{CODE_PASS}\nNo findings."}])
    lab.finish()
    state = lab.land()
    assert state["S"] and len(lab.forge()["merge_calls"]) == 1


def test_a_lost_edit_readback_clears_its_intent_on_resume(make):
    lab = make()
    lab.accept()
    head = git(lab.tree, "rev-parse", "HEAD")
    pr = SimpleNamespace(
        number=17,
        url="https://github.com/sample/project/pull/17",
        head_sha=head,
        title="feat(x): add",
        body="first\n",
    )
    with (lab.repo / ".git" / "HEAD").open() as lock:
        job = lab.put("land")
        ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
        tx = job_land.Transaction(ctx, lock.fileno())
        tx.state = {
            **job.land_state,
            "H": head,
            "pr": {"number": 17, "url": pr.url},
            "published_text": {"title": pr.title, "body": "published body\n"},
            "edit_intent": {"head": head, "entry": 0},
        }
        tx.repo = SimpleNamespace(owner="sample", name="project")
        tx.api.read_pull_request = lambda *args: pr
        tx.freshness = lambda: None
        tx.validate_pr = lambda observed: observed
        tx.title, tx.body = "feat(x): add", "first\n"
        tx.edit_published_pr()
        assert tx.state.get("edit_intent") == {}
        calls = []

        def edit(repo, number, sha, title, body_file):
            pr.body = Path(body_file).read_text(encoding="utf-8")
            calls.append(pr.body)

        tx.api.edit_pull_request = edit
        tx.body = "second\n"
        tx.body_file = lab.folder() / "land-text" / "body.md"
        tx.body_file.parent.mkdir(parents=True, exist_ok=True)
        tx.body_file.write_text(tx.body, encoding="utf-8")
        tx.edit_published_pr()
    assert pr.body == "second\n" and calls == ["second\n"]


def test_the_ci_window_opens_per_cycle_and_keeps_a_retry(make):
    lab = make()
    lab.accept()
    head = git(lab.tree, "rev-parse", "HEAD")
    with (lab.repo / ".git" / "HEAD").open() as lock:
        job = lab.put("land")
        ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
        tx = job_land.Transaction(ctx, lock.fileno())
        tx.state = {
            **job.land_state,
            "H": head,
            "ci_gate": {"head": head, "cycle": "check:1"},
            "ci_started_at": 1.0,
            "ci_deadline": 0,
        }
        tx.observe_ci = lambda: (_ for _ in ()).throw(job_land.LandStop("land_ci_failed", "stop"))
        with pytest.raises(job_land.LandStop):
            tx.ci(bots=False, cycle="check:2")
        assert tx.state["ci_gate"] == {"head": head, "cycle": "check:2"}
        assert tx.state["ci_deadline"] > time.time()
        deadline, started = tx.state["ci_deadline"], tx.state["ci_started_at"]
        with pytest.raises(job_land.LandStop):
            tx.ci(bots=False, cycle="check:2")
        assert (tx.state["ci_deadline"], tx.state["ci_started_at"]) == (deadline, started)


def test_the_draft_ci_observes_with_the_check_cycle(make):
    lab = make()
    lab.accept()
    with (lab.repo / ".git" / "HEAD").open() as lock:
        job = lab.put("land")
        ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
        tx = job_land.Transaction(ctx, lock.fileno())
        tx.state = {**job.land_state, "identity": "cycle-1"}
        captured = {}
        for name in (
            "initialize_draft",
            "republish_for_tree",
            "base_guard",
            "head",
            "observe_base_update",
            "draft_pull_request",
            "to_review",
        ):
            setattr(tx, name, lambda *args, **kwargs: None)
        tx.ci = lambda **kwargs: captured.update(kwargs)
        tx.draft()
    assert captured == {"bots": False, "cycle": "cycle-1"}


# --- command limits --------------------------------------------------------------------------


def test_land_command_timeout_defaults_to_300_seconds(tmp_path):
    root = tmp_path / "root"
    assert cli_main(["--root", str(root), "init"]) == 0
    path = root / "taskwatch" / "jobs-config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config.pop("land_command_timeout", None)
    path.write_text(json.dumps(config), encoding="utf-8")
    assert load_job_config(root).land_command_timeout == 300


@pytest.mark.parametrize("value", [0, -1, 1.5, "300", True, None])
def test_land_command_timeout_is_a_positive_integer(tmp_path, value):
    root = tmp_path / "root"
    assert cli_main(["--root", str(root), "init"]) == 0
    path = root / "taskwatch" / "jobs-config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["land_command_timeout"] = value
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError, match="land_command_timeout"):
        load_job_config(root)


def test_a_slow_land_git_command_stops_with_the_full_command(make):
    lab = make()
    lab.accept()
    slow_command(lab, ["remote", "get-url"], 0.5)
    job = lab.put("land")
    ctx = Ctx(
        lab.jobs,
        replace(load_job_config(lab.root), land_command_timeout=0.2),
        job,
        lab.folder(),
        lab.tree,
    )
    assert job_land.run_land(ctx) == 1
    stopped = lab.get()
    assert (stopped.stage, stopped.wait_reason) == ("user_wait", "land_interrupted")
    assert stopped.error == "command timed out after 0.2 seconds: git remote get-url --all origin"


def test_a_slow_land_gh_command_stops_with_the_full_command(make):
    lab = make()
    lab.accept()
    slow_command(lab, ["auth", "status"], 0.5, gh=True)
    job = lab.put("land")
    ctx = Ctx(
        lab.jobs,
        replace(load_job_config(lab.root), land_command_timeout=0.2),
        job,
        lab.folder(),
        lab.tree,
    )
    assert job_land.run_land(ctx) == 1
    stopped = lab.get()
    assert (stopped.stage, stopped.wait_reason) == ("user_wait", "land_interrupted")
    assert stopped.error == (
        "command timed out after 0.2 seconds: gh auth status --hostname github.com"
    )


def test_a_land_git_timeout_reaches_the_stop_with_the_command(make, monkeypatch):
    lab = make()
    lab.accept()
    job = lab.put("land")
    argv = ["git", "push", "origin", "topic:topic-land"]

    def timeout(self):
        raise subprocess.TimeoutExpired(argv, 300)

    monkeypatch.setattr(job_land.Transaction, "run", timeout)
    ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
    assert job_land.run_land(ctx) == 1
    stopped = lab.get()
    assert (stopped.stage, stopped.wait_reason) == ("user_wait", "land_interrupted")
    assert stopped.error == "command timed out after 300 seconds: git push origin topic:topic-land"
    assert stopped.land_state["last_error"] == "land_interrupted"


def test_a_land_command_inside_the_limit_lets_landing_finish(make):
    lab = make(host={"land_command_timeout": 2})
    lab.accept()
    slow_command(lab, ["remote", "get-url"], 0.5)
    lab.finish()
    assert lab.writes() == ["pr create", "pr merge"]
    assert lab.land()["install"]["status"] == "succeeded"


def amended_spec(lab: Lab) -> dict:
    path = lab.base / "amended-spec.md"
    path.write_text((lab.base / "spec.md").read_text() + "\nAmended.\n", encoding="utf-8")
    return {"spec": str(path)}


def test_amend_after_publication_returns_to_fix_on_the_same_pr_without_a_ci_round(make):
    lab = make(ci_fix_max=2)
    lab.accept()
    head = git(lab.tree, "rev-parse", "HEAD")
    spent = {"reason": "ci_failed", "pr": 17, "round": 1, "head": head, "message": "boom"}
    published = {
        "pr": {"number": 17, "url": "https://github.com/sample/project/pull/17"},
        "H": head,
        "returns": [spent],
        "ci_green": {"head": head},
        "ci_deadline": 99.0,
        "rerun_round": 1,
    }
    job = lab.put("land", land_state=published)
    amended = lab.jobs.amend(job.id, amended_spec(lab), "plan changed", 50.0)
    state = lab.land()
    assert (amended.stage, amended.resume_stage, amended.ended_at) == ("fix", "fix", 50.0)
    assert state["pr"] == published["pr"] and state["H"] == head
    assert not {"ci_green", "ci_deadline", "rerun_round"} & state.keys()
    assert state["returns"] == [
        spent,
        {
            "reason": "amended",
            "pr": 17,
            "round": 1,
            "head": head,
            "message": "amended: plan changed",
        },
    ]
    assert sum(r["reason"] == "ci_failed" for r in state["returns"]) == 1  # the budget is kept
    assert amended.events[-1]["return"] == {"reason": "amended", "pr": 17, "round": 1}
    assert (amended.reviews_used, amended.max_reviews) == (job.reviews_used, job.max_reviews)


def test_amend_before_publication_clears_the_landing_state_and_routes_like_check(make):
    lab = make()
    lab.accept()
    job = lab.put("land", land_state={"R": "r" * 40, "phase": "prepared"})
    amended = lab.jobs.amend(job.id, amended_spec(lab), "plan changed", 50.0)
    assert (amended.stage, dict(amended.land_state)) == ("fix", {})
    assert "return" not in amended.events[-1]
    assert lab.writes() == []


# --- releasing the repository while a landing only waits on CI ---------------------------------

CONCURRENT_HOST = {"land_concurrent_ci": {"github.com/sample/project": True}}


def lock_probe(lab):
    path = lab.repo / ".git" / "taskwatch-land.lock"

    def available() -> bool:
        with path.open("a") as contender:
            try:
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True

    return available


def land_in_process(lab):
    """Run the landing in this process, so the patched methods apply to it."""
    job = lab.put("land")
    code = run_job(lab.jobs, load_job_config(lab.root), job.id, job.attempt)
    assert code == 0, (lab.get().wait_reason, lab.get().error)
    assert lab.get().stage == "deliver_pending"


def watch_ci(monkeypatch, lab, *, first=None):
    """Record the lock, the marker and the head at each CI observation of the landing."""
    available = lock_probe(lab)
    observe = job_land.Transaction.observe_ci
    seen = []

    def watch(tx):
        seen.append(
            {"free": available(), "marker": tx.state.get("unlocked"), "head": tx.state["H"]}
        )
        if first and len(seen) == 1:
            first()
        return observe(tx)

    monkeypatch.setattr(job_land.Transaction, "observe_ci", watch)
    return seen


def other_landing(lab, tmp_path, monkeypatch, files):
    """Another landing job of the repository: a worktree whose result changes these files."""
    tree = tmp_path / "other-tree"
    base = git(lab.repo, "rev-parse", "main")
    git(lab.repo, "worktree", "add", "-b", "other-result", str(tree))
    for name, text in files.items():
        (tree / name).write_text(text, encoding="utf-8")
    git(tree, "add", "-A")
    git(tree, "commit", "-m", "feat(y): other\n\nWhy.")
    other = SimpleNamespace(id="other", base=base, workspace=str(tree))
    monkeypatch.setattr(job_land.Transaction, "other_landing_jobs", lambda tx: iter([other]))


@pytest.mark.parametrize("with_install", [False, True])
def test_post_merge_ci_without_a_hook_leaves_the_attempt_unlocked(make, monkeypatch, with_install):
    lab = make(window=60) if with_install else make(window=60, install=None)
    lab.accept()
    markers = []
    inspect_merged_ci = job_land.Boundary.inspect_merged_ci

    def observe(api, *args, **kwargs):
        markers.append(lab.land().get("unlocked"))
        return inspect_merged_ci(api, *args, **kwargs)

    monkeypatch.setattr(job_land.Boundary, "inspect_merged_ci", observe)
    land_in_process(lab)
    attempt = lab.get().attempt
    assert set(markers) == ({None} if with_install else {attempt})


def test_a_disjoint_landing_waits_on_ci_without_the_lock_and_takes_it_back(
    make, monkeypatch, tmp_path
):
    lab = make(window=60, host=CONCURRENT_HOST)
    lab.accept()
    other_landing(lab, tmp_path, monkeypatch, {"other.txt": "o\n"})
    seen = watch_ci(monkeypatch, lab)
    land_in_process(lab)
    attempt = lab.get().attempt
    assert seen[0] == {"free": True, "marker": attempt, "head": lab.land()["H"]}
    # The merge gate observes CI again, and the lock and the reservation are back by then.
    assert all(call["free"] is False and call["marker"] == 0 for call in seen[1:])
    assert lab.land()["S"] and lab.writes() == ["pr create", "pr merge"]


def test_a_landing_that_shares_a_file_keeps_the_lock_during_ci(make, monkeypatch, tmp_path):
    lab = make(window=60, host=CONCURRENT_HOST)
    lab.accept()
    other_landing(lab, tmp_path, monkeypatch, {"out.txt": "other\n"})
    seen = watch_ci(monkeypatch, lab)
    land_in_process(lab)
    assert {call["free"] for call in seen} == {False}
    assert {call["marker"] for call in seen} == {None}


def test_the_lock_stays_held_during_ci_without_the_key(make, monkeypatch, tmp_path):
    lab = make(window=60)
    lab.accept()
    other_landing(lab, tmp_path, monkeypatch, {"other.txt": "o\n"})
    seen = watch_ci(monkeypatch, lab)
    land_in_process(lab)
    assert {call["free"] for call in seen} == {False}
    assert {call["marker"] for call in seen} == {None}


def test_a_main_that_moved_during_the_unlocked_wait_is_rebased_and_tested_again(
    make, monkeypatch, tmp_path
):
    lab = make(window=60, host=CONCURRENT_HOST)
    lab.accept()
    lab.edit(follow_branch=True)
    other_landing(lab, tmp_path, monkeypatch, {"other.txt": "o\n"})
    moved = []
    seen = watch_ci(monkeypatch, lab, first=lambda: moved.append(lab.advance_remote_file("m.txt")))
    land_in_process(lab)
    state = lab.land()
    assert state["M"] == moved[0] and len(state["base_updates"]) == 1
    heads = list(dict.fromkeys(call["head"] for call in seen))
    assert len(heads) == 2 and heads[-1] == state["H"]
    for name in ("m.txt", "out.txt"):
        assert git(lab.bare, "show", f"{state['S']}:{name}")


@pytest.mark.parametrize(
    ("attributes", "expected"),
    [
        ("CHANGELOG.md merge=union\n", True),
        ("/CHANGELOG.md merge=union text\n", True),
        ("* text=auto\nCHANGELOG.md merge=union\nCHANGELOG.md -merge\n", False),
        ("CHANGELOG.md merge=ours\n", False),
        ("docs/CHANGELOG.md merge=union\n", False),
        ("", False),
    ],
)
def test_changelog_union_is_read_from_the_default_branch_attributes(attributes, expected):
    stub = SimpleNamespace(
        repo=SimpleNamespace(default_branch="main"), git=lambda *args: attributes
    )
    assert job_land.Transaction.changelog_union(stub) is expected


@pytest.mark.parametrize(("union", "released"), [(True, True), (False, False)])
def test_a_shared_changelog_counts_only_without_the_union_driver(
    make, monkeypatch, tmp_path, union, released
):
    lab = make(window=60, host=CONCURRENT_HOST)
    lab.accept({"CHANGELOG.md": "- mine\n"})
    other_landing(lab, tmp_path, monkeypatch, {"CHANGELOG.md": "- theirs\n"})
    monkeypatch.setattr(job_land.Transaction, "changelog_union", lambda tx: union)
    seen = watch_ci(monkeypatch, lab)
    land_in_process(lab)
    assert (seen[0]["free"], seen[0]["marker"] is not None) == (released, released)


# --- a base conflict goes back to the same job's fix --------------------------------------------

CONFLICT_HOST = {"land_conflict_fix": {"github.com/sample/project": True}}


def land_once(lab):
    job = lab.put("land")
    return run_job(lab.jobs, load_job_config(lab.root), job.id, job.attempt)


def test_a_base_conflict_reaches_fix_in_the_same_job_without_an_owner_stop(make):
    lab = make(window=30, host=CONFLICT_HOST)
    path = "config~deadbee"
    lab.accept({path: "result\n"})
    main = lab.advance_remote_file(path, "main\n")
    assert land_once(lab) == 0
    job = lab.get()
    assert (job.stage, job.resume_stage, job.wait_reason) == ("fix", "fix", "")
    assert "user_wait" not in [event.get("type") for event in job.events]
    state = lab.land()
    assert (state["base_conflict"]["M"], state["base_conflict"]["paths"]) == (main, [path])
    assert [(r["reason"], r["phase"]) for r in state["returns"]] == [("ci_failed", "base")]
    cleaned_forge(lab)

    lab.scenario(
        [
            {
                "run": [
                    [
                        "git",
                        "merge",
                        "-X",
                        "theirs",
                        "-m",
                        "fix(x): merge main",
                        "-m",
                        "- Resolve the conflict",
                        "origin/main",
                    ]
                ],
                "reply": "Merged main and resolved the conflict.",
            },
            {"reply": f"{CODE_PASS}\nNo findings."},
        ]
    )
    checked = lab.drive(lambda j: len(j.checks) >= 2 and j.stage != "check")
    # Main's own commit "external change" breaks the message rules; the range starts at M.
    assert list(checked.checks[-1]["problems"]) == [] and checked.base == main
    prompt = next(p for p in lab.prompts() if "This is a fix round." in p)
    assert f"moved to {main}" in prompt and path in prompt
    assert f"Merge {main} into this branch with one merge commit" in prompt


def test_a_base_conflict_without_the_key_still_waits_for_the_owner(make):
    lab = make(window=30)
    lab.accept({"config~deadbee": "result\n"})
    lab.advance_remote_file("config~deadbee", "main\n")
    job = lab.park("land_base_moved")
    assert "base_conflict" not in job.land_state and "returns" not in job.land_state
    assert job.resume_stage == "fix"


@pytest.mark.parametrize(
    ("decided", "stage"),
    [
        ({}, "fix"),
        ({"pr": {"number": 17}}, "fix"),
        ({"pr": {"number": 17}, "returns": [{"reason": "ci_failed"}] * 2}, "user_wait"),
        ({"S": "a" * 40}, "user_wait"),
        ({"merge_intent": True}, "user_wait"),
    ],
)
def test_a_base_conflict_returns_to_fix_only_while_the_same_pr_takes_it(
    make, monkeypatch, decided, stage
):
    lab = make(host=CONFLICT_HOST)
    lab.accept()
    job = lab.put("land", land_state={**lab.land(), **decided})

    def stop(self):
        self.save(base_conflict={"M": "b" * 40, "paths": ["a.txt"]})
        raise job_land.LandStop(
            "land_base_moved", "automatic base update conflicts: a.txt", conflict=True
        )

    monkeypatch.setattr(job_land.Transaction, "run", stop)
    ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
    assert job_land.run_land(ctx) == (0 if stage == "fix" else 1)
    stopped = lab.get()
    assert stopped.stage == stage
    assert stopped.wait_reason == ("" if stage == "fix" else "land_base_moved")
    spent = [r["reason"] for r in stopped.land_state.get("returns", ())].count("ci_failed")
    assert spent == len(decided.get("returns", ())) + (stage == "fix")


@pytest.mark.parametrize(("host", "merged"), [(CONFLICT_HOST, True), ({}, False)])
def test_a_committed_union_changelog_merges_cleanly_only_with_the_key(make, host, merged):
    lab = make(window=30, host=host)
    lab.accept({"CHANGELOG.md": "- mine\n"})
    lab.advance_remote_file(".gitattributes", "CHANGELOG.md merge=union\n")
    lab.advance_remote_file("CHANGELOG.md", "- theirs\n")
    if not merged:
        lab.park("land_base_moved")
        return
    lab.finish()
    text = git(lab.bare, "show", f"{lab.land()['S']}:CHANGELOG.md")
    assert sorted(text.splitlines()) == ["- mine", "- theirs"]


@pytest.mark.parametrize(
    ("version", "enabled", "expected"),
    [
        ("git version 2.39.5", True, []),
        ("git version 2.40.0", True, ["--attr-source=M"]),
        ("git version 2.47.3", True, ["--attr-source=M"]),
        ("git version 2.47.3", False, []),
        ("git version 3.0.1 (Apple Git-1)", True, ["--attr-source=M"]),
        ("git version unknown", True, []),
    ],
)
def test_the_attribute_source_needs_the_key_and_git_2_40(version, enabled, expected):
    stub = SimpleNamespace(conflict_fix=lambda: enabled, command=lambda argv: version)
    assert job_land.Transaction.attr_source(stub, "M") == expected


def test_a_busy_repository_lock_returns_the_landing_to_the_queue(make):
    lab = make()
    lab.accept()
    job = lab.put("land")
    ctx = Ctx(lab.jobs, load_job_config(lab.root), job, lab.folder(), lab.tree)
    with (lab.repo / ".git" / "taskwatch-land.lock").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert job_land.run_land(ctx) == 0
    queued = lab.get()
    assert (queued.stage, queued.wait_reason, queued.error) == ("land", "", "")
    assert queued.ended_at > 0 and queued.retry_not_before > time.time()


# --- CI verdicts that are not failures -------------------------------------------------------


RUNNING = run_row(status="in_progress", conclusion=None)
GATE = check_row()
NO_CI = ci()


def test_land_ci_verdict_merges_and_installs_a_repository_without_ci(make):
    lab = make(window=600, warp=True)
    lab.accept()
    lab.edit(ci=[NO_CI], workflows=[])
    lab.finish()
    state = lab.land()
    assert state["ci_green"]["outcome"]["checks"] == []
    assert state["post_merge_ci"]["status"] == "none"
    assert lab.writes() == ["pr create", "pr merge"] and len(lab.hook_calls()) == 1


def test_land_ci_verdict_never_merges_on_an_unreadable_workflow_list(make):
    lab = make(window=600, warp=True)
    lab.accept()
    lab.edit(ci=[NO_CI], workflows=[], errors=["actions/workflows"])
    lab.park("land_interrupted")
    assert lab.writes() == ["pr create"] and lab.hook_calls() == []


def test_land_ci_verdict_waits_for_a_gate_behind_a_running_run(make):
    lab = make(window=600, warp=True)
    lab.accept()
    waiting = ci([RUNNING])
    green = ci([run_row(), push_run()], checks=[GATE])
    merged_waiting = ci([push_run(status="in_progress", conclusion=None)])
    lab.edit(rules=REQUIRED_UNIT, ci=[waiting, waiting, green, green, merged_waiting, green])
    lab.finish()
    assert lab.land()["post_merge_ci"]["status"] == "success"
    assert lab.writes() == ["pr create", "pr merge"] and len(lab.hook_calls()) == 1


def test_land_ci_verdict_stops_before_the_merge_without_a_gate(make):
    lab = make(window=600, warp=True)
    lab.accept()
    lab.edit(rules=REQUIRED_UNIT, ci=[ci([run_row()])])
    job = lab.park("land_ci_failed")
    assert "did not register" in job.error
    assert lab.writes() == ["pr create"]


def test_land_ci_verdict_stops_before_the_install_without_a_gate(make):
    lab = make(window=600, warp=True)
    lab.accept()
    green = ci([run_row()], checks=[GATE])
    lab.edit(rules=REQUIRED_UNIT, ci=[green, green, ci([push_run()])])
    job = lab.park("land_post_merge_failed")
    assert "required check unit did not register" in job.error
    assert lab.writes() == ["pr create", "pr merge"] and lab.hook_calls() == []


def test_land_ci_verdict_merges_a_run_registered_after_100_seconds(make):
    lab = make(window=600, warp=True)
    lab.accept()
    # Reads at 0, 20, 40, 60 and 80 seconds see nothing.
    lab.edit(ci=[NO_CI] * 5 + GREEN)
    lab.finish()
    assert lab.writes() == ["pr create", "pr merge"]


def test_land_ci_verdict_rereads_a_none_before_the_merge(make):
    lab = make(window=600, warp=True, ci_fix_max=0)
    lab.accept()
    failure = {"id": 61, "context": "external", "state": "failure"}
    # Reads at 0 to 120 seconds prove no CI; the read before the merge sees the failure.
    lab.edit(ci=[NO_CI] * 7 + [ci(statuses=[failure])], workflows=[])
    lab.park("land_ci_failed")
    assert lab.land()["ci_green"]["outcome"]["checks"] == []
    assert lab.writes() == ["pr create"]


# --- a required check that is not registered after the merge ---------------------------------


# The pull request head is green with its gate, then the merged commit has no push run.
HEAD_GREEN = ci([run_row()], checks=[GATE])
NO_PUSH = ci([run_row()])
BASE_WITH_GATE = ci(checks=[GATE])


def test_post_merge_required_waits_for_a_late_push_run_and_installs(make):
    lab = make(window=600, warp=True)
    lab.accept()
    late = ci([run_row(), push_run()], checks=[GATE])
    script = [HEAD_GREEN, HEAD_GREEN, NO_PUSH, NO_PUSH, NO_PUSH, late]
    lab.edit(rules=REQUIRED_UNIT, base_ci=BASE_WITH_GATE, ci=script)
    lab.finish()
    assert lab.land()["post_merge_ci"]["status"] == "success"
    assert len(lab.hook_calls()) == 1


@pytest.mark.parametrize(
    "base_ci",
    [BASE_WITH_GATE, ci([push_run(status="in_progress", conclusion=None)])],
    ids=["gate-on-base", "unfinished-base-push"],
)
def test_post_merge_required_never_installs_without_the_push_run(make, base_ci):
    lab = make(window=60, warp=True)
    lab.accept()
    lab.edit(rules=REQUIRED_UNIT, base_ci=base_ci, ci=[HEAD_GREEN, HEAD_GREEN, NO_PUSH])
    job = lab.park("land_post_merge_failed")
    assert "required check unit did not register" in job.error
    assert lab.hook_calls() == []
    # The base run that finishes without the check does not release a resumed window.
    lab.edit(base_ci=ci())
    lab.resume()
    lab.park("land_post_merge_failed")
    assert lab.hook_calls() == []


FAILED_GATE = ci([run_row()], checks=[check_row(conclusion="failure")])
PENDING_GATE = ci([run_row()], statuses=[{"id": 61, "context": "unit", "state": "pending"}])


@pytest.mark.parametrize(
    "merged",
    [
        [NO_PUSH, NO_PUSH, NO_PUSH, FAILED_GATE],
        [NO_PUSH, NO_PUSH, NO_PUSH, PENDING_GATE],
        [NO_PUSH, NO_PUSH, NO_PUSH, HEAD_GREEN],
        [FAILED_GATE],
        [PENDING_GATE],
    ],
    ids=["late-failure", "late-pending", "late-success", "failure", "pending"],
)
def test_post_merge_required_reported_without_a_push_run_never_installs(make, merged):
    lab = make(window=60, warp=True)
    lab.accept()
    script = [HEAD_GREEN, HEAD_GREEN, *merged]
    lab.edit(rules=REQUIRED_UNIT, base_ci=BASE_WITH_GATE, ci=script)
    job = lab.park("land_post_merge_failed")
    assert "registered no push run" in job.error and "unit" in job.error
    assert lab.hook_calls() == []


def test_post_merge_required_of_pull_requests_only_records_none_and_installs(make):
    lab = make(window=600, warp=True)
    lab.accept()
    lab.edit(rules=REQUIRED_UNIT, ci=[HEAD_GREEN, HEAD_GREEN, NO_PUSH])
    lab.finish()
    assert lab.land()["post_merge_ci"]["status"] == "none"
    assert len(lab.hook_calls()) == 1


def test_post_merge_required_does_not_install_when_the_base_is_unreadable(make):
    lab = make(window=600, warp=True)
    lab.accept()
    base = git(lab.bare, "rev-parse", "refs/heads/main")
    errors = [f"commits/{base}/statuses"]
    lab.edit(rules=REQUIRED_UNIT, errors=errors, ci=[HEAD_GREEN, HEAD_GREEN, NO_PUSH])
    lab.park("land_interrupted")
    assert lab.writes() == ["pr create", "pr merge"] and lab.hook_calls() == []


def test_post_merge_required_with_install_disabled_is_unchanged(make):
    lab = make(window=600, warp=True, install=None)
    lab.accept()
    script = [HEAD_GREEN, HEAD_GREEN, NO_PUSH]
    lab.edit(rules=REQUIRED_UNIT, base_ci=BASE_WITH_GATE, ci=script)
    lab.finish()
    assert lab.land()["verified"]["post_merge_ci"] == "none"


# --- published commit text -------------------------------------------------------------------


@pytest.mark.parametrize("end", ["\n\n\n", "\n", ""], ids=["blank-lines", "newline", "none"])
def test_trailing_blank_lines_of_the_commit_body_are_dropped(end):
    assert job_text.squash_message("feat: x", "- a\n- b" + end) == "feat: x\n\n- a\n- b\n"


def test_trailing_blank_lines_never_reach_a_base_update_commit(make):
    lab = make()
    lab.accept(commit="- Preserve the complete result\n\n\n")
    lab.advance_remote()
    lab.finish()
    head = lab.land()["H"]
    raw = subprocess.run(
        ["git", "cat-file", "commit", head], cwd=lab.repo, capture_output=True, check=True
    ).stdout
    assert raw.endswith(b"- Preserve the complete result\n")
