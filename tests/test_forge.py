"""Exercise the GitHub boundary against an executable, offline forge model."""

import json
import os
import signal
import subprocess
import sys

import pytest

from taskwatch.forge import ForgeError, GitHub, Mismatch, Pending, Uncertain, Unsupported
from tests.git_fixture import git, make_repo

HOST = "forge.invalid"
IDENTITY = f"{HOST}/sample/project"
API = "repos/sample/project"
OTHER_SHA = "e" * 40
SQUASH_SHA = "f" * 40

FAKE_GH = r"""
import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

state_file = Path(os.environ["FORGE_FIXTURE"])
state = json.loads(state_file.read_text())
args = sys.argv[1:]


def fail():
    sys.exit(73)


def option(name):
    if args.count(name) != 1:
        fail()
    return args[args.index(name) + 1]


def save():
    state_file.write_text(json.dumps(state))


def hang():
    # Tells the test that the write is saved, so it can time this call out.
    state_file.with_name("saved").touch()
    time.sleep(10)


def emit(value):
    print(json.dumps(value))


if args[:2] == ["auth", "status"]:
    if option("--hostname") != "forge.invalid" or not state.get("authenticated", True):
        fail()
    sys.exit(0)

if args[:1] == ["api"]:
    endpoint = args[args.index("--method") + 2]
    if (option("--hostname") != "forge.invalid"
            or option("--method") != (
                "POST" if endpoint == "graphql" or endpoint.endswith("/replies") else "GET")):
        fail()
    if endpoint in state.get("raw", {}):
        print(state["raw"][endpoint])
        sys.exit(0)
    if endpoint in state.get("errors", []):
        fail()
    if endpoint == "user":
        emit(state.get("viewer", {"login": "fixture-owner"}))
        sys.exit(0)
    if endpoint == "repos/sample/project/pulls/17/comments/1/replies":
        fields = dict(args[index + 1].split("=", 1)
                      for index, arg in enumerate(args) if arg == "-f")
        body = fields["body"]
        state.setdefault("reply_posts", []).append(body)
        state.setdefault("comment_pages", [[]])[-1].append({
            "id": 91, "in_reply_to_id": 1, "body": body,
            "user": {"login": "fixture-owner"},
        })
        save()
        if state.get("reply_timeout"):
            hang()
        if state.get("reply_lost_ack"):
            fail()
        emit({"id": 91})
        sys.exit(0)
    if endpoint == "graphql":
        fields = dict(args[index + 1].split("=", 1)
                      for index, arg in enumerate(args) if arg == "-f")
        if "reviewThreads(" in fields.get("query", ""):
            if fields.get("owner") != "sample" or fields.get("name") != "project":
                fail()
            if "pullRequest(number:17)" not in fields["query"]:
                fail()
            if "comments(first:100)" not in fields["query"]:
                fail()
            emit(state["thread_pages"][int(fields.get("cursor", "0"))])
            sys.exit(0)
        if (fields.get("owner") != "sample" or fields.get("name") != "project"
                or fields.get("ref") != "refs/heads/main"):
            fail()
        value = state.get("graphql", {"data": {"repository": {
            "nameWithOwner": "sample/project", "ref": {
                "name": "main",
                "branchProtectionRule": state.get("classic_rule", {"id": "RULE_example"}),
            },
        }}})
        emit(value)
        sys.exit(0)
    parsed = urlsplit(endpoint)
    path = parsed.path
    parts = path.split("/")
    if len(parts) >= 3 and parts[0] == "repos":
        path = "/".join([parts[0], parts[1].lower(), parts[2].lower(), *parts[3:]])
    query = parse_qs(parsed.query)
    paged = False
    if path == "repos/sample/project":
        value = state["repository"]
    elif path == "repos/sample/project/rules/branches/main":
        value, paged = state["rules"], True
    elif path == "repos/sample/project/branches/main":
        value = state["branch"]
    elif path == "repos/sample/project/branches/main/protection":
        value = state["protection"]
    elif path == "repos/sample/project/pulls":
        if query != {"state": ["all"], "per_page": ["100"],
                     "head": ["sample:topic"], "base": ["main"]}:
            fail()
        value, paged = state["pull_pages"], True
    elif path == "repos/sample/project/pulls/17/comments":
        if query != {"per_page": ["100"]}:
            fail()
        value, paged = state.get("comment_pages", [[]]), True
    elif path.startswith("repos/sample/project/pulls/"):
        value = state["pulls"][path.rsplit("/", 1)[1]]
    elif path == "repos/sample/project/commits/" + state["head"] + "/check-runs":
        if query != {"filter": ["all"], "per_page": ["100"]}:
            fail()
        value = [{"check_runs": page} for page in state["checks"]]
        paged = True
    elif path == "repos/sample/project/commits/" + state["head"] + "/statuses":
        value, paged = state["statuses"], True
    elif path == "repos/sample/project/actions/workflows":
        found = state.get("workflows", [{"id": 1, "name": "CI", "state": "active"}])
        value, paged = [{"total_count": len(found), "workflows": found}], True
    elif path == "repos/sample/project/commits/" + "e" * 40 + "/check-runs":
        value, paged = [{"check_runs": state.get("base_checks", [])}], True
    elif path == "repos/sample/project/commits/" + "e" * 40 + "/statuses":
        value, paged = [state.get("base_statuses", [])], True
    elif path == "repos/sample/project/actions/runs":
        if query != {"head_sha": [state["head"]], "per_page": ["100"]}:
            fail()
        value = [{"workflow_runs": page} for page in state["runs"]]
        paged = True
    elif path.endswith("/jobs"):
        value = [{"jobs": page} for page in state.get("jobs", [[]])]
        paged = True
    elif path.startswith("repos/sample/project/actions/runs/"):
        value = state["run_details"][path.rsplit("/", 1)[1]]
    else:
        fail()
    if paged:
        for page in (value if "--paginate" in args else value[:1]):
            emit(page)
    else:
        emit(value)
    sys.exit(0)

if option("--repo") != "forge.invalid/sample/project":
    fail()
if args[:2] == ["pr", "create"]:
    if option("--head") != "topic" or option("--base") != "main":
        fail()
    body = Path(option("--body-file")).read_bytes()
    state["created_body"] = body.hex()
    state["created_draft"] = "--draft" in args
    pr = state["new_pull"]
    pr["title"] = option("--title")
    pr["body"] = body.decode("utf-8")
    pr["draft"] = state["created_draft"]
    state["pulls"][str(pr["number"])] = pr
    state["pull_pages"] = [[pr]]
    save()
    if state.get("create_timeout"):
        hang()
    if state.get("create_lost_ack"):
        fail()
    print(pr["html_url"])
elif args[:2] == ["pr", "ready"]:
    pr = state["pulls"][args[2]]
    state["ready_calls"] = state.get("ready_calls", 0) + 1
    if state.get("ready_observed", True):
        pr["draft"] = False
    save()
    if state.get("ready_lost_ack"):
        fail()
elif args[:2] == ["pr", "edit"]:
    pr = state["pulls"][args[2]]
    body = Path(option("--body-file")).read_bytes()
    state["edited_body"] = body.hex()
    state["edited_title"] = option("--title")
    if state.get("edit_observed", True):
        pr.update(title=option("--title"), body=body.decode("utf-8"))
    if state.get("edit_head"):
        pr["head"]["sha"] = state["edit_head"]
    if state.get("edit_body") is not None:
        pr["body"] = state["edit_body"]
    save()
    if state.get("edit_timeout"):
        hang()
    if state.get("edit_lost_ack"):
        fail()
elif args[:2] == ["pr", "merge"]:
    methods = {"--squash", "--merge"} & set(args)
    if len(methods) != 1 or option("--match-head-commit") != state["head"]:
        fail()
    if state["pulls"][args[2]].get("draft"):
        fail()
    pr = state["pulls"][args[2]]
    state["merged_body"] = Path(option("--body-file")).read_bytes().hex()
    state["merged_subject"] = option("--subject")
    state["merged_method"] = methods.pop()[2:]
    if state.get("merge_observed", True):
        pr.update(state="closed", merged=True, merge_commit_sha=state["squash"])
    save()
    if state.get("merge_timeout"):
        hang()
    if state.get("merge_lost_ack"):
        fail()
elif args[:2] == ["run", "rerun"]:
    if "--failed" not in args:
        fail()
    state.setdefault("reruns", []).append(int(args[2]))
    save()
else:
    fail()
"""


def pull(head, number=17, **updates):
    value = {
        "number": number,
        "html_url": f"https://{HOST}/sample/project/pull/{number}",
        "state": "open",
        "merged": False,
        "head": {"sha": head, "ref": "topic", "repo": {"full_name": "sample/project"}},
        "base": {"sha": OTHER_SHA, "ref": "main", "repo": {"full_name": "sample/project"}},
        "title": "fix: deterministic landing",
        "body": "Evidence.\n",
        "merge_commit_sha": None,
        "mergeable_state": "clean",
        "auto_merge": None,
        "draft": False,
    }
    value.update(updates)
    return value


def check(head, *, id=31, name="unit", conclusion="success", status="completed", app=7):
    return {
        "id": id,
        "name": name,
        "head_sha": head,
        "status": status,
        "conclusion": conclusion,
        "app": {"id": app, "slug": "ci-app"},
        "check_suite": {"id": 41},
    }


def run(head, *, id=51, attempt=1, conclusion="success", status="completed"):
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
        "pull_requests": [{"number": 17}],
        "event": "pull_request",
        "head_branch": "topic",
    }


class ForgeFixture:
    def __init__(self, root):
        self.target = make_repo(root)
        self.head = git(self.target, "rev-parse", "HEAD")
        git(self.target, "branch", "topic")
        git(self.target, "remote", "add", "origin", f"https://{HOST}/sample/project.git")
        git(self.target, "update-ref", "refs/remotes/origin/main", self.head)
        git(self.target, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.state_file = root / "forge-state.json"
        self.data = {
            "head": self.head,
            "squash": SQUASH_SHA,
            "repository": {
                "full_name": "sample/project",
                "default_branch": "main",
                "allow_squash_merge": True,
                "allow_merge_commit": True,
            },
            "branch": {"name": "main", "protected": False},
            "rules": [[]],
            "protection": {"required_status_checks": {"checks": [], "contexts": []}},
            "pulls": {"17": pull(self.head)},
            "pull_pages": [[pull(self.head)]],
            "new_pull": pull(self.head),
            "checks": [[check(self.head)]],
            "statuses": [[]],
            "runs": [[run(self.head)]],
            "run_details": {"51": run(self.head, conclusion="failure")},
        }
        bin_dir = root / "bin"
        bin_dir.mkdir()
        executable = bin_dir / "gh"
        executable.write_text(f"#!{sys.executable}\n" + FAKE_GH, encoding="utf-8")
        executable.chmod(0o700)
        self.env = {
            **os.environ,
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "FORGE_FIXTURE": str(self.state_file),
            "GH_HOST": HOST,
        }
        self.client = GitHub(self.target, self.env, authenticated_hosts=(HOST,))
        self.save()
        self.repo = self.client.inspect_repository()

    def save(self):
        self.state_file.write_text(json.dumps(self.data), encoding="utf-8")

    def observed(self):
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def ci(self):
        self.save()
        return self.client.inspect_ci(self.repo, 17, self.head)

    def body_file(self):
        path = self.target.parent / "body.txt"
        path.write_bytes("Why this change.\n\nUnicode: \u2603\n".encode())
        return path


@pytest.fixture
def forge(tmp_path):
    return ForgeFixture(tmp_path)


def time_out_after_save(forge, monkeypatch):
    """Expire a hanging write only once the fake has saved it, however slow the host is."""
    saved = forge.state_file.with_name("saved")

    class Popen(subprocess.Popen):
        def communicate(self, input=None, timeout=None):
            if timeout is None:
                return super().communicate(input)
            while True:
                try:
                    return super().communicate(input, timeout=0.05)
                except subprocess.TimeoutExpired:
                    if saved.exists():
                        saved.unlink()
                        raise

    monkeypatch.setattr(subprocess, "Popen", Popen)


def test_observed_success_preserves_exact_repository_pr_head_and_run(forge):
    assert forge.repo.identity == IDENTITY
    assert forge.repo.default_branch == "main"
    assert forge.repo.squash_supported is True
    assert forge.repo.queue_required is False
    (pr,) = forge.client.find_pull_requests(forge.repo, "topic", "main", forge.head)
    assert (pr.number, pr.head_sha, pr.base_sha, pr.state) == (17, forge.head, OTHER_SHA, "OPEN")
    ci = forge.ci()
    assert ci.state == "success"
    assert ci.head_sha == forge.head
    assert [(e.kind, e.id, e.head_sha) for e in ci.evidence] == [
        ("check", 31, forge.head),
        ("run", 51, forge.head),
    ]
    workflow = ci.evidence[1]
    assert (workflow.workflow, workflow.attempt) == (".github/workflows/ci.yml", 1)


@pytest.mark.parametrize("merged", [False, True])
def test_lookup_includes_closed_and_merged_pull_requests(forge, merged):
    pr = pull(
        forge.head, state="closed", merged=merged, merge_commit_sha=SQUASH_SHA if merged else None
    )
    forge.data["pulls"]["17"] = pr
    forge.data["pull_pages"] = [[], [pr]]
    forge.save()
    (found,) = forge.client.find_pull_requests(forge.repo, "topic", "main", forge.head)
    assert found.state == ("MERGED" if merged else "CLOSED")


def test_lookup_rejects_duplicates_across_pages(forge):
    second = pull(forge.head, number=18)
    forge.data["pulls"]["18"] = second
    forge.data["pull_pages"].append([second])
    forge.save()
    with pytest.raises(Mismatch):
        forge.client.find_pull_requests(forge.repo, "topic", "main", forge.head)


def test_lookup_returns_empty_without_inventing_a_pull_request(forge):
    forge.data["pull_pages"] = [[]]
    forge.save()
    assert forge.client.find_pull_requests(forge.repo, "topic", "main", forge.head) == ()


def test_create_consumes_body_bytes_and_observes_created_identity(forge):
    forge.data["pulls"] = {}
    forge.data["pull_pages"] = [[]]
    forge.save()
    body = forge.body_file()
    pr = forge.client.create_pull_request(forge.repo, "topic", forge.head, "fix: exact body", body)
    assert (pr.number, pr.head_sha, pr.title) == (17, forge.head, "fix: exact body")
    assert pr.body.encode() == body.read_bytes()
    assert bytes.fromhex(forge.observed()["created_body"]) == body.read_bytes()


def test_merge_consumes_body_and_requires_observed_squash_sha(forge):
    body = forge.body_file()
    assert (
        forge.client.merge_pull_request(
            forge.repo,
            17,
            forge.head,
            "fix: deterministic landing (#17)",
            body,
            method="squash",
        )
        is None
    )
    state = forge.observed()
    assert bytes.fromhex(state["merged_body"]) == body.read_bytes()
    assert state["merged_subject"] == "fix: deterministic landing (#17)"
    assert state["merged_method"] == "squash"
    merged = forge.client.observe_merge(forge.repo, 17, forge.head)
    assert (merged.number, merged.head_sha, merged.merge_sha) == (17, forge.head, SQUASH_SHA)
    assert merged.merge_sha != merged.head_sha


def test_merge_method_commit_passes_the_requested_flag(forge):
    forge.client.merge_pull_request(
        forge.repo,
        17,
        forge.head,
        "fix: deterministic landing (#17)",
        forge.body_file(),
        method="merge",
    )
    assert forge.observed()["merged_method"] == "merge"


def test_create_draft_and_mark_ready_before_merge(forge):
    forge.data["pulls"] = {}
    forge.data["pull_pages"] = [[]]
    forge.save()
    pr = forge.client.create_pull_request(
        forge.repo, "topic", forge.head, "fix: draft", forge.body_file(), draft=True
    )
    assert pr.draft is True and forge.observed()["created_draft"] is True
    ready = forge.client.ready_pull_request(forge.repo, pr.number, forge.head)
    assert ready.draft is False
    forge.client.merge_pull_request(
        forge.repo, pr.number, forge.head, "fix: draft (#17)", forge.body_file()
    )
    assert forge.observed()["merged_subject"] == "fix: draft (#17)"


def test_ready_needs_an_open_draft(forge):
    with pytest.raises(Mismatch):
        forge.client.ready_pull_request(forge.repo, 17, forge.head)


def test_successful_merge_command_is_not_observed_merge_proof(forge):
    forge.data["merge_observed"] = False
    forge.save()
    forge.client.merge_pull_request(
        forge.repo, 17, forge.head, "fix: guarded (#17)", forge.body_file()
    )
    with pytest.raises(Pending):
        forge.client.observe_merge(forge.repo, 17, forge.head)


def test_closed_without_merge_is_not_merge_proof(forge):
    forge.data["pulls"]["17"]["state"] = "closed"
    forge.save()
    with pytest.raises(Mismatch):
        forge.client.observe_merge(forge.repo, 17, forge.head)


@pytest.mark.parametrize("operation", ["create", "merge"])
def test_lost_write_acknowledgement_requires_reconciliation(forge, operation):
    forge.data[f"{operation}_lost_ack"] = True
    forge.save()
    body = forge.body_file()
    with pytest.raises(Uncertain):
        if operation == "create":
            forge.client.create_pull_request(forge.repo, "topic", forge.head, "fix: body", body)
        else:
            forge.client.merge_pull_request(forge.repo, 17, forge.head, "fix: body (#17)", body)
    if operation == "create":
        (pr,) = forge.client.find_pull_requests(forge.repo, "topic", "main", forge.head)
        assert (pr.number, pr.head_sha, pr.state) == (17, forge.head, "OPEN")
    else:
        assert forge.client.observe_merge(forge.repo, 17, forge.head).merge_sha == SQUASH_SHA


@pytest.mark.parametrize("field", ["head", "head_repo", "base_repo", "base", "number", "url"])
def test_read_rejects_pull_request_identity_mismatch(forge, field):
    pr = forge.data["pulls"]["17"]
    if field == "head":
        pr["head"]["sha"] = OTHER_SHA
    elif field in {"head_repo", "base_repo"}:
        pr[field.split("_")[0]]["repo"]["full_name"] = "other/project"
    elif field == "base":
        pr["base"]["ref"] = "other"
    elif field == "number":
        pr["number"] = 18
    else:
        pr["html_url"] = f"https://{HOST}/other/project/pull/17"
    forge.save()
    with pytest.raises(Mismatch):
        forge.client.read_pull_request(forge.repo, 17, forge.head)


@pytest.mark.parametrize("kind", ["empty", "checks_only", "statuses_only"])
def test_ci_requires_at_least_one_successful_workflow(forge, kind):
    forge.data["runs"] = [[]]
    if kind != "checks_only":
        forge.data["checks"] = [[]]
    if kind == "statuses_only":
        forge.data["statuses"] = [[{"id": 61, "context": "external", "state": "success"}]]
    assert forge.ci().state == "missing"


@pytest.mark.parametrize("kind", ["check", "run"])
@pytest.mark.parametrize(
    ("status", "conclusion", "expected"),
    [
        ("completed", "cancelled", "failed"),
        ("completed", "timed_out", "failed"),
        ("completed", "action_required", "failed"),
        ("completed", "stale", "failed"),
        ("completed", "startup_failure", "failed"),
        ("completed", "failure", "failed"),
        ("completed", None, "failed"),
        ("in_progress", None, "pending"),
        ("queued", None, "pending"),
        ("requested", None, "pending"),
    ],
)
def test_failing_or_pending_registered_evidence_cannot_be_green(
    forge,
    kind,
    status,
    conclusion,
    expected,
):
    row = forge.data["checks" if kind == "check" else "runs"][0][0]
    row.update(status=status, conclusion=conclusion)
    assert forge.ci().state == expected


@pytest.mark.parametrize("kind", ["check", "run"])
@pytest.mark.parametrize("conclusion", ["neutral", "skipped"])
def test_neutral_and_skipped_conclusions_pass_like_github(forge, kind, conclusion):
    row = forge.data["checks" if kind == "check" else "runs"][0][0]
    row.update(conclusion=conclusion)
    # A passing conclusion is not a successful run: keep one so green can be proven.
    forge.data["runs"].append([run(forge.head, id=52)])
    ci = forge.ci()
    assert ci.state == "success"
    observed = next(e for e in ci.evidence if e.id == (31 if kind == "check" else 51))
    assert observed.conclusion == conclusion


@pytest.mark.parametrize("conclusion", ["neutral", "skipped"])
def test_passing_conclusions_without_a_successful_run_are_not_green(forge, conclusion):
    forge.data["checks"] = [[check(forge.head, conclusion=conclusion)]]
    forge.data["runs"] = [[run(forge.head, conclusion=conclusion)]]
    assert forge.ci().state == "missing"


@pytest.mark.parametrize("state", ["neutral", "skipped"])
def test_status_contexts_pass_only_on_success(forge, state):
    forge.data["statuses"] = [[{"id": 61, "context": "external", "state": state}]]
    assert forge.ci().state == "failed"


def test_optional_workflow_failure_blocks_even_with_required_check_success(forge):
    forge.data["branch"]["protected"] = True
    forge.data["protection"]["required_status_checks"]["contexts"] = ["unit"]
    optional = run(forge.head, id=52, conclusion="failure")
    optional.update(name="Optional audit", path=".github/workflows/audit.yml")
    forge.data["runs"].append([optional])
    ci = forge.ci()
    assert ci.state == "failed"
    assert next(e for e in ci.evidence if e.id == 31).required is True
    assert next(e for e in ci.evidence if e.id == 52).conclusion == "failure"
    assert next(e for e in ci.evidence if e.id == 52).required is False


@pytest.mark.parametrize("source", ["protection", "ruleset"])
def test_required_contexts_cannot_disappear(forge, source):
    if source == "protection":
        forge.data["branch"]["protected"] = True
        forge.data["protection"]["required_status_checks"]["contexts"] = ["security"]
    else:
        forge.data["rules"] = [
            [
                {
                    "type": "required_status_checks",
                    "parameters": {
                        "required_status_checks": [{"context": "security", "integration_id": 7}],
                    },
                }
            ]
        ]
    ci = forge.ci()
    assert ci.state == "missing"
    (missing,) = (e for e in ci.evidence if e.kind == "missing")
    assert (missing.name, missing.required, missing.head_sha) == ("security", True, forge.head)


def test_required_app_context_is_not_satisfied_by_another_app(forge):
    forge.data["branch"]["protected"] = True
    forge.data["protection"]["required_status_checks"]["checks"] = [
        {"context": "unit", "app_id": 8},
    ]
    ci = forge.ci()
    assert ci.state == "missing"
    assert next(e for e in ci.evidence if e.kind == "missing").app_id == 8


@pytest.mark.parametrize("kind", ["merge_queue", "required_workflows", "workflows"])
def test_unresolvable_required_rules_are_not_treated_as_green(forge, kind):
    forge.data["rules"] = [[{"type": kind}]]
    with pytest.raises(Unsupported):
        forge.ci()


def test_latest_check_status_and_run_attempts_win_across_pages(forge):
    forge.data["checks"] = [
        [check(forge.head, id=30, conclusion="failure")],
        [check(forge.head)],
    ]
    forge.data["statuses"] = [
        [{"id": 60, "context": "external", "state": "failure"}],
        [{"id": 61, "context": "external", "state": "success"}],
    ]
    forge.data["runs"] = [
        [run(forge.head, attempt=1, conclusion="failure")],
        [run(forge.head, attempt=2)],
    ]
    forge.data["jobs"] = [
        [
            {
                "run_id": 51,
                "run_attempt": attempt,
                "head_sha": forge.head,
                "check_run_url": f"https://{HOST}/api/v3/{API}/check-runs/{check_id}",
            }
            for check_id, attempt in [(30, 1), (31, 2)]
        ]
    ]
    ci = forge.ci()
    assert ci.state == "success"
    assert [(e.kind, e.id, e.attempt) for e in ci.evidence] == [
        ("check", 31, 2),
        ("status", 61, None),
        ("run", 51, 2),
    ]


@pytest.mark.parametrize("field", ["check_head", "run_head", "run_repo", "run_pr"])
def test_ci_rejects_foreign_head_repository_or_pr(forge, field):
    if field == "check_head":
        forge.data["checks"][0][0]["head_sha"] = OTHER_SHA
    elif field == "run_head":
        forge.data["runs"][0][0]["head_sha"] = OTHER_SHA
    elif field == "run_repo":
        forge.data["runs"][0][0]["repository"]["full_name"] = "other/project"
    else:
        forge.data["runs"][0][0]["pull_requests"] = [{"number": 18}]
    with pytest.raises(Mismatch):
        forge.ci()


def test_rerun_uses_observed_failed_run(forge):
    forge.client.rerun_failed_run(forge.repo, 51, forge.head)
    assert forge.observed()["reruns"] == [51]


def failed_job(head, steps, *, run_id=51, conclusion="failure"):
    return {
        "id": 71,
        "run_id": run_id,
        "head_sha": head,
        "conclusion": conclusion,
        "name": "unit",
        "html_url": "https://github.com/sample/project/actions/runs/51/job/71",
        "steps": [{"name": name, "conclusion": result} for name, result in steps],
    }


@pytest.mark.parametrize(
    ("steps", "runner"),
    [
        ([("Set up job", "failure")], True),
        ([("Set up job", "success"), ("Complete job", "failure")], True),
        ([("Set up job", "success"), ("Run tests", "failure"), ("Complete job", "success")], False),
        ([("Run tests", "failure"), ("Complete job", "failure")], False),
        ([], True),
    ],
)
def test_a_failed_run_is_a_runner_failure_only_without_a_failed_workflow_step(forge, steps, runner):
    forge.data["jobs"] = [[failed_job(forge.head, steps)]]
    forge.save()
    assert forge.client.runner_failure(forge.repo, 51, forge.head) is runner


def test_a_failed_workflow_step_in_any_job_is_no_runner_failure(forge):
    lost = failed_job(forge.head, [("Set up job", "failure")])
    broken = {**failed_job(forge.head, [("Run tests", "failure")]), "id": 72}
    forge.data["jobs"] = [[lost], [broken]]
    forge.save()
    assert forge.client.runner_failure(forge.repo, 51, forge.head) is False


@pytest.mark.parametrize("field", ["id", "head", "repo", "success", "pending", "cancelled"])
def test_rerun_refuses_wrong_or_nonfailed_run_without_writing(forge, field):
    row = forge.data["run_details"]["51"]
    if field == "id":
        row["id"] = 52
    elif field == "head":
        row["head_sha"] = OTHER_SHA
    elif field == "repo":
        row["repository"]["full_name"] = "other/project"
    elif field == "pending":
        row.update(status="in_progress", conclusion=None)
    else:
        row["conclusion"] = field
    forge.save()
    with pytest.raises(Mismatch):
        forge.client.rerun_failed_run(forge.repo, 51, forge.head)
    assert "reruns" not in forge.observed()


@pytest.mark.parametrize("raw", ["not-json", "null", "[]", '{"number": null}'])
def test_malformed_or_null_pull_response_is_a_typed_error(forge, raw):
    forge.data["raw"] = {f"{API}/pulls/17": raw}
    forge.save()
    with pytest.raises(ForgeError):
        forge.client.read_pull_request(forge.repo, 17, forge.head)


@pytest.mark.parametrize("raw", ["null", "[]", "[null]", '[{"check_runs": null}]'])
def test_malformed_or_missing_paginated_evidence_is_not_green(forge, raw):
    endpoint = f"{API}/commits/{forge.head}/check-runs?filter=all&per_page=100"
    forge.data["raw"] = {endpoint: raw}
    with pytest.raises(ForgeError):
        forge.ci()


@pytest.mark.parametrize(
    "origin",
    [
        f"https://{HOST}/sample/project.git",
        f"git@{HOST}:sample/project.git",
        f"ssh://git@{HOST}/sample/project.git",
    ],
)
def test_supported_origin_schemes_require_explicit_enterprise_allowlist(forge, origin):
    git(forge.target, "remote", "set-url", "origin", origin)
    assert forge.client.inspect_repository().identity == IDENTITY
    without_allowlist = GitHub(forge.target, forge.env)
    with pytest.raises(Unsupported):
        without_allowlist.inspect_repository()


@pytest.mark.parametrize(
    "origin",
    [
        "file:///sample/project.git",
        "../project.git",
        "git://forge.invalid/sample/project.git",
        "https://token@forge.invalid/sample/project.git",
        "ssh://user@forge.invalid/sample/project.git",
        "https://forge.invalid:8443/sample/project",
        "https://forge.invalid/sample/project?token=synthetic",
        "alias:sample/project.git",
    ],
)
def test_ambiguous_or_credential_bearing_origins_are_unsupported(forge, origin):
    git(forge.target, "remote", "set-url", "origin", origin)
    with pytest.raises(Unsupported):
        forge.client.inspect_repository()


def test_enterprise_allowlist_does_not_replace_authentication(forge):
    forge.data["authenticated"] = False
    forge.save()
    with pytest.raises(ForgeError):
        forge.client.inspect_repository()


def test_repository_response_must_match_origin(forge):
    forge.data["repository"]["full_name"] = "other/project"
    forge.save()
    with pytest.raises(Mismatch):
        forge.client.inspect_repository()


@pytest.mark.parametrize("source", ["protection", "ruleset"])
def test_successful_required_context_is_matched_by_name_and_app(forge, source):
    if source == "protection":
        forge.data["branch"]["protected"] = True
        forge.data["protection"]["required_status_checks"]["checks"] = [
            {"context": "unit", "app_id": 7},
        ]
    else:
        forge.data["rules"] = [
            [
                {
                    "type": "required_status_checks",
                    "parameters": {
                        "required_status_checks": [{"context": "unit", "integration_id": 7}],
                    },
                }
            ]
        ]
    ci = forge.ci()
    assert ci.state == "success"
    check_evidence = next(e for e in ci.evidence if e.kind == "check" and e.id == 31)
    workflow = next(e for e in ci.evidence if e.kind == "run" and e.id == 51)
    assert (check_evidence.name, check_evidence.app_id, check_evidence.required) == (
        "unit",
        7,
        True,
    )
    assert workflow.required is True


def test_required_legacy_status_can_satisfy_protection(forge):
    forge.data["branch"]["protected"] = True
    forge.data["protection"]["required_status_checks"]["contexts"] = ["external"]
    forge.data["statuses"] = [[{"id": 61, "context": "external", "state": "success"}]]
    ci = forge.ci()
    assert ci.state == "success"
    status = next(e for e in ci.evidence if e.kind == "status" and e.id == 61)
    assert (status.name, status.required) == ("external", True)


@pytest.mark.parametrize(
    "endpoint",
    [
        f"{API}/branches/main/protection",
        f"{API}/rules/branches/main",
    ],
)
def test_unavailable_protection_evidence_is_not_treated_as_unprotected(forge, endpoint):
    forge.data["branch"]["protected"] = True
    forge.data["errors"] = [endpoint]
    with pytest.raises(ForgeError):
        forge.ci()


def test_latest_failed_attempt_is_not_hidden_by_earlier_success(forge):
    forge.data["runs"] = [
        [run(forge.head, attempt=2, conclusion="failure")],
        [run(forge.head, attempt=1)],
    ]
    ci = forge.ci()
    assert ci.state == "failed"
    (workflow,) = (e for e in ci.evidence if e.kind == "run")
    assert (workflow.id, workflow.attempt, workflow.conclusion) == (51, 2, "failure")


@pytest.mark.parametrize("capability", ["squash", "merge", "queue"])
def test_unsupported_repository_cannot_merge(forge, capability):
    if capability == "queue":
        forge.data["rules"] = [[{"type": "merge_queue"}]]
        method = "squash"
    else:
        key = "allow_squash_merge" if capability == "squash" else "allow_merge_commit"
        forge.data["repository"][key] = False
        method = capability
    forge.save()
    repo = forge.client.inspect_repository()
    body = forge.body_file()
    with pytest.raises(Unsupported):
        forge.client.merge_pull_request(
            repo, 17, forge.head, "fix: body (#17)", body, method=method
        )
    state = forge.observed()
    assert "merged_body" not in state
    if capability == "queue":
        with pytest.raises(Unsupported):
            forge.client.create_pull_request(repo, "topic", forge.head, "fix: body", body)
        assert "created_body" not in state


def test_ambiguous_duplicate_checks_do_not_discard_failure(forge):
    forge.data["checks"] = [
        [
            check(forge.head, id=30, conclusion="failure"),
            check(forge.head),
        ]
    ]
    assert forge.ci().state == "failed"


@pytest.mark.parametrize("event", ["workflow_dispatch", "schedule"])
def test_unassociated_non_ci_run_cannot_supply_success(forge, event):
    row = forge.data["runs"][0][0]
    row.update(pull_requests=[], event=event, head_branch="topic")
    assert forge.ci().state == "missing"


@pytest.mark.parametrize(
    "origin",
    [
        "https://for\ng e.invalid/sample/project",
        "https://for\nge.invalid/sample/project",
        " https://forge.invalid/sample/project",
        "https://forge.invalid/sample/project\t",
    ],
)
def test_raw_origin_normalization_is_rejected(origin):
    from taskwatch.forge import parse_origin

    with pytest.raises(Unsupported):
        parse_origin(origin, (HOST,))


@pytest.mark.parametrize("branch, expected", [("topic", "success"), ("other", "missing")])
def test_push_ci_requires_publication_branch(forge, branch, expected):
    forge.data["runs"][0][0].update(pull_requests=[], event="push", head_branch=branch)
    assert forge.ci().state == expected


def test_pr_event_requires_explicit_pr_association(forge):
    forge.data["runs"][0][0]["pull_requests"] = []
    with pytest.raises(Mismatch):
        forge.ci()


def test_merged_ci_counts_only_default_branch_push_runs(forge):
    merge = SQUASH_SHA
    forge.data["head"] = merge
    push = run(merge, id=61)
    push.update(pull_requests=[], event="push", head_branch="main")
    topic = {**push, "id": 62, "head_branch": "topic"}
    forge.data["runs"] = [[run(merge, id=63), push, topic]]
    forge.data["checks"] = [[]]
    forge.save()
    observed = forge.client.inspect_merged_ci(forge.repo, merge)
    assert observed.state == "success"
    assert [(e.kind, e.id) for e in observed.evidence] == [("run", 61)]


def test_merged_ci_ignores_optional_checks_and_statuses_of_other_suites(forge):
    merge = SQUASH_SHA
    forge.data["head"] = merge
    push = run(merge, id=61)
    push.update(pull_requests=[], event="push", head_branch="main")
    own = check(merge, id=32, name="build")
    own["check_suite"] = {"id": 51}
    other = check(merge, id=33, name="Analyze", conclusion="failure")
    forge.data["runs"] = [[push]]
    forge.data["checks"] = [[own, other]]
    forge.data["statuses"] = [[{"id": 9, "context": "upload", "state": "failure"}]]
    forge.save()
    observed = forge.client.inspect_merged_ci(forge.repo, merge)
    assert observed.state == "success"
    assert sorted((e.kind, e.id) for e in observed.evidence) == [("check", 32), ("run", 61)]


def test_merged_ci_without_a_push_run_has_no_evidence(forge):
    forge.data["head"] = SQUASH_SHA
    forge.data["runs"] = [[run(SQUASH_SHA)]]
    forge.data["checks"] = [[]]
    forge.save()
    observed = forge.client.inspect_merged_ci(forge.repo, SQUASH_SHA)
    assert observed.state == "missing" and observed.evidence == ()


def test_merged_ci_rejects_a_run_for_another_head(forge):
    forge.data["head"] = SQUASH_SHA
    forge.data["runs"] = [[run(OTHER_SHA)]]
    forge.save()
    with pytest.raises(Mismatch):
        forge.client.inspect_merged_ci(forge.repo, SQUASH_SHA)


def test_same_attempt_duplicates_cannot_hide_failure(forge):
    forge.data["checks"] = [[check(forge.head, id=30, conclusion="failure"), check(forge.head)]]
    forge.data["runs"][0][0]["run_attempt"] = 2
    forge.data["jobs"] = [
        [
            {
                "run_id": 51,
                "run_attempt": 2,
                "head_sha": forge.head,
                "check_run_url": f"https://{HOST}/api/v3/{API}/check-runs/{check_id}",
            }
            for check_id in (30, 31)
        ]
    ]
    assert forge.ci().state == "failed"


@pytest.mark.parametrize("operation", ["create", "merge"])
def test_timeout_after_write_is_reconciled_without_repeating_write(forge, monkeypatch, operation):
    forge.data[f"{operation}_timeout"] = True
    forge.save()
    time_out_after_save(forge, monkeypatch)
    body = forge.body_file()
    with pytest.raises(Uncertain):
        if operation == "create":
            forge.client.create_pull_request(forge.repo, "topic", forge.head, "fix: body", body)
        else:
            forge.client.merge_pull_request(forge.repo, 17, forge.head, "fix: body (#17)", body)
    if operation == "create":
        (found,) = forge.client.find_pull_requests(forge.repo, "topic", "main", forge.head)
        assert found.body.encode() == body.read_bytes()
    else:
        assert forge.client.observe_merge(forge.repo, 17, forge.head).merge_sha == SQUASH_SHA


def test_cancelled_default_branch_lookup_terminates_process_group(forge):
    executable = forge.target.parent / "bin" / "git"
    marker = forge.target.parent / "pid"
    pending = marker.with_suffix(".tmp")
    executable.write_text(
        f"#!{sys.executable}\nimport os, time\nfrom pathlib import Path\n"
        f"pending = Path({str(pending)!r})\n"
        "pending.write_text(str(os.getpid()))\n"
        f"pending.replace({str(marker)!r})\n"
        "time.sleep(120)\n"
    )
    executable.chmod(0o700)
    # The alarm is armed only inside default_branch's wait, after the fake git published its pid.
    program = f"""
import signal, subprocess, time
from pathlib import Path
from taskwatch.job_workspace import default_branch
class Cancelled(Exception):
    pass
def cancel(signum, frame):
    raise Cancelled()
communicate = subprocess.Popen.communicate
def cancel_once_started(proc, *args, **kwargs):
    subprocess.Popen.communicate = communicate
    while not Path({str(marker)!r}).exists():
        time.sleep(0.01)
    signal.setitimer(signal.ITIMER_REAL, 0.05)
    return communicate(proc, *args, **kwargs)
subprocess.Popen.communicate = cancel_once_started
signal.signal(signal.SIGALRM, cancel)
try:
    default_branch('.', __import__('os').environ)
except Cancelled:
    print('cancelled and reaped')
"""
    try:
        result = subprocess.run(
            [sys.executable, "-c", program],
            env=forge.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0
        assert result.stdout.strip() == "cancelled and reaped"
        pid = int(marker.read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        if marker.exists():
            try:
                os.killpg(int(marker.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_ruleset_only_protection_does_not_require_classic_resource(forge):
    forge.data["branch"]["protected"] = True
    forge.data["classic_rule"] = None
    forge.data["errors"] = [f"{API}/branches/main/protection"]
    forge.data["rules"] = [
        [
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [{"context": "unit", "integration_id": 7}]
                },
            }
        ]
    ]
    ci = forge.ci()
    assert ci.state == "success"
    assert next(e for e in ci.evidence if e.kind == "check").required is True
    forge.data["checks"] = [[]]
    assert forge.ci().state == "missing"


def test_classic_and_ruleset_required_contexts_are_both_enforced(forge):
    forge.data["branch"]["protected"] = True
    forge.data["protection"]["required_status_checks"]["contexts"] = ["unit"]
    forge.data["rules"] = [
        [
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [{"context": "security", "integration_id": 7}]
                },
            }
        ]
    ]
    ci = forge.ci()
    assert ci.state == "missing"
    assert next(e for e in ci.evidence if e.kind == "check").required is True
    assert next(e for e in ci.evidence if e.kind == "missing").name == "security"
    forge.data["checks"][0].append(check(forge.head, id=32, name="security"))
    assert forge.ci().state == "success"


@pytest.mark.parametrize(
    "response",
    [
        {
            "errors": [{"message": "Permission denied"}],
            "data": {
                "repository": {
                    "nameWithOwner": "sample/project",
                    "ref": {
                        "name": "main",
                        "branchProtectionRule": None,
                    },
                },
            },
        },
        {"data": {"repository": None}},
        {"data": {"repository": {"nameWithOwner": "sample/project", "ref": None}}},
        {"data": {"repository": {"nameWithOwner": "sample/project", "ref": {"name": "main"}}}},
        {
            "data": {
                "repository": {
                    "nameWithOwner": "sample/project",
                    "ref": {
                        "name": "main",
                        "branchProtectionRule": {},
                    },
                }
            }
        },
    ],
)
def test_missing_or_unauthorized_classic_observation_is_not_absence(forge, response):
    forge.data["branch"]["protected"] = True
    forge.data["graphql"] = response
    with pytest.raises(ForgeError):
        forge.ci()


@pytest.mark.parametrize("field", ["repository", "branch"])
def test_classic_observation_must_match_repository_and_branch(forge, field):
    repository = {
        "nameWithOwner": "sample/project",
        "ref": {
            "name": "main",
            "branchProtectionRule": None,
        },
    }
    if field == "repository":
        repository["nameWithOwner"] = "other/project"
    else:
        repository["ref"]["name"] = "other"
    forge.data["branch"]["protected"] = True
    forge.data["graphql"] = {"data": {"repository": repository}}
    with pytest.raises(Mismatch):
        forge.ci()


def test_classic_query_transport_failure_is_not_absence(forge):
    forge.data["branch"]["protected"] = True
    forge.data["errors"] = ["graphql"]
    with pytest.raises(ForgeError):
        forge.ci()


@pytest.mark.parametrize(
    "origin",
    [
        f"https://{HOST}/Sample/Project.git",
        f"git@{HOST}:Sample/Project.git",
    ],
)
def test_canonical_identity_survives_origin_case_and_attempt_check_urls(forge, origin):
    git(forge.target, "remote", "set-url", "origin", origin)
    forge.repo = forge.client.inspect_repository()
    assert forge.repo.identity == IDENTITY
    (pr,) = forge.client.find_pull_requests(forge.repo, "topic", "main", forge.head)
    assert pr.url == f"https://{HOST}/sample/project/pull/17"
    forge.data["checks"] = [[check(forge.head, id=30, conclusion="failure"), check(forge.head)]]
    forge.data["runs"] = [[run(forge.head, attempt=2)]]
    forge.data["jobs"] = [
        [
            {
                "run_id": 51,
                "run_attempt": attempt,
                "head_sha": forge.head,
                "check_run_url": f"https://{HOST}/api/v3/{API}/check-runs/{check_id}",
            }
            for check_id, attempt in [(30, 1), (31, 2)]
        ]
    ]
    assert forge.ci().state == "success"


def test_ci_excludes_only_optional_app_slug_not_check_name(forge):
    bot = check(forge.head, name="lint", conclusion="failure")
    bot["app"]["slug"] = "review-app"
    forge.data["checks"] = [[bot, check(forge.head, id=32, name="review-app")]]
    forge.save()
    observed = forge.client.inspect_ci(forge.repo, 17, forge.head, exclude_apps=("review-app",))
    assert observed.state == "success"
    assert [e.name for e in observed.evidence if e.kind == "check"] == ["review-app"]
    forge.data["rules"] = [
        [
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [{"context": "lint", "integration_id": 7}]
                },
            }
        ]
    ]
    forge.save()
    observed = forge.client.inspect_ci(forge.repo, 17, forge.head, exclude_apps=("review-app",))
    assert observed.state == "failed"
    assert any(e.name == "lint" and e.required for e in observed.evidence)


def test_bot_runs_include_all_pages_and_attempts_with_absent_apps(forge):
    forge.data["checks"] = [
        [check(forge.head, status="in_progress", conclusion=None)],
        [check(forge.head, id=32, conclusion="failure")],
    ]
    forge.save()
    assert forge.client.inspect_bot_runs(forge.repo, forge.head, ("ci-app", "absent")) == {
        "ci-app": [
            {"status": "in_progress", "conclusion": None},
            {"status": "completed", "conclusion": "failure"},
        ],
        "absent": [],
    }


@pytest.mark.parametrize(
    "field,value",
    [
        ("head_sha", OTHER_SHA),
        ("status", "unknown"),
        ("conclusion", "unknown"),
        ("app", {}),
    ],
)
def test_bot_runs_reject_malformed_or_wrong_head_checks(forge, field, value):
    forge.data["checks"][0][0][field] = value
    forge.save()
    with pytest.raises(ForgeError):
        forge.client.inspect_bot_runs(forge.repo, forge.head, ("ci-app",))


def thread(head, index=1, *, more=False):
    return {
        "data": {
            "repository": {
                "nameWithOwner": "sample/project",
                "pullRequest": {
                    "number": 17,
                    "headRefOid": head,
                    "reviewThreads": {
                        "pageInfo": {"hasNextPage": more, "endCursor": str(index)},
                        "nodes": [
                            {
                                "id": f"THREAD_{index}",
                                "isResolved": False,
                                "isOutdated": False,
                                "comments": {
                                    "pageInfo": {"hasNextPage": False},
                                    "nodes": [
                                        {
                                            "databaseId": index,
                                            "url": f"https://{HOST}/discussion/{index}",
                                            "path": "src.py",
                                            "line": 3,
                                            "body": "Review finding",
                                            "author": {
                                                "__typename": "Bot",
                                                "login": "review-app[bot]",
                                            },
                                        },
                                        {"databaseId": 999, "body": "Reply is not a root"},
                                    ],
                                },
                            }
                        ],
                    },
                },
            }
        }
    }


def test_review_threads_paginate_and_preserve_root_bot_identity(forge):
    forge.data["thread_pages"] = [thread(forge.head, more=True), thread(forge.head, 2)]
    forge.save()
    assert forge.client.review_threads(forge.repo, 17, forge.head) == [
        {
            "id": f"THREAD_{index}",
            "root_id": index,
            "url": f"https://{HOST}/discussion/{index}",
            "path": "src.py",
            "line": 3,
            "author_type": "Bot",
            "author": "review-app[bot]",
            "body": "Review finding",
            "resolved": False,
            "outdated": False,
        }
        for index in (1, 2)
    ]


@pytest.mark.parametrize("failure", ["head", "repository", "comments", "cursor", "errors"])
def test_review_threads_reject_incomplete_or_mismatched_observations(forge, failure):
    page = thread(forge.head)
    repository = page["data"]["repository"]
    threads = repository["pullRequest"]["reviewThreads"]
    if failure == "head":
        repository["pullRequest"]["headRefOid"] = OTHER_SHA
    elif failure == "repository":
        repository["nameWithOwner"] = "other/project"
    elif failure == "comments":
        threads["nodes"][0]["comments"]["pageInfo"]["hasNextPage"] = True
    elif failure == "cursor":
        threads["pageInfo"] = {"hasNextPage": True, "endCursor": "0"}
    else:
        page["errors"] = [{"message": "unavailable"}]
    forge.data["thread_pages"] = [page]
    forge.save()
    with pytest.raises(ForgeError):
        forge.client.review_threads(forge.repo, 17, forge.head)


def test_edit_pull_request_replaces_old_text_and_reads_exact_bytes(forge):
    body = forge.body_file()
    body.write_bytes(b"New evidence.\r\n\r\nUnicode: \xe2\x98\x83\n")
    title = "fix: reviewed replacement"
    edited = forge.client.edit_pull_request(forge.repo, 17, forge.head, title, body)
    assert edited.number == 17
    assert edited.head_sha == forge.head
    assert edited.title == title
    assert edited.body.encode("utf-8") == body.read_bytes()
    assert bytes.fromhex(forge.observed()["edited_body"]) == body.read_bytes()


def test_edit_pull_request_rejects_head_drift_before_write(forge):
    forge.data["pulls"]["17"]["head"]["sha"] = OTHER_SHA
    forge.save()
    with pytest.raises(Mismatch):
        forge.client.edit_pull_request(forge.repo, 17, forge.head, "new title", forge.body_file())
    assert "edited_body" not in forge.observed()


@pytest.mark.parametrize(
    "setting, value",
    [
        ("edit_head", OTHER_SHA),
        ("edit_body", "not the exact body"),
        ("edit_observed", False),
        ("edit_lost_ack", True),
        ("edit_timeout", True),
    ],
)
def test_edit_pull_request_requires_exact_acknowledged_readback(forge, monkeypatch, setting, value):
    forge.data[setting] = value
    forge.save()
    if setting == "edit_timeout":
        time_out_after_save(forge, monkeypatch)
    with pytest.raises(Uncertain):
        forge.client.edit_pull_request(forge.repo, 17, forge.head, "new title", forge.body_file())
    assert "edited_body" in forge.observed()


def test_edit_pull_request_rejects_closed_pr_without_write(forge):
    forge.data["pulls"]["17"]["state"] = "closed"
    forge.save()
    with pytest.raises(Mismatch):
        forge.client.edit_pull_request(forge.repo, 17, forge.head, "new title", forge.body_file())
    assert "edited_body" not in forge.observed()


def review_reply(*, body=None, author="fixture-owner", root=1):
    return {
        "id": 91,
        "in_reply_to_id": root,
        "user": {"login": author},
        "body": body
        if body is not None
        else ("Not changed in this PR: reason.\n\n<!-- taskwatch:answer thread=1 -->"),
    }


def test_viewer_login_reads_authenticated_host_identity(forge):
    assert forge.client.viewer_login(forge.repo) == "fixture-owner"


@pytest.mark.parametrize("viewer", [None, {}, {"login": ""}, {"login": 12}])
def test_viewer_login_rejects_missing_or_invalid_identity(forge, viewer):
    forge.data["viewer"] = viewer
    forge.save()
    with pytest.raises(ForgeError):
        forge.client.viewer_login(forge.repo)


def test_find_review_reply_scans_all_pages_and_ignores_other_authors(forge):
    body = review_reply()["body"]
    forge.data["comment_pages"] = [
        [review_reply(body="conflict " + body, author="someone-else")],
        [review_reply(author="FIXTURE-OWNER")],
    ]
    forge.save()
    assert forge.client.find_review_reply(forge.repo, 17, 1, body, "answer") is True


def test_find_review_reply_returns_false_for_foreign_marker_only(forge):
    body = review_reply()["body"]
    forge.data["comment_pages"] = [[review_reply(author="someone-else")]]
    forge.save()
    assert forge.client.find_review_reply(forge.repo, 17, 1, body, "answer") is False


@pytest.mark.parametrize("conflict", ["duplicate", "body", "root", "root_missing"])
def test_find_review_reply_rejects_conflicting_viewer_marker(forge, conflict):
    body = review_reply()["body"]
    row = review_reply()
    if conflict == "body":
        row["body"] = "different bytes\n" + body
    elif conflict == "root":
        row["in_reply_to_id"] = 2
    elif conflict == "root_missing":
        del row["in_reply_to_id"]
    forge.data["comment_pages"] = [[row], [row] if conflict == "duplicate" else []]
    forge.save()
    with pytest.raises(Mismatch):
        forge.client.find_review_reply(forge.repo, 17, 1, body, "answer")


@pytest.mark.parametrize(
    "body, kind",
    [
        ("No marker", "answer"),
        (review_reply()["body"], "fixed"),
        (review_reply()["body"] * 2, "answer"),
        ("<!-- taskwatch:answer thread=2 -->", "answer"),
        (review_reply()["body"], "other"),
    ],
)
def test_find_review_reply_requires_exact_unique_requested_marker(forge, body, kind):
    with pytest.raises(ForgeError):
        forge.client.find_review_reply(forge.repo, 17, 1, body, kind)


def test_fixed_reply_marker_preserves_full_body(forge):
    body = f"Fixed in {forge.head}.\n\n<!-- taskwatch:fixed thread=1 -->"
    forge.data["comment_pages"] = [[review_reply(body=body)]]
    forge.save()
    assert forge.client.find_review_reply(forge.repo, 17, 1, body, "fixed") is True


def test_post_review_reply_uses_rest_root_and_preserves_exact_body(forge):
    body = review_reply()["body"] + "\nUnicode: \u2603\r\n"
    assert forge.client.post_review_reply(forge.repo, 17, 1, body) is None
    assert forge.observed()["reply_posts"] == [body]
    assert forge.client.find_review_reply(forge.repo, 17, 1, body, "answer") is True


@pytest.mark.parametrize("failure", ["reply_lost_ack", "reply_timeout"])
def test_post_reply_uncertainty_is_reconciled_without_reposting(forge, monkeypatch, failure):
    body = review_reply()["body"]
    forge.data[failure] = True
    forge.save()
    if failure == "reply_timeout":
        time_out_after_save(forge, monkeypatch)
    with pytest.raises(Uncertain):
        forge.client.post_review_reply(forge.repo, 17, 1, body)
    assert forge.client.find_review_reply(forge.repo, 17, 1, body, "answer") is True
    assert forge.observed()["reply_posts"] == [body]


def test_new_source_disposition_can_follow_a_verified_historic_reply(forge):
    old = review_reply()["body"]
    new = old.replace("reason.", "a newly reviewed reason.")
    forge.data["comment_pages"] = [[review_reply(body=old)]]
    forge.save()
    assert not forge.client.find_review_reply(forge.repo, 17, 1, new, "answer", (old,))
    forge.client.post_review_reply(forge.repo, 17, 1, new)
    assert forge.client.find_review_reply(forge.repo, 17, 1, new, "answer", (old,))
    assert forge.observed()["reply_posts"] == [new]


def no_ci(forge):
    """A repository with nothing that could report CI: the state every absence proof needs."""
    forge.data.update(runs=[[]], checks=[[]], statuses=[[]], workflows=[])


def test_ci_absence_is_none_when_every_proof_holds(forge):
    no_ci(forge)
    observed = forge.ci()
    assert observed.state == "none" and observed.evidence == ()


@pytest.mark.parametrize("state", ["active", "disabled_manually"])
def test_ci_absence_is_not_proven_while_github_lists_a_workflow(forge, state):
    no_ci(forge)
    forge.data["workflows"] = [{"id": 1, "name": "CI", "state": state}]
    assert forge.ci().state == "missing"


def test_ci_absence_is_not_proven_with_a_required_check(forge):
    no_ci(forge)
    rule = {"required_status_checks": [{"context": "unit"}]}
    forge.data["rules"] = [[{"type": "required_status_checks", "parameters": rule}]]
    assert forge.ci().state == "missing"


def test_ci_absence_is_not_proven_by_an_unreadable_workflow_list(forge):
    no_ci(forge)
    forge.data["errors"] = [f"{API}/actions/workflows?per_page=100"]
    with pytest.raises(ForgeError):
        forge.ci()


def test_ci_absence_is_not_proven_when_the_head_adds_a_workflow(forge):
    no_ci(forge)
    path = forge.target / ".github" / "workflows" / "ci.yml"
    path.parent.mkdir(parents=True)
    path.write_text("on: push\n", encoding="utf-8")
    git(forge.target, "add", "-A")
    git(forge.target, "commit", "-m", "add ci")
    forge.head = forge.data["head"] = git(forge.target, "rev-parse", "HEAD")
    forge.data["pulls"]["17"] = pull(forge.head)
    assert forge.ci().state == "missing"


@pytest.mark.parametrize("kind", ["status", "check"])
def test_ci_absence_is_not_proven_when_the_base_reported_ci(forge, kind):
    no_ci(forge)
    if kind == "status":
        forge.data["base_statuses"] = [{"id": 61, "context": "external", "state": "success"}]
    else:
        forge.data["base_checks"] = [check(OTHER_SHA)]
    assert forge.ci().state == "missing"


def test_pending_outranks_a_required_check_that_has_not_registered(forge):
    rule = {"required_status_checks": [{"context": "gate"}]}
    forge.data["rules"] = [[{"type": "required_status_checks", "parameters": rule}]]
    forge.data["runs"][0][0].update(status="in_progress", conclusion=None)
    assert forge.ci().state == "pending"
